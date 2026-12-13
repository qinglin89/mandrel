#!/usr/bin/env python3
"""Offline validation of orchestrator.py loop mechanics with a mocked SDK.

Builds a throwaway git repo that mimics a deployed target's layout (.ai-tasks/ gitignored,
task file with one unreviewed dev entry) and drives the Orchestrator with a
FakeAgent whose scripted behaviors edit that repo the way a real session
would. No CURSOR_API_KEY needed.

Scenarios (one function each, run in order by main()): loop mechanics
(review dispatch, followups, budgets, blocked resume, close-out — plain and
native-in-session), prompt instantiation (checklists, wrap-up kinds,
remediation lock), event-stream logging, CLI argv/routing shapes, the
escalation paths (§5.4/§5.6/§5.7 of the README), the --control-dir
file channel (question/answer files, malformed/stale handling, stop.flag,
and same-kind discussion rounds), and prompt-template startup validation
(strict render + refusal on missing/mismatched templates).

Run: .venv/bin/python test_loop_mock.py
"""

from __future__ import annotations

import contextlib
import json
import shutil
import subprocess
import sys
import tempfile
import threading
import time
import types
from pathlib import Path

sys.path.insert(0, str(Path(__file__).resolve().parent))
import orchestrator as o

TASK_ID = "2026-01-01-mock-task"
DEV_SID = "dev-aaaa-1111"

TASK_BODY = f"""---
id: {TASK_ID}
status: in_progress
session-est: 1/2
session-limit: 100
blockers: []
claimed-by: {DEV_SID}@2026-01-01T00:00:00Z
---

# Mock task

## Session log

### 2026-01-01 / {DEV_SID} / (pending → in_progress)
- Done: implemented the widget
- Next: reviewer take a look
- Open: none
"""


def sh(cwd: Path, *args: str) -> None:
    subprocess.run(args, cwd=cwd, check=True, capture_output=True)


def make_repo() -> Path:
    tmp = Path(tempfile.mkdtemp(prefix="orch-mock-"))
    (tmp / ".ai-tasks").mkdir()
    (tmp / ".ai-tasks" / f"{TASK_ID}.md").write_text(TASK_BODY)
    (tmp / ".ai-tasks" / "index.md").write_text(
        f"| [{TASK_ID}]({TASK_ID}.md) | in_progress | mock |\n")
    canonical = Path(__file__).resolve().parents[1]
    shutil.copy2(canonical / "repo-root" / "CLAUDE.md", tmp / "CLAUDE.md")
    for rel in (
        "protocols/conduct.md",
        "protocols/dev-advancement.md",
        "protocols/dev-remediation.md",
        "protocols/plan.md",
        "protocols/review.md",
        "meta/taskfile.md",
        "meta/memory.md",
    ):
        dst = tmp / ".ai-protocol" / rel
        dst.parent.mkdir(parents=True, exist_ok=True)
        shutil.copy2(canonical / rel, dst)
    hooks = tmp / ".cursor" / "hooks"
    hooks.mkdir(parents=True)
    shutil.copy2(canonical / "cursor" / "hooks" / "session-start.sh",
                 hooks / "session-start.sh")
    skill = tmp / ".claude" / "skills" / "split-task" / "SKILL.md"
    skill.parent.mkdir(parents=True)
    shutil.copy2(canonical / "claude" / "skills" / "split-task" / "SKILL.md",
                 skill)
    (tmp / ".gitignore").write_text(".ai-tasks/\n.cursor/\n")
    (tmp / "widget.go").write_text("package main\n")
    sh(tmp, "git", "init", "-q")
    sh(tmp, "git", "config", "user.email", "mock@test")
    sh(tmp, "git", "config", "user.name", "mock")
    sh(tmp, "git", "add", "-A")
    sh(tmp, "git", "commit", "-qm", "init")
    return tmp


class FakeRun:
    id = "run-fake"
    events: list = []  # scripted stream events, consumed by the next run
    conversation_chars = 0  # drives the context-budget estimate

    def __init__(self, status: str = "finished") -> None:
        self._status = status

    def messages(self):
        msgs, FakeRun.events = FakeRun.events, []
        return iter(msgs)

    def conversation_json(self) -> str:
        return "x" * FakeRun.conversation_chars

    def wait(self):
        class R:  # noqa: N801
            pass
        r = R()
        r.status = self._status
        return r

    def supports(self, _op: str) -> bool:
        return False


class FakeAgent:
    """Consumes one scripted behavior per send(). A behavior is
    fn(prompt) -> None and mutates the sandbox repo like a real session."""

    script: list = []          # shared queue, set per scenario
    prompts: list[str] = []    # every prompt seen, for assertions
    created: list[str] = []
    next_id = 0

    def __init__(self, agent_id: str) -> None:
        self.agent_id = agent_id

    @classmethod
    def create(cls, _options=None, **_kw) -> "FakeAgent":
        cls.next_id += 1
        aid = f"fake-agent-{cls.next_id:03d}"
        cls.created.append(aid)
        return cls(aid)

    @classmethod
    def resume(cls, agent_id: str, _options=None, **_kw) -> "FakeAgent":
        return cls(agent_id)

    def send(self, prompt: str) -> FakeRun:
        FakeAgent.prompts.append(prompt)
        if not FakeAgent.script:
            raise AssertionError("FakeAgent.send with empty script:\n"
                                 + prompt[:400])
        behavior = FakeAgent.script.pop(0)
        behavior(self, prompt)
        return FakeRun()

    def __enter__(self):
        return self

    def __exit__(self, *exc):
        return False


def assistant_text(text: str) -> None:
    from types import SimpleNamespace as NS
    FakeRun.events = [NS(type="assistant", message=NS(content=[
        NS(type="text", text=text)]))]


def report_remaining(repo: Path, *updated: str) -> None:
    other = sorted(p.stem for p in (repo / ".ai-tasks").glob("*.md")
                   if p.name != "index.md")
    unchanged = [name for name in other if name not in updated]
    assistant_text(f"Remaining-task audit: checked {len(other)} active task(s); "
                   f"updated {', '.join(updated) or 'none'}; "
                   f"unchanged {', '.join(unchanged) or 'none'}")


def patch_module(repo: Path) -> None:
    class FakeOptions:
        def __init__(self, **kw) -> None:
            self.__dict__.update(kw)

    fake_sdk = types.ModuleType("cursor_sdk")
    fake_sdk.AgentOptions = FakeOptions
    fake_sdk.LocalAgentOptions = FakeOptions
    sys.modules.setdefault("cursor_sdk", fake_sdk)

    # Re-point before o.REPO is overwritten, so the relative_to() also asserts
    # the shape of the imported constant: the close-out skill must resolve
    # inside the repository (deployed .claude/skills/). A home-rooted path
    # would send the close-out session to the retired personal-level copy.
    assert o.SYNC_SKILL.is_relative_to(o.REPO), \
        f"close-out skill must be REPO-anchored, got {o.SYNC_SKILL}"
    o.SYNC_SKILL = repo / o.SYNC_SKILL.relative_to(o.REPO)
    assert o.SPLIT_SKILL.is_relative_to(o.REPO), \
        f"split skill must be REPO-anchored, got {o.SPLIT_SKILL}"
    o.SPLIT_SKILL = repo / o.SPLIT_SKILL.relative_to(o.REPO)
    o.REPO = repo
    o.TASKS_DIR = repo / ".ai-tasks"
    o.ARCHIVE_DIR = repo / ".ai-tasks" / "archive"
    o.INDEX_FILE = repo / ".ai-tasks" / "index.md"
    o.SESSION_START_SH = repo / ".cursor" / "hooks" / "session-start.sh"
    o.REVIEW_RULE = repo / ".ai-protocol" / "protocols" / "review.md"
    o.PLAN_RULE = repo / ".ai-protocol" / "protocols" / "plan.md"
    o.DEV_ADVANCEMENT_RULE = (repo / ".ai-protocol" / "protocols"
                              / "dev-advancement.md")
    o.DEV_REMEDIATION_RULE = (repo / ".ai-protocol" / "protocols"
                              / "dev-remediation.md")
    o.SESSION_MAP = repo / ".ai-tasks" / "sessions.json"
    o.Agent = FakeAgent


def new_orch(**kw) -> o.Orchestrator:
    orch = o.Orchestrator(TASK_ID, "mock-dev-model", "mock-review-model",
                          api_key=None, once=True,
                          max_sessions=kw.pop("max_sessions", 10),
                          plan_gate=kw.pop("plan_gate", False),
                          control_dir=kw.pop("control_dir", None))
    orch.log_file = Path(tempfile.mkstemp(suffix=".log")[1])
    return orch


def claim(p: Path, agent: "FakeAgent") -> None:
    """What a protocol-conformant session does at claim: set claimed-by to
    its own exact session id (the claim-sid post-check verifies it)."""
    t = p.read_text()
    line = f"claimed-by: {agent.agent_id}@2026-01-05T00:00:00Z"
    if o.re.search(r"^claimed-by:.*$", t, o.re.MULTILINE):
        t = o.re.sub(r"^claimed-by:.*$", line, t, count=1,
                     flags=o.re.MULTILINE)
    else:
        t = t.replace("\n---\n", f"\n{line}\n---\n", 1)
    p.write_text(t)


def set_fix_set(p: Path, value: str | None) -> None:
    """Declare (or clear) the frontmatter fix-set flag like a
    protocol-conformant remediation session."""
    t = p.read_text()
    t = o.re.sub(r"^fix-set:.*\n", "", t, flags=o.re.MULTILINE)
    if value is not None:
        t = t.replace("\nclaimed-by:", f"\nfix-set: {value}\nclaimed-by:", 1)
    p.write_text(t)


def bump_est(p: Path, agent: "FakeAgent | None" = None) -> None:
    """What a protocol-conformant dev session does at claim."""
    if agent is not None:
        claim(p, agent)
    t = p.read_text()
    m = o.re.search(r"^session-est:\s*(\d+)/(\d+)", t, o.re.MULTILINE)
    cur, tot = int(m.group(1)) + 1, int(m.group(2))
    tot = max(tot, cur)
    p.write_text(o.re.sub(r"^session-est:.*$", f"session-est: {cur}/{tot}",
                          t, flags=o.re.MULTILINE))


def append_review(repo: Path, sid: str, of_sid: str, verdict: str,
                  group: str, status: str) -> None:
    p = repo / ".ai-tasks" / f"{TASK_ID}.md"
    text = p.read_text()
    text = o.re.sub(r"^status:.*$", f"status: {status}", text,
                    flags=o.re.MULTILINE)
    text = o.re.sub(r"^claimed-by:.*$",
                    f"claimed-by: {sid}@2026-01-05T00:00:00Z", text,
                    count=1, flags=o.re.MULTILINE)
    text += (f"\n### 2026-01-02 / {sid} / review of {of_sid} / "
             f"(in_progress → {status})\n"
             f"- Verdict: {verdict}\n- Group: {group}\n"
             f"- Findings: correctness: mock finding\n")
    p.write_text(text)


def scenario_1_happy_interim(repo: Path) -> None:
    def do_review(agent: FakeAgent, prompt: str) -> None:
        assert f"review {TASK_ID}" in prompt, "review verb missing from prompt"
        assert "PROJECT PROTOCOL CONTEXT" in prompt, "protocol block missing"
        assert "AUTOMATION MODE" in prompt, "automation fragment missing"
        assert "===== BEGIN .ai-protocol/protocols/review.md =====" in prompt, \
            "review rule missing"
        assert "ENTRY CHECKLIST" in prompt, "entry checklist missing"
        assert f"pending review set at dispatch: {DEV_SID}" in prompt, \
            "pending set must be instantiated in the review prompt"
        assert "POST-SESSION CHECKS" in prompt, "check preview missing"
        assert "findings never gate an interim review" in prompt, \
            "interim status menu must be instantiated"
        append_review(repo, agent.agent_id, DEV_SID, "changes-requested",
                      DEV_SID, "in_progress")

    FakeAgent.script = [do_review]
    orch = new_orch()
    orch.ask_human = lambda banner: (_ for _ in ()).throw(
        AssertionError("unexpected escalation: " + banner[:200]))
    orch.loop()
    task = o.parse_task(o.TASKS_DIR / f"{TASK_ID}.md")
    assert task.unreviewed_dev_sids() == [], "dev entry should now be reviewed"
    assert task.review_entries[-1].group == DEV_SID
    assert orch.pending_ruling is None, "1 round must not escalate"
    assert not FakeAgent.script, "behavior not consumed"
    print("scenario 1 (happy interim review): PASS")


def scenario_2_dirty_tree_followup(repo: Path) -> None:
    def bad_review(agent: FakeAgent, prompt: str) -> None:
        bump_est(repo / ".ai-tasks" / f"{TASK_ID}.md")
        append_review(repo, agent.agent_id, DEV_SID, "pass",
                      DEV_SID, "in_progress")
        (repo / "scratch.txt").write_text("oops")  # untracked → dirty tree

    def fix_it(agent: FakeAgent, prompt: str) -> None:
        assert "Protocol violation" in prompt, "followup should cite violation"
        assert "not clean" in prompt
        (repo / "scratch.txt").unlink()

    FakeAgent.script = [bad_review, fix_it]
    orch = new_orch()
    orch.ask_human = lambda banner: (_ for _ in ()).throw(
        AssertionError("unexpected escalation"))
    orch.loop()
    assert not FakeAgent.script, "followup behavior not consumed"
    assert o.tree_clean(), "tree should be clean after fix"
    print("scenario 2 (dirty tree → followup → fixed): PASS")


def scenario_3_budget_escalation(repo: Path) -> None:
    # Seed 2 prior changes-requested rounds in the same group, plus an
    # unreviewed dev entry so a review turn dispatches.
    p = repo / ".ai-tasks" / f"{TASK_ID}.md"
    append_review(repo, "rev-1", DEV_SID, "changes-requested", DEV_SID,
                  "in_progress")
    append_review(repo, "rev-2", DEV_SID, "changes-requested", DEV_SID,
                  "in_progress")
    p.write_text(p.read_text() + (
        "\n### 2026-01-03 / dev-bbbb-2222 / (in_progress → in_progress)\n"
        "- Done: attempted fix\n- Next: re-review\n- Open: none\n"))

    def third_round(agent: FakeAgent, prompt: str) -> None:
        append_review(repo, agent.agent_id, "dev-bbbb-2222",
                      "changes-requested", DEV_SID, "in_progress")

    asked: list[str] = []

    def fake_ask(banner: str, kind: str = "") -> str:
        asked.append(banner)
        assert kind == "convergence-budget", kind
        return "accept the residual risk; ship it"

    FakeAgent.script = [third_round]
    orch = new_orch()
    orch.ask_human = fake_ask
    orch.loop()
    assert asked, "budget exhaustion must escalate to human"
    assert "budget exhausted" in asked[0] or "escalated" in asked[0]
    assert orch.pending_ruling == "accept the residual risk; ship it"
    print("scenario 3 (per-group budget → escalate + ruling): PASS")


def scenario_4_blocked(repo: Path) -> None:
    p = repo / ".ai-tasks" / f"{TASK_ID}.md"
    text = p.read_text()
    text = o.re.sub(r"^status:.*$", "status: blocked", text,
                    flags=o.re.MULTILINE)
    text = o.re.sub(r"^blockers:.*$",
                    "blockers: [external:UTC day or rolling 24h?]", text,
                    flags=o.re.MULTILINE)
    text = o.re.sub(r"^claimed-by:.*$",
                    "claimed-by: dev-cccc-3333@2026-01-04T00:00:00Z", text,
                    flags=o.re.MULTILINE)
    text += ("\n### 2026-01-04 / dev-cccc-3333 / (in_progress → blocked)\n"
             "- Done: S4 partially wired\n- Next: resume after answer\n"
             "- Open: need reset-boundary ruling (UTC vs rolling)\n")
    p.write_text(text)

    asked: list[str] = []

    def fake_ask(banner: str, kind: str = "") -> str:
        asked.append(banner)
        assert kind == "blocked", kind
        return "UTC day"

    def resume_behavior(agent: FakeAgent, prompt: str) -> None:
        assert agent.agent_id == "dev-cccc-3333", "must resume the blocked sid"
        assert "UTC day" in prompt, "answer must be forwarded"
        t = p.read_text()
        t = o.re.sub(r"^status:.*$", "status: in_progress", t,
                     flags=o.re.MULTILINE)
        t = o.re.sub(r"^blockers:.*$", "blockers: []", t, flags=o.re.MULTILINE)
        p.write_text(t)

    # after unblocking, loop() continues: next turn is a review of the two
    # unreviewed dev sids; script it, then --once stops.
    def review_after(agent: FakeAgent, prompt: str) -> None:
        append_review(repo, agent.agent_id, "dev-cccc-3333", "pass",
                      "dev-cccc-3333", "in_progress")
        # also cover dev-bbbb-2222 so pending set empties
        t = p.read_text()
        t += (f"\n### 2026-01-04 / {agent.agent_id} / review of dev-bbbb-2222"
              " / (in_progress → in_progress)\n- Verdict: pass\n"
              f"- Group: dev-bbbb-2222\n- Findings: none\n")
        p.write_text(t)

    FakeAgent.script = [resume_behavior, review_after]
    orch = new_orch()
    orch.ask_human = fake_ask
    orch.loop()
    assert asked and "BLOCKED" in asked[0]
    assert o.parse_task(p).status == "in_progress"
    assert not FakeAgent.script
    print("scenario 4 (blocked → human answer → resume → unblock): PASS")


def scenario_5_event_stream_logging(repo: Path) -> None:
    """Stream events go to the log FILE only; high-rate text/thinking char
    events aggregate into windowed [gen] lines that flush BEFORE any
    immediate event (stream order preserved) and at run end; duration-
    carrying thinking events stay immediate."""
    import io
    from types import SimpleNamespace as NS

    p = repo / ".ai-tasks" / f"{TASK_ID}.md"

    def do_dev(agent: FakeAgent, prompt: str) -> None:
        bump_est(p, agent)
        p.write_text(p.read_text() + (
            f"\n### 2026-01-05 / {agent.agent_id} / "
            "(in_progress → in_progress)\n"
            "- Done: mock dev work\n- Next: review\n- Open: none\n"))

    FakeRun.events = [
        NS(type="assistant",
           message=NS(content=[NS(type="text", text="hi!")])),      # +3 chars
        NS(type="tool_call", status="running", name="shell",
           args={"command": "git show --stat"}),          # flushes the window
        NS(type="tool_call", status="completed", name="shell", result="ok"),
        NS(type="tool_call", status="error", name="read_file",
           result="no such file"),
        NS(type="thinking", thinking_duration_ms=4200, text=""),  # immediate
        NS(type="thinking", text="mulling over the diff"),        # +21 chars
        NS(type="status", status="working", message="analyzing"),   # flushes
        NS(type="assistant",
           message=NS(content=[NS(type="text", text="hello")])),  # end flush
    ]
    FakeAgent.script = [do_dev]
    orch = new_orch()
    orch.ask_human = lambda banner: (_ for _ in ()).throw(
        AssertionError("unexpected escalation"))
    stdout = io.StringIO()
    with contextlib.redirect_stdout(stdout):
        orch.loop()
    term = stdout.getvalue()
    log = orch.log_file.read_text()
    assert "run started" in term, "status lines must stay on the terminal"
    for marker in ("[tool]", "[tool-error]", "[thinking]", "[status]",
                   "[gen]"):
        assert marker not in term, f"{marker} leaked to the terminal"
        assert marker in log, f"{marker} missing from the log file"
    assert log.count("[tool] shell") == 1, "completed tool event must not log"
    assert "[thinking] 4s" in log, "duration thinking stays an immediate line"
    assert "[thinking] 21 chars" not in log, "char thinking must aggregate"
    assert "[text]" not in log, "per-event [text] lines are replaced by [gen]"
    assert "[gen] text +3 chars" in log
    assert "[gen] thinking +21 chars" in log
    assert "[gen] text +5 chars" in log, "run end must flush the open window"
    assert log.index("[gen] text +3 chars") < log.index("[tool] shell"), \
        "window must flush BEFORE the immediate event that interrupts it"
    assert log.index("[gen] thinking +21 chars") < log.index(
        "[status] working"), "same ordering for the [status] interrupt"
    assert "hello" in log, "assistant text must reach the transcript"
    print("scenario 5 (event stream → [gen] aggregation, log file only): "
          "PASS")


def scenario_6_plan_gate(repo: Path) -> None:
    """--plan-gate: the loop revolves around a plan-report artifact — a
    revision replaces it (restated from `## Goal / Acceptance` on), a
    clarifying round keeps it (`PLAN-REPORT: unchanged` sentinel, pointer
    banner), a malformed reply keeps it with a WARNING — and confirm
    delivers the CURRENT report (never the last turn's raw text) plus the
    human ruling to a fresh formal dev session."""
    from types import SimpleNamespace as NS

    p = repo / ".ai-tasks" / f"{TASK_ID}.md"

    # Clear the pending-review set left by earlier scenarios so the next
    # turn is a dev turn.
    for sid in o.parse_task(p).unreviewed_dev_sids():
        append_review(repo, "rev-cleanup", sid, "pass", sid, "in_progress")
    entries_before = len(o.parse_task(p).entries)

    answers = iter(["does S6 depend on riskpolicy/?",
                    "skip S6 and avoid riskpolicy/",
                    "one more consideration?",
                    "confirm"])
    asked: list[str] = []

    def fake_ask(banner: str, kind: str = "") -> str:
        asked.append(banner)
        assert kind == "plan-gate", kind
        return next(answers)

    def reply(text: str) -> None:
        FakeRun.events = [NS(type="assistant", message=NS(content=[
            NS(type="text", text=text)]))]

    report_v1 = (
        "## Goal / Acceptance\nFix finding 1+2, then S4.\n\n"
        "## Confirmed Facts\n- riskpolicy/ is in scope today.\n\n"
        "## Assumptions / Unknowns\nNone identified\n\n"
        "## Work Approach\nPLAN: fix finding 1+2, then S4; touching "
        "riskpolicy/\n\n"
        "## Verification Strategy\nmock suite\n\n"
        "## Risks / Likely Failure Points\nNone identified")
    report_v2 = (
        "## Goal / Acceptance\nFix finding 1+2 only.\n\n"
        "## Confirmed Facts\n- S6 depends only on widget.go.\n\n"
        "## Assumptions / Unknowns\nNone identified\n\n"
        "## Work Approach\nREVISED PLAN: skip S6; touch widget.go only\n\n"
        "## Verification Strategy\nmock suite\n\n"
        "## Risks / Likely Failure Points\nNone identified")

    # Turn 1: planning only — replies with a preamble + the fixed-headings
    # report (rev 1 = extraction from the heading on), touches NOTHING.
    def propose_plan(agent: FakeAgent, prompt: str) -> None:
        assert "PLANNING ONLY" in prompt, "gate instruction missing"
        assert "===== BEGIN .ai-protocol/protocols/plan.md =====" in prompt, \
            "plan rule missing"
        assert "read-only shadow of the next formal dev session" in prompt
        assert "upcoming dev session" in prompt
        assert "normal entry checklist" in prompt
        # bounds/shape substrings arrive via the injected plan.md text
        assert "bounded read-only discovery" in prompt
        assert "`sed`, `ls`, `git show`" in prompt
        assert "run tests/builds, start services" in prompt
        assert "`## Assumptions / Unknowns`" in prompt
        assert "`## Risks / Likely Failure Points`" in prompt
        assert "`None identified`" in prompt
        assert "plan-report rev 1" in prompt, "report-capture contract missing"
        assert "task " + TASK_ID in prompt, "role line missing"
        assert agent.agent_id == "fake-agent-006"
        reply("Preamble: read the task and skimmed the code.\n\n" + report_v1)
        assert not asked, "must not ask before the plan turn ends"

    # Turn 2: a purely clarifying answer keeps the report via the sentinel.
    def answer_unchanged(agent: FakeAgent, prompt: str) -> None:
        assert "PLAN FEEDBACK" in prompt and "does S6 depend" in prompt
        assert "PLANNING ONLY" in prompt, "clarifying turn is still planning"
        assert "PLAN-REPORT: unchanged" in prompt, "reply shapes missing"
        assert "COMPLETE updated plan-report" in prompt
        assert agent.agent_id == "fake-agent-006"
        reply("No: S6 only touches widget.go — nothing new to fold in.\n"
              "PLAN-REPORT: unchanged")

    # Turn 3: real feedback → a change note + the full restated report
    # (rev 2 replaces rev 1 wholesale).
    def revise_plan(agent: FakeAgent, prompt: str) -> None:
        assert "PLAN FEEDBACK" in prompt and "skip S6" in prompt, \
            "feedback must be sent back before execution"
        assert "PLANNING ONLY" in prompt, "revision must still be planning"
        assert "read-only bounds still apply" in prompt
        assert "REPLACES the current plan-report" in prompt
        assert agent.agent_id == "fake-agent-006"
        reply("Change note: dropped S6 and riskpolicy/ per feedback.\n\n"
              + report_v2)

    # Turn 4: a reply in neither shape — warn-and-keep (rev 2 stays).
    def malformed(agent: FakeAgent, prompt: str) -> None:
        assert "PLAN FEEDBACK" in prompt and "one more consideration" in prompt
        assert agent.agent_id == "fake-agent-006"
        reply("Considered: nothing changes.")

    # Turn 5: a fresh formal dev session carries the CURRENT report + ruling.
    def execute(agent: FakeAgent, prompt: str) -> None:
        assert agent.agent_id == "fake-agent-007", \
            "formal dev session must be fresh after the planning session"
        assert "APPROVED PLAN GATE" in prompt
        assert "Approved plan-report:" in prompt
        assert "REVISED PLAN: skip S6; touch widget.go only" in prompt, \
            "rev 2 report must be delivered"
        assert "Change note:" not in prompt, \
            "extraction must strip text above the report heading"
        assert "Preamble:" not in prompt
        assert "Considered: nothing changes." not in prompt, \
            "a kept round's raw text must never be delivered"
        assert "PLAN-REPORT" not in prompt, "sentinel must not leak"
        assert "Human ruling:\nconfirm" in prompt, \
            "human ruling must be injected into the formal dev session"
        assert "Your session id is fake-agent-007" in prompt, \
            "entry checklist must use the formal dev sid"
        bump_est(p, agent)
        p.write_text(p.read_text() + (
            f"\n### 2026-01-06 / {agent.agent_id} / "
            "(in_progress → in_progress)\n"
            "- Done: executed confirmed plan\n- Next: review\n- Open: none\n"))

    FakeAgent.script = [propose_plan, answer_unchanged, revise_plan,
                        malformed, execute]
    orch = new_orch(plan_gate=True)
    assert orch._plan_gate_confirmed("confirm")
    assert orch._plan_gate_confirmed("  APPROVE  ")
    assert orch._plan_gate_confirmed("确认")
    assert not orch._plan_gate_confirmed("confirm: execute it"), \
        "approval words with trailing text must remain plan feedback"
    assert not orch._plan_gate_confirmed("ok, one more concern"), \
        "feedback after an approval-looking prefix must not be discarded"
    assert not orch._plan_gate_confirmed("confirm!"), \
        "confirmation requires an exact standalone word"
    orch.ask_human = fake_ask
    orch.loop()
    task = o.parse_task(p)
    assert len(asked) == 4, [a[:80] for a in asked]
    assert "PLAN CONFIRMATION" in asked[0], asked
    assert "plan-report rev 1" in asked[0]
    assert "PLAN: fix finding 1+2" in asked[0], \
        "report text must reach the banner"
    assert "still rev 1 from round 1" in asked[1], \
        "unchanged round must point at the current rev"
    assert "widget.go" in asked[1], "the clarifying answer must be shown"
    assert "## Goal / Acceptance" not in asked[1], \
        "pointer banner must not re-attach the report"
    assert "plan-report rev 2" in asked[2]
    assert "Change note:" in asked[2] and "REVISED PLAN: skip S6" in asked[2]
    assert "WARNING" in asked[3] and \
        "keeping plan-report rev 2 from round 3" in asked[3], \
        "malformed reply must warn-and-keep"
    assert task.status == "in_progress", "no status churn from the gate"
    assert len(task.entries) == entries_before + 1, \
        "exactly one session-log entry (no plan entry)"
    assert task.entries[-1].session_id == "fake-agent-007", \
        "plan-gate sid must not become the dev session-log sid"
    assert not FakeAgent.script
    print("scenario 6 (--plan-gate plan-report: revise → unchanged pointer → "
          "warn-and-keep → confirm delivers report): PASS")


def scenario_7_cli_event_parsers(repo: Path) -> None:
    """ClaudeSession/CodexSession JSONL event digestion: [tool]/[text] lines,
    error flagging, codex session-id capture."""
    orch = new_orch()

    cs = o.ClaudeSession.__new__(o.ClaudeSession)
    cs.orch, cs.sid = orch, "cc-sid"
    cs.model, cs.effort = "claude-opus-5", "max"
    cs._hb = o.Heartbeat(orch.flog)
    cs._handle_event({"type": "result", "parent_tool_use_id": "child"}, [])
    assert "still running" in cs._hb._beat_line(30)
    cs._handle_event({"type": "result", "subtype": "success"}, [])
    assert "awaiting process exit" in cs._hb._beat_line(30)
    cs._hb = None
    chunks: list[str] = []
    assert cs._handle_event(
        {"type": "assistant", "message": {
            "model": "claude-opus-5",
            "usage": {"input_tokens": 10, "output_tokens": 2},
            "content": [
                {"type": "tool_use", "name": "Bash",
                 "input": {"command": "go test ./..."}},
                {"type": "text", "text": "done"}]}}, chunks) is None
    # thinking_tokens bursts (claude 2.1.199: one event per ~1.5s of
    # thinking, 237 observed in one session) collapse to ONE line; a
    # non-thinking event ends the burst so the next burst logs again
    for _ in range(5):
        assert cs._handle_event(
            {"type": "system", "subtype": "thinking_tokens"}, chunks) is None
    cs._handle_event({"type": "system", "subtype": "compact"}, chunks)
    for _ in range(3):
        cs._handle_event({"type": "system", "subtype": "thinking_tokens"},
                         chunks)
    # context = per-request usage of the latest MAIN-thread assistant event;
    # subagent events (parent_tool_use_id) and the result event's cumulative
    # usage must both be ignored
    cs._handle_event(
        {"type": "assistant", "parent_tool_use_id": None,
         "message": {"content": [], "usage": {
             "input_tokens": 100, "cache_read_input_tokens": 1000,
             "cache_creation_input_tokens": 50, "output_tokens": 7}}},
        chunks)
    assert cs.context_tokens == 1157, cs.context_tokens
    cs._handle_event(
        {"type": "assistant", "parent_tool_use_id": "tu_01",
         "message": {"content": [], "usage": {"input_tokens": 5}}}, chunks)
    assert cs.context_tokens == 1157, "subagent usage must not overwrite"
    assert cs._handle_event(
        {"type": "result", "subtype": "error", "is_error": True,
         "usage": {"input_tokens": 1_890_000}},
        chunks) == "error"
    assert cs.context_tokens == 1157, \
        "cumulative result usage must not be used as a context signal"
    assert chunks == ["done"]

    xs = o.CodexSession.__new__(o.CodexSession)
    xs.orch, xs.sid = orch, None
    xs.model, xs.effort = "gpt-5.5", "xhigh"
    chunks = []
    xs._handle_event(
        {"type": "session_meta",
         "payload": {"session_id": "codex-123", "cli_version": "0.142.5"}},
        chunks)
    assert xs.sid == "codex-123", "codex sid must be captured from the stream"
    xs._handle_event(
        {"type": "turn_context",
         "payload": {"model": "gpt-5.5", "effort": "xhigh",
                     "sandbox_policy": {"type": "danger-full-access"}}},
        chunks)
    xs._handle_event({"type": "item.completed",
                      "item": {"type": "agent_message",
                               "text": "verdict below"}}, chunks)
    assert chunks == ["verdict below"]
    xs._handle_event(
        {"type": "event_msg", "payload": {"type": "token_count", "info": {
            "last_token_usage": {
                "input_tokens": 100, "cached_input_tokens": 90,
                "output_tokens": 5, "reasoning_output_tokens": 3,
                "total_tokens": 108},
            "model_context_window": 258400}}},
        chunks)
    xs._handle_event({"type": "turn.completed",
                      "usage": {"input_tokens": 2_900_000}}, chunks)
    assert xs.context_tokens == 0, \
        "cumulative turn.completed usage must not be used as context"
    assert xs._handle_event(
        {"type": "error",
         "message": "Reconnecting... 2/5 (request timed out)"},
        chunks) is None, "transient codex reconnect must not fail the turn"
    assert xs._handle_event({"type": "error"}, chunks) is None, \
        "bare codex error after reconnect is part of the retry sequence"
    assert xs._handle_event({"type": "turn.failed", "message": "boom"},
                            chunks) == "error"
    record = o._session_map_load().get("codex-123", {})
    assert (record.get("tool"), record.get("model"), record.get("effort")) \
        == ("codex", xs.model, xs.effort), \
        f"codex must record its launch pair with the discovered sid: {record}"

    xs_unknown = o.CodexSession.__new__(o.CodexSession)
    xs_unknown.orch, xs_unknown.sid = orch, "codex-unknown-error"
    xs_unknown.model, xs_unknown.effort = "gpt-5.5", "xhigh"
    assert xs_unknown._handle_event(
        {"type": "error", "message": "model unavailable"}, []) == "error"
    assert xs_unknown._handle_event({"type": "error"}, []) == "error"

    class FakeCodexProc:
        pid = 4242
        returncode = 0

        def __init__(self) -> None:
            self.stdout = iter([
                json.dumps({"type": "thread.started",
                            "thread_id": "codex-turn"}) + "\n",
                json.dumps({"type": "error",
                            "message": "Reconnecting... 3/5 "
                                       "(request timed out)"}) + "\n",
                json.dumps({"type": "item.completed",
                            "item": {"type": "agent_message",
                                     "text": "still finished"}}) + "\n",
                json.dumps({"type": "turn.completed"}) + "\n",
            ])
            self.stderr = types.SimpleNamespace(read=lambda: "")

        def wait(self) -> int:
            return self.returncode

    prev_popen = o.subprocess.Popen
    try:
        o.subprocess.Popen = lambda *_args, **_kw: FakeCodexProc()
        xs_turn = o.CodexSession(orch, "gpt-5.5", "xhigh")
        result = xs_turn.turn("review after transient reconnect")
    finally:
        o.subprocess.Popen = prev_popen
    assert result.status == "finished", \
        "recoverable codex error event plus exit 0 must finish"
    assert result.text == "still finished"

    # codex context estimate = rollout transcript chars / 4 (Stop-hook style)
    import os as _os
    home = Path(tempfile.mkdtemp(prefix="codex-home-"))
    day = home / "sessions" / "2026" / "07" / "04"
    day.mkdir(parents=True)
    (day / "rollout-2026-07-04T00-00-00-codex-123.jsonl").write_text(
        "x" * 4000)
    prev = _os.environ.get("CODEX_HOME")
    _os.environ["CODEX_HOME"] = str(home)
    try:
        xs._update_context()
    finally:
        if prev is None:
            _os.environ.pop("CODEX_HOME", None)
        else:
            _os.environ["CODEX_HOME"] = prev
    assert xs.context_tokens == 1000, xs.context_tokens

    xs2 = o.CodexSession.__new__(o.CodexSession)
    xs2.orch, xs2.sid = orch, "codex-rollout"
    xs2.model, xs2.effort = "gpt-5.5", "xhigh"
    home2 = Path(tempfile.mkdtemp(prefix="codex-home-"))
    day2 = home2 / "sessions" / "2026" / "07" / "04"
    day2.mkdir(parents=True)
    rollout = day2 / "rollout-2026-07-04T00-00-01-codex-rollout.jsonl"
    rollout.write_text("\n".join([
        json.dumps({"type": "thread.started",
                    "thread_id": "codex-rollout"}),
        json.dumps({"type": "turn_context", "payload": {
            "model": "gpt-5.5",
            "effort": "xhigh",
            "sandbox_policy": {"type": "danger-full-access"},
            "collaboration_mode": {"settings": {
                "model": "gpt-5.5",
                "reasoning_effort": "xhigh"}}}}),
        json.dumps({"type": "turn.completed", "usage": {
            "input_tokens": 99}}),
    ]))
    prev = _os.environ.get("CODEX_HOME")
    _os.environ["CODEX_HOME"] = str(home2)
    try:
        xs2._update_context()
    finally:
        if prev is None:
            _os.environ.pop("CODEX_HOME", None)
        else:
            _os.environ["CODEX_HOME"] = prev
    assert xs2.context_tokens == rollout.stat().st_size // 4

    log = orch.log_file.read_text()
    assert "[tool] Bash" in log and "[text]" in log
    assert ("claude observed response model=claude-opus-5 "
            "requested_model=claude-opus-5 requested_effort=max") in log
    assert "codex observed context model=gpt-5.5 effort=xhigh" in log
    assert "codex observed context model=gpt-5.5 effort=xhigh" \
        " requested_model=gpt-5.5 requested_effort=xhigh" \
        " sandbox=danger-full-access source=rollout" in log
    assert "[status] error \"Reconnecting... 2/5 (request timed out)\"" in log
    assert ("codex token usage usage=input=100,cached=90,output=5,"
            "reasoning=3,total=108 context_window=258400") in log
    assert log.count("thinking_tokens (burst") == 2, \
        "each thinking burst must log exactly once (2 bursts scripted)"
    assert "[status] compact" in log, "burst-breaking event still logs"
    print("scenario 7 (CLI JSONL event parsers): PASS")


def scenario_8_cursor_effort_selection(repo: Path) -> None:
    """CursorBackend maps --dev-effort/--review-effort onto the right
    ModelSelection param axis; unset effort keeps the bare model id."""
    orch = new_orch()
    b = o.CursorBackend(orch, "claude-opus-5", "gpt-5.5", api_key=None,
                        dev_effort="max", review_effort="xhigh")
    assert b._model_selection("dev") == {
        "id": "claude-opus-5",
        "params": [{"id": "effort", "value": "max"}]}
    assert b._model_selection("review") == {
        "id": "gpt-5.5",
        "params": [{"id": "reasoning", "value": "extra-high"}]}, \
        "canonical xhigh must translate to cursor's extra-high"
    assert b.describe("dev") == "cursor:claude-opus-5@max"
    b2 = o.CursorBackend(orch, "claude-opus-5", "gpt-5.5", api_key=None)
    assert b2._model_selection("dev") == "claude-opus-5", \
        "no effort → bare id → catalog default variant"
    assert b2.describe("review") == "cursor:gpt-5.5"
    # codex adapter accepts the cursor spelling too
    xs = o.CodexSession.__new__(o.CodexSession)
    o.CodexSession.__init__(xs, orch, "gpt-5.5", "extra-high")
    assert xs.effort == "xhigh", "extra-high must translate to codex's xhigh"
    # startup allowlist: the server accepts bogus values silently, so the
    # orchestrator must refuse them client-side
    assert o.effort_error("effort", None) is None, "unset effort is fine"
    assert o.effort_error("effort", "max") is None
    assert o.effort_error("effort", "xhigh") is None
    assert o.effort_error("reasoning", "extra-high") is None, "alias spelling"
    assert o.effort_error("reasoning", "minimal") is None
    err = o.effort_error("effort", "hgih")
    assert err and "invalid effort 'hgih'" in err and "low" in err, err
    assert o.effort_error("reasoning", "max") is None
    assert o.effort_error("reasoning", "ultra"), \
        "unconfigured reasoning tiers must still be refused"
    assert o.effort_error("effort", "extra-high"), \
        "extra-high is a gpt/codex spelling, not a claude effort"
    print("scenario 8 (effort aliases + startup allowlist): PASS")


def scenario_9_dispute_escalation(repo: Path) -> None:
    """A `Dispute-unresolved:` marker in a review entry escalates to the
    human immediately (round 1, budget untouched), and the next dev prompt
    is a remediation session carrying the ruling."""
    p = repo / ".ai-tasks" / f"{TASK_ID}.md"
    pending = o.parse_task(p).unreviewed_dev_sids()
    assert pending, "scenario 6 must have left an unreviewed dev entry"

    def review_disputed(agent: FakeAgent, prompt: str) -> None:
        t = p.read_text()
        for sid in pending:
            t += (f"\n### 2026-01-07 / {agent.agent_id} / review of {sid} / "
                  "(in_progress → in_progress)\n"
                  "- Verdict: changes-requested\n"
                  "- Group: dev-zzzz-9999\n"
                  "- Findings: correctness: double-count still present\n"
                  "- Dispute-unresolved: dev disputes the double-count "
                  "finding; I verified against the code and still hold it "
                  "valid\n")
        p.write_text(t)
        claim(p, agent)

    asked: list[str] = []

    def fake_ask(banner: str, kind: str = "") -> str:
        asked.append(banner)
        assert kind == "dispute-unresolved", kind
        return "dev is right: rows are pre-batch, drop the finding"

    FakeAgent.script = [review_disputed]
    orch = new_orch()
    orch.ask_human = fake_ask
    orch.loop()
    assert asked and "DISPUTE UNRESOLVED" in asked[0], asked
    assert orch.pending_ruling == \
        "dev is right: rows are pre-batch, drop the finding"
    log = orch.log_file.read_text()
    assert "escalating immediately" in log, "must not wait for the budget"

    prompt = orch.dev_prompt("probe-sid")
    assert "REMEDIATION SESSION" in prompt, \
        "changes-requested must force a remediation-only dev prompt"
    assert "HUMAN RULING" in prompt and "rows are pre-batch" in prompt
    print("scenario 9 (dispute-unresolved → immediate escalation + "
          "remediation prompt): PASS")


def scenario_10_context_budget(repo: Path) -> None:
    """Context over budget: violations get ONE wrap-up instruction (not the
    generic followup); once discipline is met, no further turns are sent
    into the oversized conversation. Scenario 9 left a changes-requested
    verdict, so this dev session is a REMEDIATION — its wrap-up instructs
    the CONDITIONAL continuation marker (remediation-only)."""
    p = repo / ".ai-tasks" / f"{TASK_ID}.md"
    FakeRun.conversation_chars = 1_200_000  # ≈300k tokens > 200k budget

    def dev_violates(agent: FakeAgent, prompt: str) -> None:
        bump_est(p, agent)  # claim-time increment (part of the claim)
        (repo / "wip.txt").write_text("dirty")  # dirty tree, no log entry

    def wrap_up(agent: FakeAgent, prompt: str) -> None:
        assert "execute its wrap-up variant in full" in prompt, \
            "over-budget violation must get the full-procedure instruction"
        assert "Do NOT start any new work" in prompt
        assert "ONLY if your remediation fix set is not yet complete" \
            in prompt, "remediation wrap-up must carry the conditional flag"
        assert "fix-set: open" in prompt
        (repo / "wip.txt").unlink()
        p.write_text(p.read_text() + (
            f"\n### 2026-01-08 / {agent.agent_id} / "
            "(in_progress → in_progress)\n"
            "- Done: partial fix; wrapped up over context budget\n"
            "- Next: fresh session continues\n"
            "- Open: none\n"))
        set_fix_set(p, "open")

    FakeAgent.script = [dev_violates, wrap_up]
    orch = new_orch()
    orch.ask_human = lambda banner: (_ for _ in ()).throw(
        AssertionError("wrap-up within followup budget must not escalate"))
    orch.loop()
    log = orch.log_file.read_text()
    assert "context budget exceeded" in log, "wrap-up branch must log"
    assert "handing off to a fresh session" in log, \
        "clean over-budget session must end without further turns"
    assert not FakeAgent.script
    FakeRun.conversation_chars = 0
    print("scenario 10 (context budget → wrap-up → fresh-session handoff): "
          "PASS")


def scenario_11_continuation_same_role(repo: Path) -> None:
    """After a REMEDIATION continuation-marked wrap-up (scenario 10; latest
    verdict is changes-requested), the next turn is DEV remediation again;
    re-review is deferred until the fix set completes. Even with --plan-gate,
    remediation sessions skip the preflight gate because the review findings
    are already the plan."""
    p = repo / ".ai-tasks" / f"{TASK_ID}.md"
    task = o.parse_task(p)
    assert task.fix_set == "open", \
        "scenario 10 must have left an open fix set"
    assert task.review_entries[-1].verdict == "changes-requested", \
        "the flag is honored only with an open remediation"
    assert task.unreviewed_dev_sids(), "split entries are pending review"

    def dev_completes(agent: FakeAgent, prompt: str) -> None:
        assert f"task {TASK_ID}" in prompt, "must be a dev-role prompt"
        assert "REMEDIATION SESSION" in prompt, \
            "continuation of an open fix set is a remediation session"
        assert ("===== BEGIN .ai-protocol/protocols/dev-remediation.md "
                "=====") in prompt, \
            "the caller must inject the remediation contract"
        assert ("===== BEGIN .ai-protocol/protocols/dev-advancement.md "
                "=====") not in prompt, \
            "a remediation prompt must not carry the advancement contract"
        bump_est(p, agent)
        p.write_text(p.read_text() + (
            f"\n### 2026-01-08 / {agent.agent_id} / "
            "(in_progress → in_progress)\n"
            "- Done: completed the fix set; ends as one reviewable unit "
            "(narrating `fix-set` in prose must stay inert)\n"
            "- Next: re-review\n- Open: none\n"))
        set_fix_set(p, None)

    FakeAgent.script = [dev_completes]
    orch = new_orch(plan_gate=True)
    orch.ask_human = lambda banner, kind="": (_ for _ in ()).throw(
        AssertionError(f"unexpected escalation ({kind}): {banner[:200]}"))
    orch.loop()
    log = orch.log_file.read_text()
    assert "remediation continuation: resuming dev" in log
    assert "plan-gate start" not in log, \
        "remediation dev sessions should not run the plan gate"
    assert "review session start" not in log, \
        "re-review must be deferred while the fix set is open"
    assert "dev session start" in log
    # fix set now complete (flag back to complete) → next turn is review
    task = o.parse_task(p)
    assert task.fix_set != "open"
    assert len(task.unreviewed_dev_sids()) >= 2, \
        "both split remediation entries await the batched re-review"
    print("scenario 11 (remediation continuation → same-role dev resume, "
          "re-review deferred): PASS")


def scenario_12_est_increment_enforced(repo: Path) -> None:
    """A dev session that forgets to bump session-est gets a followup."""
    p = repo / ".ai-tasks" / f"{TASK_ID}.md"
    for sid in o.parse_task(p).unreviewed_dev_sids():
        append_review(repo, "rev-cleanup2", sid, "pass", sid, "in_progress")

    def forgets_est(agent: FakeAgent, prompt: str) -> None:
        assert "ENTRY CHECKLIST" in prompt, "dev entry checklist missing"
        assert ("===== BEGIN .ai-protocol/protocols/dev-advancement.md "
                "=====") in prompt, \
            "the caller must inject the advancement contract"
        assert ("===== BEGIN .ai-protocol/protocols/dev-remediation.md "
                "=====") not in prompt, \
            "an advancement prompt must not carry the remediation contract"
        assert "session-est: 6/6 → 7/7" in prompt, \
            "est increment must be instantiated with concrete values"
        assert "POST-SESSION CHECKS" in prompt, "check preview missing"
        assert "ONLY when the whole scope is complete" in prompt, \
            "advancement status menu must be in the preview"
        assert "frontmatter `fix-set` is not set" in prompt, \
            "fix-set-closed rule must be in the advancement preview"
        assert "when present, is exactly `open`" not in prompt, \
            "fix-set-value is remediation-only preview text"
        p.write_text(p.read_text() + (
            f"\n### 2026-01-09 / {agent.agent_id} / "
            "(in_progress → in_progress)\n"
            "- Done: work\n- Next: more\n"
            "- Open: none\n"))
        set_fix_set(p, "open")

    def fixes_all(agent: FakeAgent, prompt: str) -> None:
        assert "session-est not incremented" in prompt, \
            "followup must cite the est violation"
        assert "declared only by a remediation" in prompt, \
            "followup must cite the illegal advancement fix-set flag"
        assert "does not match this session's id" in prompt, \
            "followup must cite the claim-sid violation"
        set_fix_set(p, None)
        bump_est(p, agent)

    FakeAgent.script = [forgets_est, fixes_all]
    orch = new_orch()
    orch.ask_human = lambda banner: (_ for _ in ()).throw(
        AssertionError("unexpected escalation"))
    orch.loop()
    assert not FakeAgent.script, "est-fix followup must be consumed"
    print("scenario 12 (est increment + advancement no-marker enforced): "
          "PASS")


def scenario_13_final_gate_loop(repo: Path) -> None:
    """Transition table end-to-end at the final gate: reject keeps
    final_review → dev remediation (status untouched) → re-review pass →
    completed → close-out archives."""
    tid = "2026-01-02-final-loop"
    p = repo / ".ai-tasks" / f"{tid}.md"
    p.write_text(f"""---
id: {tid}
status: final_review
session-est: 1/1
blockers: []
claimed-by: dev-ffff-0001@2026-01-10T00:00:00Z
---

# Final-gate loop mock

## Session log

### 2026-01-10 / dev-ffff-0001 / (in_progress → final_review)
- Done: whole scope implemented
- Next: final review
- Open: none
""")
    idx = repo / ".ai-tasks" / "index.md"
    idx.write_text(idx.read_text() + f"| [{tid}]({tid}.md) | final_review | mock |\n")

    def gate_rejects(agent: FakeAgent, prompt: str) -> None:
        p.write_text(p.read_text() + (
            f"\n### 2026-01-10 / {agent.agent_id} / review of dev-ffff-0001 "
            "/ (final_review → final_review)\n"
            "- Verdict: changes-requested\n- Group: dev-ffff-0001\n"
            "- Findings: correctness: off-by-one in cap check\n"))
        claim(p, agent)

    def remediates(agent: FakeAgent, prompt: str) -> None:
        assert "REMEDIATION SESSION" in prompt
        assert "keep `final_review` UNCHANGED" in prompt, \
            "remediation menu must be instantiated with the entry status"
        bump_est(p, agent)
        p.write_text(p.read_text() + (
            f"\n### 2026-01-10 / {agent.agent_id} / "
            "(final_review → final_review)\n"
            "- Done: fixed the cap check; status untouched per the table\n"
            "- Next: re-review\n- Open: none\n"))

    def gate_passes(agent: FakeAgent, prompt: str) -> None:
        task = o.parse_task(p)
        rem_sid = [e.session_id for e in task.entries if not e.is_review][-1]
        t = p.read_text()
        t = o.re.sub(r"^status:.*$", "status: completed", t,
                     flags=o.re.MULTILINE)
        p.write_text(t + (
            f"\n### 2026-01-10 / {agent.agent_id} / review of {rem_sid} / "
            "(final_review → completed)\n"
            "- Verdict: pass\n- Group: dev-ffff-0001\n- Findings: resolved\n"))
        claim(p, agent)

    def closes_out(agent: FakeAgent, prompt: str) -> None:
        assert "/ai-sync-v2" in prompt
        # The skill path handed to the close-out session is the deployed
        # repository-local one, not a personal-level (home) copy: that set is
        # retired, so a home-rooted path reads nothing.
        assert str(repo / ".claude" / "skills" / "ai-sync-v2" / "SKILL.md") \
            in prompt, prompt
        (repo / ".ai-tasks" / "archive").mkdir(exist_ok=True)
        p.rename(repo / ".ai-tasks" / "archive" / p.name)
        idx.write_text("\n".join(
            ln for ln in idx.read_text().splitlines() if tid not in ln) + "\n")
        report_remaining(repo)

    FakeAgent.script = [gate_rejects, remediates, gate_passes, closes_out]
    orch = o.Orchestrator(tid, "mock-dev-model", "mock-review-model",
                          api_key=None, once=False, max_sessions=10)
    orch.log_file = Path(tempfile.mkstemp(suffix=".log")[1])
    orch.ask_human = lambda banner: (_ for _ in ()).throw(
        AssertionError("no escalation expected: " + banner[:200]))
    orch.loop()
    log = orch.log_file.read_text()
    assert "final-gate rejection: dispatching dev remediation" in log
    assert "close-out done" in log
    assert (repo / ".ai-tasks" / "archive" / f"{tid}.md").exists()
    assert not FakeAgent.script
    print("scenario 13 (final gate: reject stays final_review → remediation "
          "→ pass → completed → close-out): PASS")


def scenario_14_blocked_review_resume(repo: Path) -> None:
    """A blocked REVIEW session (any session may block — here a final
    gate escalating a ruling) resumes with the REVIEW role, and post-checks
    key on the status it entered with (left side of `→ blocked` in its
    entry heading): restoring final_review must pass without a violation
    followup, and the loop then dispatches dev remediation."""
    tid = "2026-01-03-blocked-review"
    p = repo / ".ai-tasks" / f"{tid}.md"
    p.write_text(f"""---
id: {tid}
status: blocked
session-est: 1/2
blockers: [external:does the deferred style finding gate completion?]
claimed-by: rev-gate-0001@2026-01-11T00:00:00Z
---

# Blocked final-gate review mock

## Session log

### 2026-01-11 / dev-gggg-0001 / (in_progress → final_review)
- Done: whole scope implemented
- Next: final gate
- Open: none

### 2026-01-11 / rev-gate-0001 / review of dev-gggg-0001 / (final_review → blocked)
- Findings: correctness: cap check off-by-one (ruling pending)
- Open: need a ruling whether the deferred item gates completion
""")

    asked: list[str] = []

    def fake_ask(banner: str, kind: str = "") -> str:
        asked.append(banner)
        assert kind == "blocked", kind
        return "changes required — hand it back to dev"

    def resume_behavior(agent: FakeAgent, prompt: str) -> None:
        assert agent.agent_id == "rev-gate-0001", "must resume the blocked sid"
        assert "The human answered your blocker" in prompt
        assert "pre-blocked value" in prompt
        t = p.read_text()
        t = o.re.sub(r"^status:.*$", "status: final_review", t,
                     flags=o.re.MULTILINE)
        t = o.re.sub(r"^blockers:.*$", "blockers: []", t, flags=o.re.MULTILINE)
        # amend the (still last) review entry with the concluded verdict
        t += "- Verdict: changes-requested\n- Group: dev-gggg-0001\n"
        p.write_text(t)

    def remediates(agent: FakeAgent, prompt: str) -> None:
        assert "REMEDIATION SESSION" in prompt
        bump_est(p, agent)
        p.write_text(p.read_text() + (
            f"\n### 2026-01-11 / {agent.agent_id} / "
            "(final_review → final_review)\n"
            "- Done: fixed the cap check\n- Next: re-review\n- Open: none\n"))

    roles: list[str] = []
    n0 = len(FakeAgent.prompts)
    FakeAgent.script = [resume_behavior, remediates]
    orch = o.Orchestrator(tid, "mock-dev-model", "mock-review-model",
                          api_key=None, once=True, max_sessions=10)
    orch.log_file = Path(tempfile.mkstemp(suffix=".log")[1])
    orch.ask_human = fake_ask
    orig_resume = orch.backend.resume_session
    orch.backend.resume_session = (
        lambda sid, role: roles.append(role) or orig_resume(sid, role))
    orch.loop()
    assert asked and "BLOCKED by review session rev-gate-0001" in asked[0], \
        asked
    assert roles == ["review"], f"resume must use the review role: {roles}"
    new_prompts = FakeAgent.prompts[n0:]
    assert len(new_prompts) == 2, new_prompts
    assert not any("Protocol violation" in pr for pr in new_prompts), \
        "restoring final_review must satisfy the review post-checks " \
        "(status keyed on the pre-blocked value, not on `blocked`)"
    log = orch.log_file.read_text()
    assert "resuming blocked review session rev-gate-0001" in log
    assert "final-gate rejection: dispatching dev remediation" in log
    assert o.parse_task(p).status == "final_review"
    assert not FakeAgent.script
    print("scenario 14 (blocked review → review-role resume, pre-blocked "
          "status post-checks): PASS")


def scenario_15_native_closeout_archival(repo: Path) -> None:
    """cc-codex seam (crashed live 2026-07-04): a final-gate pass trips the
    review session's NATIVE Stop hook, which runs /ai-sync-v2 INSIDE the
    session — the task file is already archived when post-checks run. The
    orchestrator must recognize the fait accompli (skip post-checks, verify
    close-out, exit cleanly) instead of crashing on the vanished file."""
    tid = "2026-01-04-native-closeout"
    p = repo / ".ai-tasks" / f"{tid}.md"
    p.write_text(f"""---
id: {tid}
status: final_review
session-est: 1/1
blockers: []
claimed-by: dev-hhhh-0001@2026-01-12T00:00:00Z
---

# Native close-out mock

## Session log

### 2026-01-12 / dev-hhhh-0001 / (in_progress → final_review)
- Done: whole scope implemented
- Next: final gate
- Open: none
""")
    idx = repo / ".ai-tasks" / "index.md"
    idx.write_text(idx.read_text()
                   + f"| [{tid}]({tid}.md) | final_review | mock |\n")

    def gate_passes_then_native_closeout(agent: FakeAgent, prompt: str) -> None:
        t = p.read_text()
        t = o.re.sub(r"^status:.*$", "status: completed", t,
                     flags=o.re.MULTILINE)
        t += (f"\n### 2026-01-12 / {agent.agent_id} / review of "
              "dev-hhhh-0001 / (final_review → completed)\n"
              "- Verdict: pass\n- Group: dev-hhhh-0001\n- Findings: none\n")
        p.write_text(t)
        # ...then the native Stop hook chain runs ai-sync-v2 in-session:
        (repo / ".ai-tasks" / "archive").mkdir(exist_ok=True)
        p.rename(repo / ".ai-tasks" / "archive" / p.name)
        idx.write_text("\n".join(ln for ln in idx.read_text().splitlines()
                                 if tid not in ln) + "\n")
        report_remaining(repo)

    FakeAgent.script = [gate_passes_then_native_closeout]
    orch = o.Orchestrator(tid, "mock-dev-model", "mock-review-model",
                          api_key=None, once=False, max_sessions=10)
    orch.log_file = Path(tempfile.mkstemp(suffix=".log")[1])
    orch.ask_human = lambda banner: (_ for _ in ()).throw(
        AssertionError("clean native close-out must not escalate: "
                       + banner[:200]))
    orch.loop()
    log = orch.log_file.read_text()
    assert "archived mid-session" in log, "must recognize the fait accompli"
    assert "close-out done (performed in-session by the native hook" in log
    assert "status=completed+archived" in log
    assert (repo / ".ai-tasks" / "archive" / f"{tid}.md").exists()
    assert not FakeAgent.script
    print("scenario 15 (native in-session close-out → recognized, clean "
          "exit): PASS")


def scenario_16_advancement_wrapup_review_next(repo: Path) -> None:
    """An ADVANCEMENT session over the context budget wraps up WITHOUT the
    continuation marker (one dev session = one reviewable unit), and
    the next dispatched turn is a REVIEW of its landed work — never another
    dev session."""
    tid = "2026-01-05-adv-wrapup"
    p = repo / ".ai-tasks" / f"{tid}.md"
    p.write_text(f"""---
id: {tid}
status: in_progress
session-est: 1/3
blockers: []
claimed-by: dev-iiii-0001@2026-01-13T00:00:00Z
---

# Advancement wrap-up mock

## Session log

### 2026-01-13 / dev-iiii-0001 / (pending → in_progress)
- Done: chunk 1 landed
- Next: chunk 2
- Open: none

### 2026-01-13 / rev-0-adv / review of dev-iiii-0001 / (in_progress → in_progress)
- Verdict: pass
- Group: dev-iiii-0001
- Findings: none
""")

    def dev_violates_adv(agent: FakeAgent, prompt: str) -> None:
        bump_est(p, agent)
        (repo / "wip2.txt").write_text("dirty")

    def wrap_up_adv(agent: FakeAgent, prompt: str) -> None:
        assert "execute its wrap-up variant in full" in prompt
        assert "your landed slice is a complete reviewable unit" in prompt, \
            "advancement wrap-up must carry the advancement note"
        assert "ONLY if your remediation fix set" not in prompt, \
            "remediation clause must not leak into an advancement wrap-up"
        (repo / "wip2.txt").unlink()
        p.write_text(p.read_text() + (
            f"\n### 2026-01-13 / {agent.agent_id} / "
            "(in_progress → in_progress)\n"
            "- Done: chunk 2 partially landed; wrapped up over budget\n"
            "- Next: chunk 3\n- Open: none\n"))

    FakeRun.conversation_chars = 1_200_000
    FakeAgent.script = [dev_violates_adv, wrap_up_adv]
    orch = o.Orchestrator(tid, "mock-dev-model", "mock-review-model",
                          api_key=None, once=True, max_sessions=10)
    orch.log_file = Path(tempfile.mkstemp(suffix=".log")[1])
    orch.ask_human = lambda banner: (_ for _ in ()).throw(
        AssertionError("unexpected escalation"))
    orch.loop()
    FakeRun.conversation_chars = 0
    log1 = orch.log_file.read_text()
    assert "context budget exceeded" in log1
    assert "dev session start" in log1
    assert "review session start" not in log1
    task = o.parse_task(p)
    assert task.fix_set != "open", \
        "advancement wrap-up entry must not carry the marker"
    assert task.unreviewed_dev_sids(), "landed work must be pending review"

    # fresh orchestrator: the next turn MUST be a review of the wrapped work
    def reviews_it(agent: FakeAgent, prompt: str) -> None:
        t = p.read_text()
        for sid_ in o.parse_task(p).unreviewed_dev_sids():
            t += (f"\n### 2026-01-13 / {agent.agent_id} / review of {sid_} "
                  "/ (in_progress → in_progress)\n- Verdict: pass\n"
                  f"- Group: {sid_}\n- Findings: none\n")
        p.write_text(t)
        claim(p, agent)

    FakeAgent.script = [reviews_it]
    orch2 = o.Orchestrator(tid, "mock-dev-model", "mock-review-model",
                           api_key=None, once=True, max_sessions=10)
    orch2.log_file = Path(tempfile.mkstemp(suffix=".log")[1])
    orch2.ask_human = lambda banner: (_ for _ in ()).throw(
        AssertionError("unexpected escalation"))
    orch2.loop()
    log2 = orch2.log_file.read_text()
    assert "review session start" in log2, \
        "after an advancement wrap-up the next turn is REVIEW, not dev"
    assert not FakeAgent.script
    print("scenario 16 (advancement wrap-up: no marker + review next): PASS")


def scenario_17_final_review_stall(repo: Path) -> None:
    """§5.6 stall: everything reviewed, status stuck at final_review, and the
    latest review verdict is NOT changes-requested (no verdict-driven
    handback). A dumb scheduler doesn't loop: it asks for a ruling and
    dispatches a FRESH review carrying it."""
    tid = "2026-01-06-final-stall"
    p = repo / ".ai-tasks" / f"{tid}.md"
    p.write_text(f"""---
id: {tid}
status: final_review
session-est: 1/1
blockers: []
claimed-by: rev-stall-0001@2026-01-14T00:00:00Z
---

# final_review stall mock

## Session log

### 2026-01-14 / dev-jjjj-0001 / (in_progress → final_review)
- Done: whole scope implemented
- Next: final gate
- Open: none

### 2026-01-14 / rev-stall-0001 / review of dev-jjjj-0001 / (final_review → final_review)
- Verdict: pass
- Group: dev-jjjj-0001
- Findings: none (session died before concluding the gate)
""")

    asked: list[str] = []

    def fake_ask(banner: str, kind: str = "") -> str:
        asked.append(banner)
        assert kind == "final-review-stall", kind
        return "re-run the gate; the deferred style item does not block"

    def fresh_review_concludes(agent: FakeAgent, prompt: str) -> None:
        assert f"review {tid}" in prompt, "must be a review-role prompt"
        assert ("HUMAN RULING (binding): re-run the gate" in prompt), \
            "the stall ruling must ride the fresh review prompt"
        assert "pending review set at dispatch: (empty)" in prompt, \
            "stall means nothing is pending"
        t = p.read_text()
        t = o.re.sub(r"^status:.*$", "status: completed", t,
                     flags=o.re.MULTILINE)
        t += (f"\n### 2026-01-14 / {agent.agent_id} / review of "
              "dev-jjjj-0001 / (final_review → completed)\n"
              "- Verdict: pass\n- Group: dev-jjjj-0001\n"
              "- Findings: ledger clean; ruling applied\n")
        p.write_text(t)
        claim(p, agent)

    FakeAgent.script = [fresh_review_concludes]
    orch = o.Orchestrator(tid, "mock-dev-model", "mock-review-model",
                          api_key=None, once=True, max_sessions=10)
    orch.log_file = Path(tempfile.mkstemp(suffix=".log")[1])
    orch.ask_human = fake_ask
    orch.loop()
    assert asked and "final_review with no unreviewed dev sessions" \
        in asked[0], asked
    assert o.parse_task(p).status == "completed"
    log = orch.log_file.read_text()
    assert "review session start" in log, "stall must dispatch a review"
    assert "dev session start" not in log, "stall never dispatches dev"
    assert not FakeAgent.script
    print("scenario 17 (final_review stall → ruling → fresh review): PASS")


def scenario_18_native_closeout_incomplete(repo: Path) -> None:
    """§5.7 / _verify_native_closeout ask_human path: the native hook chain
    archived the task mid-session but left the close-out INCOMPLETE (index
    row still present, tree dirty). The orchestrator must list exactly those
    problems and pause for manual completion instead of exiting clean."""
    tid = "2026-01-07-native-incomplete"
    p = repo / ".ai-tasks" / f"{tid}.md"
    p.write_text(f"""---
id: {tid}
status: final_review
session-est: 1/1
blockers: []
claimed-by: dev-kkkk-0001@2026-01-15T00:00:00Z
---

# Incomplete native close-out mock

## Session log

### 2026-01-15 / dev-kkkk-0001 / (in_progress → final_review)
- Done: whole scope implemented
- Next: final gate
- Open: none
""")
    idx = repo / ".ai-tasks" / "index.md"
    idx.write_text(idx.read_text()
                   + f"| [{tid}]({tid}.md) | final_review | mock |\n")
    leftover = repo / "leftover.txt"

    def gate_passes_sloppy_closeout(agent: FakeAgent, prompt: str) -> None:
        t = p.read_text()
        t = o.re.sub(r"^status:.*$", "status: completed", t,
                     flags=o.re.MULTILINE)
        t += (f"\n### 2026-01-15 / {agent.agent_id} / review of "
              "dev-kkkk-0001 / (final_review → completed)\n"
              "- Verdict: pass\n- Group: dev-kkkk-0001\n- Findings: none\n")
        p.write_text(t)
        # native ai-sync archives the file but forgets the index row AND
        # leaves an uncommitted artifact:
        (repo / ".ai-tasks" / "archive").mkdir(exist_ok=True)
        p.rename(repo / ".ai-tasks" / "archive" / p.name)
        leftover.write_text("absorption scratch")
        report_remaining(repo)

    asked: list[str] = []

    def fake_ask(banner: str, kind: str = "") -> str:
        asked.append(banner)
        assert kind == "closeout-incomplete", kind
        # the human finishes manually, then types 'done':
        idx.write_text("\n".join(ln for ln in idx.read_text().splitlines()
                                 if tid not in ln) + "\n")
        leftover.unlink()
        return "done"

    FakeAgent.script = [gate_passes_sloppy_closeout]
    orch = o.Orchestrator(tid, "mock-dev-model", "mock-review-model",
                          api_key=None, once=False, max_sessions=10)
    orch.log_file = Path(tempfile.mkstemp(suffix=".log")[1])
    orch.ask_human = fake_ask
    orch.loop()
    assert len(asked) == 1, asked
    assert "Close-out (performed in-session by the native hook chain) " \
           "is incomplete" in asked[0], asked[0]
    assert "task row still present" in asked[0], asked[0]
    assert "working tree not clean" in asked[0], asked[0]
    log = orch.log_file.read_text()
    assert "archived mid-session" in log
    assert "close-out done (performed in-session by the native hook" in log
    assert not FakeAgent.script
    print("scenario 18 (native close-out incomplete → listed problems → "
          "manual finish): PASS")


def scenario_19_blocked_foreign_sid_exit(repo: Path) -> None:
    """§5.4 caveat: a task left blocked by a MANUAL session (claimed-by
    holds a sid the backend cannot resume) must exit with guidance — after
    collecting the human's answer — instead of crashing uncaught or
    resuming the wrong conversation."""
    tid = "2026-01-08-blocked-foreign"
    p = repo / ".ai-tasks" / f"{tid}.md"
    p.write_text(f"""---
id: {tid}
status: blocked
session-est: 1/2
blockers: [external:keep the legacy shim or drop it?]
claimed-by: manual-cc-abc123@2026-01-16T00:00:00Z
---

# Blocked-by-manual-session mock

## Session log

### 2026-01-16 / manual-cc-abc123 / (in_progress → blocked)
- Done: shim isolated behind an interface
- Next: resume after the ruling
- Open: keep the legacy shim or drop it? (manual interactive session)
""")

    asked: list[str] = []

    def fake_ask(banner: str, kind: str = "") -> str:
        asked.append(banner)
        assert kind == "blocked", kind
        return "drop the shim"

    def raiser(sid: str, role: str):
        raise RuntimeError(f"conversation not found: {sid}")

    orch = o.Orchestrator(tid, "mock-dev-model", "mock-review-model",
                          api_key=None, once=True, max_sessions=10)
    orch.log_file = Path(tempfile.mkstemp(suffix=".log")[1])
    orch.ask_human = fake_ask
    orch.backend.resume_session = raiser
    try:
        orch.loop()
        raise AssertionError("loop must sys.exit on a foreign-sid resume "
                             "failure")
    except SystemExit as e:
        msg = str(e.code)
    assert asked and "BLOCKED by dev session manual-cc-abc123" in asked[0], \
        asked
    assert "cannot resume blocked session manual-cc-abc123" in msg, msg
    assert "conversation not found" in msg, msg
    assert "answer the blocker there (or edit the task file)" in msg, \
        f"exit message must carry the manual-unblock guidance: {msg}"
    print("scenario 19 (blocked by foreign sid → guidance sys.exit): PASS")


def scenario_20_cli_argv_and_resume_routing(repo: Path) -> None:
    """cc-codex argv shapes (schema-checked here, live-fired separately) and
    CliBackend resume routing through logs/sessions.json: claude first turn
    uses --session-id, followups/blocked-resume use --resume; codex resume
    uses the `codex exec resume <sid> <prompt>` subcommand; sid→tool mapping
    wins over role guessing, missing sids warn. Both roles select an agent;
    a resumed session takes its model/effort from the ROLE while the role's
    agent agrees with the record, and from the record's own launch pair once
    the role selects the other agent (whose model/effort the recorded CLI
    would reject)."""
    orch = new_orch()

    # -- claude argv: first turn names the orchestrator-chosen sid
    cs = o.ClaudeSession(orch, "claude-opus-5", "max", sid="cc-sid-1")
    argv = cs._argv("DO THE TASK")
    assert argv[:2] == ["claude", "-p"], argv
    assert "--session-id" in argv and "cc-sid-1" in argv, argv
    assert "--resume" not in argv, argv
    assert argv[argv.index("--model") + 1] == "claude-opus-5", argv
    assert argv[argv.index("--effort") + 1] == "max", argv
    assert "--dangerously-skip-permissions" in argv, argv
    assert argv[argv.index("--disallowedTools") + 1] == "ScheduleWakeup", argv
    assert argv[-1] == "DO THE TASK", "prompt must be the last claude arg"
    # followup turns inside the same session switch to --resume
    cs.first_turn = False
    argv = cs._argv("FIX THE TREE")
    assert "--resume" in argv and "--session-id" not in argv, argv
    assert argv[argv.index("--resume") + 1] == "cc-sid-1", argv
    # blocked-resume constructs with resume=True from the first turn
    cs2 = o.ClaudeSession(orch, "claude-opus-5", "max", sid="cc-sid-1",
                          resume=True)
    argv = cs2._argv("HUMAN ANSWERED: use UTC")
    assert argv[argv.index("--disallowedTools") + 1] == "ScheduleWakeup", argv
    assert "--resume" in argv and "--session-id" not in argv, argv
    record = o._session_map_load().get("cc-sid-1", {})
    assert (record.get("tool"), record.get("model"), record.get("effort")) \
        == ("claude", "claude-opus-5", "max"), \
        "the record must carry the launch pair a later cross-agent resume " \
        f"has to reuse: {record}"

    # -- codex argv: fresh exec vs `exec resume <sid> <prompt>`
    xs = o.CodexSession(orch, "gpt-6.2-sol", "max")
    argv = xs._argv("REVIEW THE DIFF")
    assert argv[:3] == ["codex", "exec", "--json"], argv
    assert argv[argv.index("-m") + 1] == "gpt-6.2-sol", argv
    assert "model_reasoning_effort=max" in argv, argv
    assert argv[argv.index("-s") + 1] == o.CODEX_SANDBOX, argv
    assert "--skip-git-repo-check" in argv, argv
    assert argv[-1] == "REVIEW THE DIFF", argv
    xs.sid = "codex-777"
    xs.first_turn = False
    argv = xs._argv("CONTINUE THE REVIEW")
    assert argv[:5] == ["codex", "exec", "resume", "codex-777",
                        "CONTINUE THE REVIEW"], argv
    assert "--json" in argv and "--skip-git-repo-check" in argv, argv
    assert "model_reasoning_effort=max" in argv, argv
    assert "-s" not in argv, \
        "codex 0.142.5 REJECTS -s on `exec resume` (unexpected argument, " \
        "probed live 2026-07-04) — sandbox must ride the -c override"
    assert f"sandbox_mode={o.CODEX_SANDBOX}" in argv, \
        "resume must carry the sandbox as a -c config override"
    assert argv.count("-m") == 1 and argv[argv.index("-m") + 1] == xs.model, argv
    xs.model = "fixture-other-model"
    argv = xs._argv("CLOSE OUT")
    assert argv[argv.index("-m") + 1] == "fixture-other-model", argv

    # -- CliBackend session routing (sessions.json is the truth for resume)
    b = o.CliBackend(orch, "claude", "claude-opus-5", "max", "codex",
                     "gpt-5.5", "xhigh")
    assert b.describe("dev") == "claude:claude-opus-5@max"
    assert b.describe("review") == "codex:gpt-5.5@xhigh"
    fresh = b.new_session("dev")
    assert isinstance(fresh, o.ClaudeSession), \
        "cc-codex default dev agent stays Claude Code"
    fresh = b.new_session("review")
    assert isinstance(fresh, o.CodexSession) \
        and (fresh.model, fresh.effort) == ("gpt-5.5", "xhigh"), \
        "cc-codex default review agent stays Codex CLI"
    # `max` is claude-only and `minimal` codex-only: a pair that leaks across
    # agents on resume cannot survive these assertions silently.
    o._session_map_register("known-cc", "claude", "known-cc",
                            "claude-opus-5", "max")
    o._session_map_register("known-cx", "codex", "known-cx",
                            "gpt-5.5", "minimal")
    s = b.resume_session("known-cc", "dev")
    assert isinstance(s, o.ClaudeSession) and s.resume \
        and s.sid == "known-cc"
    s = b.resume_session("known-cx", "review")
    assert isinstance(s, o.CodexSession) and not s.first_turn \
        and s.sid == "known-cx", "resume argv shape needs first_turn=False"
    assert (s.model, s.effort) == ("gpt-5.5", "xhigh"), \
        "the role's own agent still supplies the pair when it agrees with " \
        "the record — an operator may raise the effort between runs"
    # recorded codex + selected claude: the codex CLI reopens the thread, so
    # the claude pair (claude-opus-5@max) must not reach its argv
    s = b.resume_session("known-cx", "dev")
    assert isinstance(s, o.CodexSession), \
        "sessions.json mapping must win over the role guess"
    assert (s.model, s.effort) == ("gpt-5.5", "minimal"), \
        f"a codex thread must resume on its own codex pair, not the dev " \
        f"agent's claude pair: {(s.model, s.effort)}"
    argv = s._argv("CONTINUE")
    assert "model_reasoning_effort=minimal" in argv \
        and "max" not in argv and "claude-opus-5" not in argv, \
        f"codex resume argv must carry no claude-axis value: {argv}"
    s = b.resume_session("mystery-sid", "review")
    assert isinstance(s, o.CodexSession), "unknown sid falls back by role"

    b2 = o.CliBackend(orch, "codex", "gpt-5.5", "xhigh", "codex", "gpt-5.5",
                      "xhigh")
    fresh = b2.new_session("dev")
    assert isinstance(fresh, o.CodexSession) \
        and fresh.model == "gpt-5.5" and fresh.effort == "xhigh", \
        "--dev-agent codex must dispatch dev through CodexSession"
    s = b2.resume_session("mystery-dev-sid", "dev")
    assert isinstance(s, o.CodexSession), \
        "unknown dev sid must fall back to the configured dev agent"

    # -- a Claude review agent: fresh start, resume, and the close-out
    #    resume all carry the REVIEW model/effort, never the dev pair
    b3 = o.CliBackend(orch, "codex", "gpt-5.5", "xhigh", "claude",
                      "claude-opus-4-8", "max")
    assert b3.describe("review") == "claude:claude-opus-4-8@max"
    fresh = b3.new_session("review")
    assert isinstance(fresh, o.ClaudeSession) \
        and (fresh.model, fresh.effort) == ("claude-opus-4-8", "max"), \
        "--review-agent claude must dispatch review through ClaudeSession " \
        "with the review model/effort"
    o._session_map_register("review-cc", "claude", "review-cc",
                            "claude-opus-4-8", "max")
    s = b3.resume_session("review-cc", "review")
    assert isinstance(s, o.ClaudeSession) and s.resume \
        and (s.model, s.effort) == ("claude-opus-4-8", "max"), \
        "close-out/blocked resume of a claude review session must reuse " \
        "the review model/effort"
    s = b3.resume_session("mystery-review-sid", "review")
    assert isinstance(s, o.ClaudeSession) and s.resume, \
        "unknown review sid falls back to the configured review agent"
    s = b3.resume_session("known-cx", "review")
    assert isinstance(s, o.CodexSession) \
        and (s.model, s.effort) == ("gpt-5.5", "minimal"), \
        "the recorded tool wins over the role fallback, and brings its own " \
        f"codex pair with it: {(s.model, s.effort)}"
    # recorded claude + selected codex (b's review agent): the reverse
    # direction must not hand `gpt-5.5`/`xhigh` to `claude --model/--effort`
    s = b.resume_session("review-cc", "review")
    assert isinstance(s, o.ClaudeSession) and s.resume \
        and (s.model, s.effort) == ("claude-opus-4-8", "max"), \
        f"a claude thread must resume on its own claude pair: " \
        f"{(s.model, s.effort)}"
    argv = s._argv("ANSWERED")
    assert argv[argv.index("--model") + 1] == "claude-opus-4-8" \
        and argv[argv.index("--effort") + 1] == "max" \
        and "gpt-5.5" not in argv and "xhigh" not in argv, \
        f"claude resume argv must carry no codex-axis value: {argv}"
    # a record written before launch pairs were kept has no compatible pair
    # for the other agent — refuse with the two ways out rather than guess
    legacy = json.loads(o.SESSION_MAP.read_text())
    legacy["legacy-cc"] = {"tool": "claude", "native_id": "legacy-cc"}
    o.SESSION_MAP.write_text(json.dumps(legacy))
    try:
        b.resume_session("legacy-cc", "review")
        raise AssertionError("a cross-agent resume with no recorded pair "
                             "must refuse, not launch the other namespace")
    except o.SessionStartError as err:
        assert "--review-agent claude" in str(err) \
            and "manually in claude" in str(err), err
    # an unparseable tool is still named before anything else is attempted
    legacy["broken-tool"] = {"tool": "cursor", "native_id": "broken-tool"}
    o.SESSION_MAP.write_text(json.dumps(legacy))
    try:
        b.resume_session("broken-tool", "review")
        raise AssertionError("an unknown recorded tool must refuse")
    except o.SessionStartError as err:
        assert "unknown CLI session tool 'cursor'" in str(err), err
    log = orch.log_file.read_text()
    assert "WARNING: sid mystery-sid not in" in log, \
        "role-guess fallback must be logged"
    assert "WARNING: sid mystery-dev-sid not in" in log, \
        "codex dev fallback must be logged"
    assert "NOTE: sid known-cx was created in codex" in log, \
        "a recorded tool other than the role agent must be logged"
    assert "launched with (gpt-5.5@minimal)" in log, \
        "the note must name the pair the resume actually uses"

    # -- the same-agent-and-model launch notice
    def notice(backend, dev, review):
        return o.same_model_notice({
            "backend": backend,
            "dev": {"agent": dev[0], "model": dev[1]},
            "review": {"agent": review[0], "model": review[1]}})

    assert notice("cc-codex", ("claude", "claude-opus-4-8"),
                  ("codex", "gpt-5.5")) is None
    assert notice("cc-codex", ("claude", "claude-opus-4-8"),
                  ("claude", "claude-opus-5")) is None, \
        "same agent, different model keeps cross-model independence"
    same = notice("cc-codex", ("claude", "claude-opus-4-8"),
                  ("claude", "claude-opus-4-8"))
    assert same and "claude:claude-opus-4-8" in same \
        and "independence" in same, same
    # cursor reports no dev agent: both roles are the one SDK
    assert notice("cursor", (None, "gpt-5.5"), ("cursor", "gpt-5.6-sol")) \
        is None
    same = notice("cursor", (None, "gpt-5.5"), ("cursor", "gpt-5.5"))
    assert same and "cursor:gpt-5.5" in same, same
    print("scenario 20 (CLI argv shapes + sessions.json resume routing): "
          "PASS")


def scenario_21_blocked_resume_native_closeout(repo: Path) -> None:
    """Crash path found by inspection 2026-07-04 (same class as the
    run_session seam): a blocked final-gate REVIEWER, resumed with the
    human's answer, concludes pass → completed — on cc-codex its native
    Stop hook then runs the close-out IN-SESSION and archives the task
    before handle_blocked's post-checks parse it. handle_blocked must
    recognize the archive instead of crashing on the vanished file, and
    the loop head must then verify the close-out and exit cleanly."""
    tid = "2026-01-09-blocked-native-close"
    p = repo / ".ai-tasks" / f"{tid}.md"
    p.write_text(f"""---
id: {tid}
status: blocked
session-est: 1/1
blockers: [external:does the deferred test item gate completion?]
claimed-by: rev-nc-0001@2026-01-17T00:00:00Z
---

# Blocked gate → native close-out on resume

## Session log

### 2026-01-17 / dev-llll-0001 / (in_progress → final_review)
- Done: whole scope implemented
- Next: final gate
- Open: none

### 2026-01-17 / rev-nc-0001 / review of dev-llll-0001 / (final_review → blocked)
- Findings: ledger clean except one deferred test item
- Open: does the deferred test item gate completion?
""")
    idx = repo / ".ai-tasks" / "index.md"
    idx.write_text(idx.read_text()
                   + f"| [{tid}]({tid}.md) | blocked | mock |\n")

    asked: list[str] = []

    def fake_ask(banner: str, kind: str = "") -> str:
        asked.append(banner)
        assert kind == "blocked", kind
        return "no — test item is carried by the spawned task; pass it"

    def resume_concludes_and_closes(agent: FakeAgent, prompt: str) -> None:
        assert agent.agent_id == "rev-nc-0001"
        t = p.read_text()
        t = o.re.sub(r"^status:.*$", "status: completed", t,
                     flags=o.re.MULTILINE)
        t = o.re.sub(r"^blockers:.*$", "blockers: []", t, flags=o.re.MULTILINE)
        t += "- Verdict: pass\n- Group: dev-llll-0001\n"
        p.write_text(t)
        # native Stop hook chain: in-session ai-sync close-out
        (repo / ".ai-tasks" / "archive").mkdir(exist_ok=True)
        p.rename(repo / ".ai-tasks" / "archive" / p.name)
        idx.write_text("\n".join(ln for ln in idx.read_text().splitlines()
                                 if tid not in ln) + "\n")
        report_remaining(repo)

    FakeAgent.script = [resume_concludes_and_closes]
    orch = o.Orchestrator(tid, "mock-dev-model", "mock-review-model",
                          api_key=None, once=False, max_sessions=10)
    orch.log_file = Path(tempfile.mkstemp(suffix=".log")[1])
    orch.ask_human = fake_ask
    orch.loop()
    assert asked and "BLOCKED by review session rev-nc-0001" in asked[0]
    log = orch.log_file.read_text()
    assert "the native hook chain ran the close-out inside the resumed " \
           "session" in log, "handle_blocked must recognize the archive"
    assert "close-out done (performed in-session by the native hook" in log
    assert (repo / ".ai-tasks" / "archive" / f"{tid}.md").exists()
    assert not FakeAgent.script
    print("scenario 21 (blocked resume → pass → native close-out "
          "recognized): PASS")


def scenario_22_closeout_reconciles_remaining_tasks(repo: Path) -> None:
    """Close-out must reconcile remaining active tasks, not only archive the
    completed task. A stale task-id blocker referencing the archived task is a
    close-out violation and is sent back to the close-out session to fix."""
    tid = "2026-01-10-closeout-reconcile"
    dep = "2026-01-10-dependent-task"
    p = repo / ".ai-tasks" / f"{tid}.md"
    dep_path = repo / ".ai-tasks" / f"{dep}.md"
    p.write_text(f"""---
id: {tid}
status: final_review
session-est: 1/1
blockers: []
claimed-by: dev-mmmm-0001@2026-01-18T00:00:00Z
---

# Close-out reconciliation mock

## Session log

### 2026-01-18 / dev-mmmm-0001 / (in_progress → final_review)
- Done: whole scope implemented
- Next: final gate
- Open: none
""")
    dep_path.write_text(f"""---
id: {dep}
status: blocked
session-est: 0/1
blockers: [{tid}]
claimed-by: dep-sid@2026-01-18T00:00:00Z
---

# Dependent task

## Session log

### 2026-01-18 / dep-sid / (pending → blocked)
- Done: blocked on {tid}
- Next: wait for dependency
- Open: dependency not complete
""")
    idx = repo / ".ai-tasks" / "index.md"
    idx.write_text(idx.read_text()
                   + f"| [{tid}]({tid}.md) | final_review | mock |\n"
                   + f"| [{dep}]({dep}.md) | blocked | mock |\n")

    def gate_passes(agent: FakeAgent, prompt: str) -> None:
        t = o.re.sub(r"^status:.*$", "status: completed", p.read_text(),
                     flags=o.re.MULTILINE)
        p.write_text(t + (
            f"\n### 2026-01-18 / {agent.agent_id} / review of "
            "dev-mmmm-0001 / (final_review → completed)\n"
            "- Verdict: pass\n- Group: dev-mmmm-0001\n- Findings: none\n"))
        claim(p, agent)

    def sloppy_closeout(agent: FakeAgent, prompt: str) -> None:
        assert "Remaining-task audit:" in prompt, \
            "close-out prompt must demand the remaining-task audit"
        (repo / ".ai-tasks" / "archive").mkdir(exist_ok=True)
        p.rename(repo / ".ai-tasks" / "archive" / p.name)
        idx.write_text("\n".join(
            ln for ln in idx.read_text().splitlines() if tid not in ln) + "\n")
        report_remaining(repo)

    def fix_dependent(agent: FakeAgent, prompt: str) -> None:
        assert "stale blocker" in prompt and dep_path.name in prompt
        t = dep_path.read_text()
        t = o.re.sub(r"^status:.*$", "status: pending", t,
                     flags=o.re.MULTILINE)
        t = o.re.sub(r"^blockers:.*$", "blockers: []", t,
                     flags=o.re.MULTILINE)
        dep_path.write_text(t)
        idx.write_text(o.re.sub(
            rf"\| \[{dep}\]\({dep}\.md\) \| blocked \|",
            f"| [{dep}]({dep}.md) | pending |",
            idx.read_text()))
        report_remaining(repo, dep)

    FakeAgent.script = [gate_passes, sloppy_closeout, fix_dependent]
    orch = o.Orchestrator(tid, "mock-dev-model", "mock-review-model",
                          api_key=None, once=False, max_sessions=10)
    orch.log_file = Path(tempfile.mkstemp(suffix=".log")[1])
    orch.ask_human = lambda banner: (_ for _ in ()).throw(
        AssertionError("no escalation expected: " + banner[:200]))
    orch.loop()
    log = orch.log_file.read_text()
    assert "close-out violations: stale blocker" in log
    dep_task = o.parse_task(dep_path)
    assert dep_task.status == "pending"
    assert dep_task.blockers == "[]"
    assert not FakeAgent.script
    print("scenario 22 (close-out reconciles remaining active tasks): PASS")


# -- --control-dir file channel (scenarios 23-27) ----------------------------

def control_answer(ctl: Path, seq: int, payload: dict) -> threading.Thread:
    """Background hub stand-in: wait for NNN-question.json to appear, then
    atomically drop NNN-answer.json."""
    def run() -> None:
        q = ctl / f"{seq:03d}-question.json"
        for _ in range(2000):
            if q.exists():
                break
            time.sleep(0.005)
        else:
            raise AssertionError(f"question {seq:03d} never appeared")
        tmp = ctl / f"{seq:03d}-answer.json.tmp"
        tmp.write_text(json.dumps(payload))
        o.os.replace(tmp, ctl / f"{seq:03d}-answer.json")

    t = threading.Thread(target=run, daemon=True)
    t.start()
    return t


def scenario_23_control_dir_channel(repo: Path) -> None:
    """--control-dir: the REAL ask_human writes NNN-question.json and
    returns the NNN-answer.json payload instead of touching stdin; the dir
    is created on construction and seq numbering continues across asks."""
    o.CONTROL_POLL_SECONDS = 0.01
    base = Path(tempfile.mkdtemp(prefix="orch-ctl-"))
    ctl = base / "nested" / "run"  # does not exist yet → __init__ must mkdir
    orch = new_orch(control_dir=ctl)
    assert ctl.is_dir(), "control dir must be created at construction"
    assert orch._control_seq == 1

    t = control_answer(ctl, 1, {"seq": 1, "ts": "2026-07-06T00:00:00Z",
                                "responder": "mock-hub",
                                "answer": "  proceed  "})
    got = orch.ask_human("Need a ruling on X", kind="blocked")
    t.join(timeout=10)
    assert not t.is_alive(), "answerer thread must have finished"
    assert got == "proceed", got  # answer is stripped like the stdin path
    q = json.loads((ctl / "001-question.json").read_text())
    assert q["seq"] == 1 and q["kind"] == "blocked", q
    assert q["banner"] == "Need a ruling on X"
    assert q["message"] == q["banner"], "message aliases banner in v1"
    o.dt.datetime.fromisoformat(q["ts"])  # ts must be ISO-8601

    # minimal answer shape ({"answer": ...} only) + seq continuation
    t = control_answer(ctl, 2, {"answer": "second"})
    assert orch.ask_human("Another?", kind="request") == "second"
    t.join(timeout=10)
    q2 = json.loads((ctl / "002-question.json").read_text())
    assert q2["seq"] == 2 and q2["kind"] == "request", q2

    log = orch.log_file.read_text()
    assert "--- HUMAN INPUT NEEDED ---" in log, "banner must stay audited"
    assert "control-dir question 001 written (kind=blocked)" in log
    assert "human answered: 'proceed'" in log
    shutil.rmtree(base)
    print("scenario 23 (control-dir question/answer channel): PASS")


def scenario_24_control_dir_malformed_answers(repo: Path) -> None:
    """Malformed answers are logged (once per distinct error, never
    silently swallowed) and re-read each tick until a valid answer
    appears; extras (seq mismatch, responder) are logged file-only."""
    o.CONTROL_POLL_SECONDS = 0.01
    ctl = Path(tempfile.mkdtemp(prefix="orch-ctl-"))
    orch = new_orch(control_dir=ctl)
    a_tmp, a = ctl / "001-answer.json.tmp", ctl / "001-answer.json"

    def drop(content: str) -> None:  # atomic, like a well-behaved hub
        a_tmp.write_text(content)
        o.os.replace(a_tmp, a)

    def wait_for_log(needle: str) -> None:
        for _ in range(2000):
            if needle in orch.log_file.read_text():
                return
            time.sleep(0.005)
        raise AssertionError(f"log line never appeared: {needle!r}")

    def stage() -> None:
        q = ctl / "001-question.json"
        for _ in range(2000):
            if q.exists():
                break
            time.sleep(0.005)
        else:
            raise AssertionError("question 001 never appeared")
        drop("{ not json")
        wait_for_log("malformed: unreadable JSON")
        drop(json.dumps({"answer": "   "}))
        wait_for_log("missing/empty `answer` string")
        drop(json.dumps({"seq": 7, "answer": "fixed", "responder": "hub"}))

    t = threading.Thread(target=stage, daemon=True)
    t.start()
    got = orch.ask_human("ruling?", kind="dispute-unresolved")
    t.join(timeout=10)
    assert not t.is_alive(), "stage thread must have finished"
    assert got == "fixed", got
    log = orch.log_file.read_text()
    assert log.count("malformed: unreadable JSON") == 1, \
        "same malformed content must be logged once, not every tick"
    assert log.count("missing/empty `answer` string") == 1
    assert "seq field 7 != 1 (filename wins)" in log
    assert "responder: hub" in log
    shutil.rmtree(ctl)
    print("scenario 24 (control-dir malformed answers logged, then healed): "
          "PASS")


def scenario_25_control_dir_stale_files(repo: Path) -> None:
    """A reused control dir: numbering continues after existing files;
    stale question/answer files are neither overwritten nor consumed."""
    o.CONTROL_POLL_SECONDS = 0.01
    ctl = Path(tempfile.mkdtemp(prefix="orch-ctl-"))
    (ctl / "001-question.json").write_text('{"seq": 1}')
    (ctl / "001-answer.json").write_text('{"answer": "stale"}')
    (ctl / "002-question.json").write_text('{"seq": 2}')
    before = {p.name: p.read_text() for p in ctl.iterdir()}

    orch = new_orch(control_dir=ctl)
    assert orch._control_seq == 3, orch._control_seq
    t = control_answer(ctl, 3, {"answer": "fresh"})
    assert orch.ask_human("new run, new question", kind="request") == "fresh"
    t.join(timeout=10)
    for name, text in before.items():
        assert (ctl / name).read_text() == text, f"{name} was modified"
    assert (ctl / "003-question.json").exists()
    shutil.rmtree(ctl)
    print("scenario 25 (control-dir stale files skipped, never touched): "
          "PASS")


def scenario_26_control_dir_stop_answer_and_flag(repo: Path) -> None:
    """'stop' through the file channel exits exactly like stdin 'stop';
    a stop.flag dropped while a question is pending aborts the wait."""
    o.CONTROL_POLL_SECONDS = 0.01
    ctl = Path(tempfile.mkdtemp(prefix="orch-ctl-"))
    orch = new_orch(control_dir=ctl)
    t = control_answer(ctl, 1, {"answer": "stop", "responder": "mock-hub"})
    try:
        orch.ask_human("continue?", kind="run-error")
        raise AssertionError("'stop' answer must sys.exit")
    except SystemExit as e:
        assert str(e.code) == "stopped by human", e.code
    t.join(timeout=10)
    assert "human answered: 'stop'" in orch.log_file.read_text()

    # fresh orchestrator, same dir (001 files present → next seq is 2)
    orch2 = new_orch(control_dir=ctl)

    def drop_flag() -> None:
        q = ctl / "002-question.json"
        for _ in range(2000):
            if q.exists():
                break
            time.sleep(0.005)
        else:
            raise AssertionError("question 002 never appeared")
        (ctl / "stop.flag").write_text("")

    t2 = threading.Thread(target=drop_flag, daemon=True)
    t2.start()
    try:
        orch2.ask_human("second?", kind="blocked")
        raise AssertionError("stop.flag while awaiting an answer must exit")
    except SystemExit as e:
        assert "stopped by control-dir stop.flag while awaiting answer " \
               "002" in str(e.code), e.code
    t2.join(timeout=10)
    assert not t2.is_alive()
    assert ("stop request (stop.flag) while awaiting answer 002"
            in orch2.log_file.read_text())
    shutil.rmtree(ctl)
    print("scenario 26 (control-dir stop: answer 'stop' + stop.flag while "
          "waiting): PASS")


def scenario_27_control_dir_graceful_loop_stop(repo: Path) -> None:
    """stop.flag at the loop top: a pre-existing flag stops before any
    session is dispatched; a flag dropped during session 1 stops at the
    next session boundary (once=False) instead of dispatching session 2."""
    tid = "2026-01-20-ctl-stop"
    p = repo / ".ai-tasks" / f"{tid}.md"
    p.write_text(f"""---
id: {tid}
status: in_progress
session-est: 1/2
blockers: []
claimed-by: dev-ctl-0001@2026-01-20T00:00:00Z
---

# Control-dir stop mock

## Session log

### 2026-01-20 / dev-ctl-0001 / (pending → in_progress)
- Done: initial work
- Next: review
- Open: none
""")

    # part 1: flag already present → not even one session
    ctl1 = Path(tempfile.mkdtemp(prefix="orch-ctl-"))
    (ctl1 / "stop.flag").write_text("")
    FakeAgent.script = []
    orch = o.Orchestrator(tid, "mock-dev-model", "mock-review-model",
                          api_key=None, once=True, max_sessions=10,
                          control_dir=ctl1)
    orch.log_file = Path(tempfile.mkstemp(suffix=".log")[1])
    orch.ask_human = lambda banner, kind="": (_ for _ in ()).throw(
        AssertionError("unexpected escalation: " + banner[:200]))
    orch.loop()
    log = orch.log_file.read_text()
    assert "control-dir enabled:" in log
    assert ("control-dir stop request (stop.flag) — stopping at session "
            "boundary") in log
    assert "session start" not in log, "no session may be dispatched"

    # part 2: flag dropped DURING session 1 → stop before session 2
    ctl2 = Path(tempfile.mkdtemp(prefix="orch-ctl-"))

    def review_and_drop_flag(agent: FakeAgent, prompt: str) -> None:
        t = p.read_text()
        t += (f"\n### 2026-01-20 / {agent.agent_id} / review of "
              "dev-ctl-0001 / (in_progress → in_progress)\n"
              "- Verdict: changes-requested\n- Group: dev-ctl-0001\n"
              "- Findings: correctness: mock finding\n")
        p.write_text(t)
        claim(p, agent)
        (ctl2 / "stop.flag").write_text("")

    FakeAgent.script = [review_and_drop_flag]
    orch2 = o.Orchestrator(tid, "mock-dev-model", "mock-review-model",
                           api_key=None, once=False, max_sessions=10,
                           control_dir=ctl2)
    orch2.log_file = Path(tempfile.mkstemp(suffix=".log")[1])
    orch2.ask_human = lambda banner, kind="": (_ for _ in ()).throw(
        AssertionError("unexpected escalation: " + banner[:200]))
    orch2.loop()
    assert not FakeAgent.script, "session 1 must have run"
    log2 = orch2.log_file.read_text()
    assert "review session end" in log2
    assert ("control-dir stop request (stop.flag) — stopping at session "
            "boundary") in log2
    assert o.parse_task(p).status == "in_progress", \
        "no second session may have advanced the task"
    shutil.rmtree(ctl1)
    shutil.rmtree(ctl2)
    print("scenario 27 (control-dir stop.flag → graceful stop at session "
          "boundary): PASS")


def scenario_28_session_start_error_logged(repo: Path) -> None:
    """A CLI/tool startup failure after the orchestrator log exists must be
    visible in that log, not only in the outer run manager's spawn.out."""
    tid = "2026-01-28-session-start-error"
    p = repo / ".ai-tasks" / f"{tid}.md"
    p.write_text(f"""---
id: {tid}
status: pending
session-est: 0/1
blockers: []
claimed-by:
---

# Session start error mock

## Session log
""")

    class FailingSession(o.BackendSession):
        sid = "fake-missing-cli"

        def turn(self, prompt: str) -> o.TurnResult:
            assert "task " + tid in prompt
            raise o.SessionStartError(
                "claude spawn failed: [Errno 2] No such file or directory: "
                "'claude'")

    class FailingBackend:
        injects_protocol = True

        def describe(self, role: str) -> str:
            return "claude:missing@max" if role == "dev" else "codex:mock@max"

        def new_session(self, role: str) -> o.BackendSession:
            assert role == "dev"
            return FailingSession()

        def resume_session(self, sid: str, role: str) -> o.BackendSession:
            raise AssertionError("unexpected resume")

    orch = o.Orchestrator(tid, "mock-dev-model", "mock-review-model",
                          api_key=None, once=True, max_sessions=10,
                          backend=FailingBackend())
    orch.log_file = Path(tempfile.mkstemp(suffix=".log")[1])
    try:
        orch.loop()
        raise AssertionError("startup failure must exit")
    except SystemExit as e:
        assert e.code == 1, e.code
    log = orch.log_file.read_text()
    assert "--- dev session start:" in log
    assert "ERROR: claude spawn failed:" in log
    assert "No such file or directory: 'claude'" in log
    print("scenario 28 (session startup error is written to run log): PASS")


def scenario_29_escalation_discussion(repo: Path) -> None:
    """Marked answers iterate through the escalation's own session using
    ordinary same-kind control-dir pairs. A blocked discussion is read-only;
    the later plain answer follows the existing unblock prompt. No-session
    markers are rejected, while plan-gate keeps its own feedback semantics."""
    tid = "2026-01-29-escalation-discussion"
    p = repo / ".ai-tasks" / f"{tid}.md"
    p.write_text(f"""---
id: {tid}
status: blocked
session-est: 1/1
blockers: [external:UTC day or rolling 24h?]
claimed-by: dev-discuss-0001@2026-01-29T00:00:00Z
---

# Discussion-capable blocked escalation

## Session log

### 2026-01-29 / dev-discuss-0001 / (in_progress → blocked)
- Done: boundary logic prepared
- Next: apply the binding reset ruling
- Open: UTC day or rolling 24h?
""")
    before = p.read_text()
    tree_before = subprocess.run(
        ["git", "status", "--porcelain"], cwd=repo, text=True,
        capture_output=True, check=True).stdout
    ctl = Path(tempfile.mkdtemp(prefix="orch-discuss-"))
    o.CONTROL_POLL_SECONDS = 0.01

    def wait_question(seq: int) -> dict:
        q = ctl / f"{seq:03d}-question.json"
        for _ in range(2000):
            if q.exists():
                return json.loads(q.read_text())
            time.sleep(0.005)
        raise AssertionError(f"question {seq:03d} never appeared")

    def answer(seq: int, value: str) -> None:
        tmp = ctl / f"{seq:03d}-answer.json.tmp"
        tmp.write_text(json.dumps({"answer": value}))
        o.os.replace(tmp, ctl / f"{seq:03d}-answer.json")

    def blocked_answers() -> None:
        q1 = wait_question(1)
        assert q1["kind"] == "blocked"
        assert o.DISCUSSION_HINT in q1["banner"]
        answer(1, "？ Does UTC day include leap seconds?")
        q2 = wait_question(2)
        assert q2["kind"] == "blocked", "discussion reuses the same kind"
        assert "The agent replied:" in q2["banner"]
        assert "civil UTC calendar boundary" in q2["banner"]
        assert o.DISCUSSION_HINT in q2["banner"]
        assert p.read_text() == before, \
            "discussion must not modify task/status/session log"
        assert subprocess.run(
            ["git", "status", "--porcelain"], cwd=repo, text=True,
            capture_output=True, check=True).stdout == tree_before, \
            "discussion must not modify the working tree"
        answer(2, "UTC day")

    def clarify(agent: FakeAgent, prompt: str) -> None:
        assert agent.agent_id == "dev-discuss-0001"
        assert "DISCUSSION TURN ONLY" in prompt
        assert "Human question:\nDoes UTC day include leap seconds?" in prompt
        assert "？" not in prompt, "discussion marker must be stripped"
        assert p.read_text() == before
        assistant_text("Use the civil UTC calendar boundary; leap seconds "
                       "do not create a separate reset rule.")

    def bind(agent: FakeAgent, prompt: str) -> None:
        assert agent.agent_id == "dev-discuss-0001"
        assert "The human answered your blocker: UTC day" in prompt
        assert "DISCUSSION TURN ONLY" not in prompt
        t = o.re.sub(r"^status:.*$", "status: in_progress", p.read_text(),
                     flags=o.re.MULTILINE)
        t = o.re.sub(r"^blockers:.*$", "blockers: []", t,
                     flags=o.re.MULTILINE)
        p.write_text(t)
        assistant_text("Binding ruling applied.")

    FakeAgent.script = [clarify, bind]
    orch = o.Orchestrator(tid, "mock-dev-model", "mock-review-model",
                          api_key=None, once=True, max_sessions=10,
                          control_dir=ctl)
    orch.log_file = Path(tempfile.mkstemp(suffix=".log")[1])
    t = threading.Thread(target=blocked_answers, daemon=True)
    t.start()
    orch.handle_blocked()
    t.join(timeout=10)
    assert not t.is_alive()
    assert o.parse_task(p).status == "in_progress"
    assert not FakeAgent.script

    # The parser accepts all decided marker forms and strips only the marker.
    assert orch._discussion_text("? why") == "why"
    assert orch._discussion_text("？为什么") == "为什么"
    assert orch._discussion_text("DiScUsS: why") == "why"
    assert orch._discussion_text("plain") is None

    def no_session_answers() -> None:
        q3 = wait_question(3)
        assert q3["kind"] == "closeout-incomplete"
        assert o.DISCUSSION_HINT not in q3["banner"]
        answer(3, "discuss: can the agent explain?")
        q4 = wait_question(4)
        assert q4["kind"] == q3["kind"]
        assert "Discussion not available on this escalation" in q4["banner"]
        answer(4, "done")

    t2 = threading.Thread(target=no_session_answers, daemon=True)
    t2.start()
    assert orch.ask_human("Manual-only close-out",
                          kind="closeout-incomplete") == "done"
    t2.join(timeout=10)
    assert not t2.is_alive()

    # Plan-gate's existing rule remains: every non-confirm answer, including
    # marker-looking text, is returned as feedback to its planning loop.
    t3 = control_answer(ctl, 5, {"answer": "? revise the verification plan"})
    assert orch.ask_human("Plan report", kind="plan-gate") == \
        "? revise the verification plan"
    t3.join(timeout=10)
    assert not (ctl / "006-question.json").exists()
    shutil.rmtree(ctl)
    print("scenario 29 (marked escalation discussion + no-session rejection "
          "+ plan-gate unchanged): PASS")


def scenario_30_prompt_template_validation(repo: Path) -> None:
    """P2 startup gate: every prompt/banner text loads from a single-source
    template file (prompts/ + postcheck-contract.md). A missing template, an
    undeclared placeholder, an orphan template file, or a postcheck contract
    whose check-ids don't map 1:1 onto the code-side checks refuses startup
    (prompts_error, wired into main() like the effort allowlist) — never a
    silent fallback. Rendering is equally strict about placeholder values."""
    assert o.prompts_error() is None, "canonical prompts/ must validate"

    # strict render: a missing or extra placeholder value is a hard error
    try:
        o.render_prompt("entry/dev-invocation", task_id="t")
        raise AssertionError("missing placeholder value must raise")
    except RuntimeError as err:
        assert "sid_line" in str(err)
    try:
        o.render_prompt("midflight/clean-howto", bogus="x")
        raise AssertionError("undeclared placeholder value must raise")
    except RuntimeError as err:
        assert "bogus" in str(err)
    try:
        o.render_prompt("no/such-template")
        raise AssertionError("unknown template name must raise")
    except KeyError:
        pass

    # break a COPY of the canonical prompts dir and point the module at it
    broken = Path(tempfile.mkdtemp(prefix="orch-prompts-")) / "prompts"
    shutil.copytree(o.PROMPTS_DIR, broken)
    (broken / "midflight" / "wrapup.md").unlink()
    (broken / "entry" / "sid-line.md").write_text(
        "Your session id is {{sid}} ({{typo}}).\n")
    (broken / "entry" / "not-in-manifest.md").write_text("orphan\n")
    contract = broken / "postcheck-contract.md"
    contract.write_text(contract.read_text().replace(
        "## tree-clean", "## tree-cleen"))  # one unknown id + one missing id
    prev_dir, prev_contract = o.PROMPTS_DIR, o.POSTCHECK_CONTRACT
    o.PROMPTS_DIR = broken
    o.POSTCHECK_CONTRACT = broken / "postcheck-contract.md"
    try:
        err = o.prompts_error()
        assert err and "refusing to start" in err, err
        assert "missing template: midflight/wrapup" in err, err
        assert "entry/sid-line: unknown placeholder {{typo}}" in err, err
        assert ("template file not in the code manifest: "
                "entry/not-in-manifest") in err, err
        assert "id `tree-cleen` has no code-side check" in err, err
        assert ("no requirement line for code-side check `tree-clean`"
                in err), err
        try:
            o.contract_line("tree-clean")
            raise AssertionError("missing contract line must raise at use")
        except RuntimeError as err2:
            assert "tree-clean" in str(err2)
    finally:
        o.PROMPTS_DIR, o.POSTCHECK_CONTRACT = prev_dir, prev_contract
        shutil.rmtree(broken.parent)
    assert o.prompts_error() is None, "restored canonical dir must validate"
    print("scenario 30 (prompt templates: strict render + startup refusal "
          "on missing/mismatched templates): PASS")


def scenario_31_option_catalog(repo: Path) -> None:
    """Launch-option catalog: deployment-owned model ids (`[catalog]` in
    orchestrator.toml) joined with the code-owned effort axes and published
    as the values a caller may offer, keyed by backend/role/agent. The model
    list is advisory (an uncatalogued model still launches); a malformed
    catalog table refuses startup like every other config section."""
    published = o.build_option_catalog(o.ORCH_CONFIG)
    codex_review = published["agents"]["cc-codex"]["review"]["codex"]
    assert codex_review["effort_axis"] == "reasoning"
    assert codex_review["efforts"] == list(o.EFFORT_VALUES["reasoning"])
    assert [entry["id"] for entry in codex_review["models"]] == list(
        o.ORCH_CONFIG["catalog"]["cc-codex"]["codex"]["models"])

    source = o.CONFIG_FILE.read_text()
    tmp = Path(tempfile.mkdtemp(prefix="orch-config-"))
    path = tmp / "orchestrator.toml"

    def load(text: str) -> dict:
        path.write_text(text)
        return o.load_orchestrator_config(path)[0]

    def refuses(text: str, expected: str) -> None:
        try:
            load(text)
        except o.OrchestratorConfigError as err:
            assert expected in str(err), (expected, str(err))
        else:
            raise AssertionError(f"config must be refused: {expected}")

    claude_entry = ('[catalog."cc-codex".claude]\n'
                    'models = ["claude-opus-4-8", "claude-opus-5", '
                    '"claude-opus-5-5", "claude-fable-5-1"]')
    codex_entry = ('[catalog."cc-codex".codex]\n'
                   'models = ["gpt-5.5", "gpt-5.6-sol", "gpt-6.1-sol", '
                   '"gpt-6-astra", "gpt-6.2-sol"]')
    catalog_start = source.index("[catalog.")
    assert claude_entry in source and codex_entry in source
    try:
        # the published options are deployment data, not source literals
        extended = load(source.replace(
            claude_entry, claude_entry[:-1] + ', "some-new-model"]'))
        entries = o.build_option_catalog(extended)["agents"]["cc-codex"]
        for role in ("dev", "review"):
            assert [entry["id"] for entry in entries[role]["claude"]["models"]] \
                == ["claude-opus-4-8", "claude-opus-5", "claude-opus-5-5",
                    "claude-fable-5-1", "some-new-model"]
            # a new id inherits its agent's axis with no per-model statement
            assert entries[role]["claude"]["models"][-1]["efforts"] == list(
                o.EFFORT_VALUES["effort"])

        refuses(source[:catalog_start], "config.catalog must be a table")
        refuses(source.replace(codex_entry, ""),
                "catalog.cc-codex.codex must be a table")
        refuses(source.replace(codex_entry, codex_entry.replace(
            '["gpt-5.5", "gpt-5.6-sol", "gpt-6.1-sol", "gpt-6-astra", "gpt-6.2-sol"]', "[]")),
            "catalog.cc-codex.codex.models must be a non-empty array")
        refuses(source.replace(codex_entry, codex_entry.replace(
            '"gpt-5.6-sol"', '"gpt-5.5"')),
            "catalog.cc-codex.codex.models must not repeat a model id")
        refuses(source.replace("schema_version = 3", "schema_version = 2", 1),
                "schema_version must be 3")
    finally:
        shutil.rmtree(tmp)
    print("scenario 31 (option catalog: published per backend/role/agent, "
          "operator-extensible, malformed tables refused): PASS")


SPLIT_TARGET = "2026-01-10-mock-remainder"


def split_fixture(repo: Path, *, current: int = 5, total: int = 5,
                  limit: int | None = 5, status: str = "in_progress",
                  reviewed: bool = True, verdict: str = "pass") -> Path:
    """A fresh target at a review boundary, independent of scenarios 1–31."""
    p = repo / ".ai-tasks" / f"{TASK_ID}.md"
    text = TASK_BODY.replace("session-est: 1/2",
                             f"session-est: {current}/{total}")
    text = text.replace("session-limit: 100\n",
                        f"session-limit: {limit}\n" if limit else "")
    text = text.replace("status: in_progress", f"status: {status}", 1)
    p.write_text(text)
    if reviewed:
        append_review(repo, "review-before-split", DEV_SID, verdict,
                      DEV_SID, status)
    return p


def write_split_marker(path: Path, phase: str) -> None:
    text = path.read_text()
    marker = (f"## Split\n\n- Phase: {phase}\n- Target: {SPLIT_TARGET}\n"
              "- Retained: the implemented widget.\n"
              "- Transferred: the remaining widget acceptance checks.\n\n")
    if "## Split\n" in text:
        text = o.re.sub(r"## Split\n.*?(?=## Session log)", marker, text,
                        flags=o.re.DOTALL)
    else:
        text = text.replace("## Session log", marker + "## Session log", 1)
    path.write_text(text)


def write_split_successor(repo: Path) -> None:
    path = repo / ".ai-tasks" / f"{SPLIT_TARGET}.md"
    path.write_text(f"""---
id: {SPLIT_TARGET}
status: pending
session-est: 0/1
session-limit: 4
blockers: []
---

# Complete widget acceptance checks

## Goal

The widget needs its remaining acceptance checks.

## Scope

- Verify widget persistence across restart.

## Acceptance

- Restart preserves the last saved widget.

## Session log
""")
    index = repo / ".ai-tasks" / "index.md"
    rows = [line for line in index.read_text().splitlines()
            if SPLIT_TARGET not in line]
    rows.append(f"| [{SPLIT_TARGET}]({SPLIT_TARGET}.md) | pending | remainder |")
    index.write_text("\n".join(rows) + "\n")


def finish_split(repo: Path, agent: FakeAgent, *, successor: bool = True) -> None:
    path = repo / ".ai-tasks" / f"{TASK_ID}.md"
    write_split_marker(path, "ready")
    claim(path, agent)
    text = o.re.sub(r"^status:.*$", "status: completed", path.read_text(),
                    count=1, flags=o.re.MULTILINE)
    text += (f"\n### 2026-01-10 / {agent.agent_id} / "
             "(in_progress → completed)\n- Kind: split\n"
             "- Done: transferred the remaining acceptance checks.\n"
             "- Next: none\n- Open: none\n")
    path.write_text(text)
    if successor:
        write_split_successor(repo)
    archive = repo / ".ai-tasks" / "archive"
    archive.mkdir(exist_ok=True)
    path.rename(archive / path.name)
    index = repo / ".ai-tasks" / "index.md"
    index.write_text("\n".join(line for line in index.read_text().splitlines()
                               if TASK_ID not in line) + "\n")
    report_remaining(repo)


def scenario_32_split_limit_persists(repo: Path) -> None:
    path = split_fixture(repo, current=1, total=2, limit=None, reviewed=False)
    before = path.read_bytes()
    assert o.parse_task(path).session_limit is None
    assert path.read_bytes() == before, "parse_task must remain read-only"

    def review(agent: FakeAgent, prompt: str) -> None:
        assert o.parse_task(path).session_limit == 5
        append_review(repo, agent.agent_id, DEV_SID, "pass", DEV_SID,
                      "in_progress")

    FakeAgent.script = [review]
    new_orch().loop()
    path.write_text(path.read_text().replace("session-est: 1/2",
                                             "session-est: 1/20"))

    def dev(agent: FakeAgent, prompt: str) -> None:
        assert o.parse_task(path).session_limit == 5
        bump_est(path, agent)
        path.write_text(path.read_text() + (
            f"\n### 2026-01-10 / {agent.agent_id} / "
            "(in_progress → in_progress)\n- Done: another slice\n"
            "- Next: review\n- Open: none\n"))

    FakeAgent.script = [dev]
    new_orch().loop()
    task = o.parse_task(path)
    assert task.est_tuple == (2, 20)
    assert task.session_limit == 5, "restart/re-estimation must not reset budget"
    assert not FakeAgent.script
    print("scenario 32 (session limit: one-time initialization, read-only "
          "parse, stable across restart/re-estimation): PASS")


def scenario_33_split_review_boundary(repo: Path) -> None:
    path = split_fixture(repo, reviewed=False)

    def review(agent: FakeAgent, prompt: str) -> None:
        assert f"review {TASK_ID}" in prompt
        append_review(repo, agent.agent_id, DEV_SID, "pass",
                      DEV_SID, "in_progress")

    FakeAgent.script = [review]
    new_orch().loop()
    assert path.exists(), "--once must stop after the review, before splitting"
    assert o.parse_task(path).est_tuple == (5, 5)
    assert o.parse_task(path).unreviewed_dev_sids() == []

    def split(agent: FakeAgent, prompt: str) -> None:
        assert "split-task" in prompt
        finish_split(repo, agent)

    FakeAgent.script = [split]
    new_orch().loop()
    assert not path.exists(), "at the limit, restart must split before another dev"
    assert not FakeAgent.script
    print("scenario 33 (pending review first; exact limit triggers split "
          "on restart before further development): PASS")


def scenario_34_roleless_split(repo: Path) -> None:
    split_fixture(repo, current=5, total=20)
    orch = new_orch(plan_gate=True)
    orch.once = False
    roles: list[str] = []
    original = orch.backend.new_session

    def new_session(role: str):
        roles.append(role)
        return original(role)

    orch.backend.new_session = new_session

    def split(agent: FakeAgent, prompt: str) -> None:
        assert "split-task" in prompt
        assert str(o.SPLIT_SKILL) in prompt
        assert "===== BEGIN .ai-protocol/protocols/dev-advancement.md" not in prompt
        assert "===== BEGIN .ai-protocol/protocols/dev-remediation.md" not in prompt
        assert "session-est: 5/20 →" not in prompt
        assert "PLAN GATE" not in prompt
        finish_split(repo, agent)

    FakeAgent.script = [split]
    orch.loop()
    archived = o.parse_task(o.ARCHIVE_DIR / f"{TASK_ID}.md")
    successor = o.parse_task(o.TASKS_DIR / f"{SPLIT_TARGET}.md")
    assert roles == ["dev"], "split must use fresh dev configuration only"
    assert archived.est_tuple == (5, 20), "administrative split consumes no dev session"
    assert archived.unreviewed_dev_sids() == []
    assert successor.status == "pending" and successor.est_tuple == (0, 1)
    assert not successor.entries, "the successor must not auto-run"
    assert not FakeAgent.script
    print("scenario 34 (split: dev agent configuration, no role/plan gate/"
          "estimate increment; independent pending successor): PASS")


def scenario_35_split_open_remediation(repo: Path) -> None:
    path = split_fixture(repo, verdict="changes-requested")
    set_fix_set(path, "open")
    path.write_text(path.read_text() + (
        "\n### 2026-01-09 / partial-fix / (in_progress → in_progress)\n"
        "- Done: part of the fix\n- Next: finish fix set\n- Open: none\n"))

    def remediation(agent: FakeAgent, prompt: str) -> None:
        assert "REMEDIATION SESSION" in prompt
        bump_est(path, agent)
        path.write_text(path.read_text() + (
            f"\n### 2026-01-10 / {agent.agent_id} / "
            "(in_progress → in_progress)\n- Done: another fix slice\n"
            "- Next: finish fix set\n- Open: none\n"))

    FakeAgent.script = [remediation]
    new_orch(plan_gate=True).loop()
    task = o.parse_task(path)
    assert task.est_tuple == (6, 6) and task.session_limit == 5
    assert task.fix_set == "open"
    assert not (o.TASKS_DIR / f"{SPLIT_TARGET}.md").exists()
    assert not FakeAgent.script
    print("scenario 35 (open remediation may cross limit until reviewable): PASS")


def scenario_36_completed_before_split(repo: Path) -> None:
    split_fixture(repo, status="completed")
    orch = new_orch()
    actions: list[str] = []
    orch.close_out = lambda: actions.append("closeout")
    orch.run_split = lambda: actions.append("split")
    orch.loop()
    assert actions == ["closeout"]
    print("scenario 36 (ordinary completion wins over reached split limit): PASS")


def scenario_37_split_interruption_recovery(repo: Path) -> None:
    path = split_fixture(repo)

    def interrupted(agent: FakeAgent, prompt: str) -> None:
        write_split_marker(path, "preparing")
        write_split_successor(repo)
        raise RuntimeError("simulated interruption after successor intake")

    FakeAgent.script = [interrupted]
    try:
        new_orch().loop()
        raise AssertionError("interruption should escape the run")
    except RuntimeError as err:
        assert "simulated interruption" in str(err)
    successor = o.TASKS_DIR / f"{SPLIT_TARGET}.md"
    before = successor.read_bytes()
    assert o.parse_task(path).split_phase == "preparing"
    assert o.parse_task(path).split_target == SPLIT_TARGET

    def resumed(agent: FakeAgent, prompt: str) -> None:
        assert SPLIT_TARGET in prompt, "retry must carry the recorded target"
        assert successor.read_bytes() == before
        finish_split(repo, agent)

    FakeAgent.script = [resumed]
    new_orch().loop()
    assert [p.stem for p in o.TASKS_DIR.glob("*.md") if p.name != "index.md"] \
        == [SPLIT_TARGET], "retry must reuse the same successor"
    assert o.parse_task(o.ARCHIVE_DIR / path.name).est_tuple == (5, 5)
    assert not FakeAgent.script
    print("scenario 37 (interrupted split resumes with the same successor): PASS")


def scenario_38_split_missing_successor_followup(repo: Path) -> None:
    split_fixture(repo)
    split_sid: list[str] = []

    def incomplete(agent: FakeAgent, prompt: str) -> None:
        split_sid.append(agent.agent_id)
        finish_split(repo, agent, successor=False)

    def repair(agent: FakeAgent, prompt: str) -> None:
        assert agent.agent_id == split_sid[0], "repair belongs to the split session"
        assert SPLIT_TARGET in prompt
        write_split_successor(repo)
        report_remaining(repo, SPLIT_TARGET)

    FakeAgent.script = [incomplete, repair]
    orch = new_orch()
    orch.last_review_agent = "stale-reviewer"
    orch.loop()
    assert not FakeAgent.script, "an archive alone cannot satisfy split checks"
    assert o.parse_task(o.TASKS_DIR / f"{SPLIT_TARGET}.md").status == "pending"
    print("scenario 38 (archived split with missing successor must be repaired "
          "in split conversation): PASS")


def scenario_39_split_convergence_priority(repo: Path) -> None:
    path = split_fixture(repo, verdict="changes-requested")
    for index in range(o.GROUP_BUDGET + 1):
        append_review(repo, f"review-extra-{index}", DEV_SID,
                      "changes-requested", DEV_SID, "in_progress")
    orch = new_orch()
    questions: list[str] = []

    def ask(banner: str, kind: str = "") -> str:
        questions.append(kind)
        return "resolve the dispute before any split"

    orch.ask_human = ask
    orch.check_convergence()
    assert questions == ["convergence-budget"], "reached task limit cannot waive group budget"
    path.write_text(path.read_text() + "- Dispute-unresolved: behavior disputed\n")
    orch.check_convergence()
    assert questions == ["convergence-budget", "dispute-unresolved"], \
        "a real dispute still needs a ruling"
    print("scenario 39 (reached limit preserves group-budget and dispute escalation): PASS")


def scenario_40_split_entry_parsing(repo: Path) -> None:
    path = split_fixture(repo)
    write_split_marker(path, "preparing")
    path.write_text(path.read_text() + (
        "\n### 2026-01-10 / split-admin / (in_progress → in_progress)\n"
        "- Kind: split\n- Done: successor intake\n- Next: finish split\n"
        "- Open: none\n"
        "\n### 2026-01-10 / real-work / (in_progress → in_progress)\n"
        "- Done: mention `- Kind: split` in prose\n"
        "- Next: review\n- Open: none\n"))
    task = o.parse_task(path)
    assert task.entries[-2].is_split
    assert not task.entries[-1].is_split
    assert task.unreviewed_dev_sids() == ["real-work"]
    assert task.split_phase == "preparing" and task.split_target == SPLIT_TARGET
    print("scenario 40 (administrative split logs excluded; prose stays inert): PASS")


def scenario_41_split_invalid_baseline(repo: Path) -> None:
    path = split_fixture(repo, current=1, total=2, limit=None)
    valid = path.read_text()
    for value in ("broken", "1/0", "1/-2"):
        path.write_text(valid.replace("session-est: 1/2", f"session-est: {value}"))
        before = path.read_bytes()
        FakeAgent.script = []
        try:
            new_orch().loop()
            raise AssertionError(f"invalid estimate accepted: {value}")
        except SystemExit as err:
            assert "session-est" in str(err)
        assert path.read_bytes() == before, "invalid baseline must not be persisted"
    print("scenario 41 (invalid missing-limit baseline refuses before launch): PASS")


def scenario_42_split_legacy_reservation(repo: Path) -> None:
    path = split_fixture(repo, verdict="changes-requested")
    write_split_marker(path, "preparing")
    orch = new_orch()

    def split(agent: FakeAgent, prompt: str) -> None:
        task = o.parse_task(path)
        assert not orch.split_due(task), "legacy CR cannot initiate a new split"
        assert task.split_phase == "preparing" and task.split_target == SPLIT_TARGET
        assert "split-task" in prompt
        finish_split(repo, agent)

    FakeAgent.script = [split]
    orch.loop()
    assert not FakeAgent.script
    assert o.parse_task(o.ARCHIVE_DIR / path.name).split_target == SPLIT_TARGET
    print("scenario 42 (legacy CR split reservation resumes its existing transfer): PASS")


def scenario_43_split_completed_ready_recovery(repo: Path) -> None:
    path = split_fixture(repo, status="completed")
    write_split_marker(path, "ready")
    orch = new_orch()
    orch.close_out = lambda: (_ for _ in ()).throw(
        AssertionError("ordinary closeout must not bypass successor validation"))

    def repair(agent: FakeAgent, prompt: str) -> None:
        assert "split-task" in prompt
        assert path.exists()
        assert not (o.TASKS_DIR / f"{SPLIT_TARGET}.md").exists()
        finish_split(repo, agent)

    FakeAgent.script = [repair]
    orch.loop()
    assert not FakeAgent.script
    assert (o.ARCHIVE_DIR / path.name).is_file()
    assert o.parse_task(o.TASKS_DIR / f"{SPLIT_TARGET}.md").status == "pending"
    print("scenario 43 (completed ready split resumes transfer before ordinary "
          "closeout): PASS")


def scenario_44_split_archived_recovery(repo: Path) -> None:
    path = split_fixture(repo)
    finish_split(repo, FakeAgent("interrupted-split"), successor=False)
    FakeRun.events = []
    assert not path.exists()
    archived = o.ARCHIVE_DIR / path.name
    before = archived.read_bytes()

    def repair(agent: FakeAgent, prompt: str) -> None:
        assert "split-task" in prompt
        assert archived.read_bytes() == before
        write_split_successor(repo)
        report_remaining(repo, SPLIT_TARGET)

    FakeAgent.script = [repair]
    new_orch().loop()
    assert archived.read_bytes() == before, "recovery must not reset the source"
    assert not FakeAgent.script
    assert o.parse_task(o.TASKS_DIR / f"{SPLIT_TARGET}.md").est_tuple == (0, 1)
    print("scenario 44 (attach to archived split repairs missing successor "
          "without restarting development): PASS")


def scenario_45_split_archived_stop(repo: Path) -> None:
    path = split_fixture(repo)
    finish_split(repo, FakeAgent("interrupted-split"), successor=False)
    FakeRun.events = []
    before = (o.ARCHIVE_DIR / path.name).read_bytes()
    created = list(FakeAgent.created)
    FakeAgent.script = []
    with tempfile.TemporaryDirectory(prefix="orch-split-stop-") as control:
        control_dir = Path(control)
        (control_dir / "stop.flag").touch()
        new_orch(control_dir=control_dir).loop()
    assert FakeAgent.created == created, "stop must prevent archived recovery launch"
    assert (o.ARCHIVE_DIR / path.name).read_bytes() == before
    assert not (o.TASKS_DIR / f"{SPLIT_TARGET}.md").exists()
    print("scenario 45 (stop.flag prevents initial archived split recovery): PASS")


def scenario_46_split_successor_identity(repo: Path) -> None:
    split_fixture(repo)
    successor = o.TASKS_DIR / f"{SPLIT_TARGET}.md"
    split_sid: list[str] = []

    def wrong_id(agent: FakeAgent, prompt: str) -> None:
        split_sid.append(agent.agent_id)
        finish_split(repo, agent)
        successor.write_text(successor.read_text().replace(
            f"id: {SPLIT_TARGET}", "id: 2026-01-10-wrong-successor", 1))

    def repair(agent: FakeAgent, prompt: str) -> None:
        assert agent.agent_id == split_sid[0]
        assert "frontmatter id" in prompt
        successor.write_text(successor.read_text().replace(
            "id: 2026-01-10-wrong-successor", f"id: {SPLIT_TARGET}", 1))
        report_remaining(repo, SPLIT_TARGET)

    FakeAgent.script = [wrong_id, repair]
    new_orch().loop()
    assert not FakeAgent.script, "successor filename alone cannot prove its identity"
    assert o.parse_task(successor).task_id == SPLIT_TARGET
    print("scenario 46 (wrong successor id requires same-session correction): PASS")


def scenario_47_split_limit_immutable_postcheck(repo: Path) -> None:
    path = split_fixture(repo, current=1, total=2)
    dev_sid: list[str] = []

    def changes_limit(agent: FakeAgent, prompt: str) -> None:
        dev_sid.append(agent.agent_id)
        bump_est(path, agent)
        path.write_text(path.read_text().replace("session-limit: 5",
                                                "session-limit: 99") + (
            f"\n### 2026-01-10 / {agent.agent_id} / "
            "(in_progress → in_progress)\n- Done: another slice\n"
            "- Next: review\n- Open: none\n"))

    def restore_limit(agent: FakeAgent, prompt: str) -> None:
        assert agent.agent_id == dev_sid[0]
        assert "session-limit" in prompt and "restore 5" in prompt
        path.write_text(path.read_text().replace("session-limit: 99",
                                                "session-limit: 5"))

    FakeAgent.script = [changes_limit, restore_limit]
    new_orch().loop()
    assert not FakeAgent.script
    task = o.parse_task(path)
    assert task.session_limit == 5 and task.est_tuple == (2, 2)
    print("scenario 47 (ordinary dev cannot change frozen limit; corrective "
          "followup restores it): PASS")


def scenario_48_split_malformed_state(repo: Path) -> None:
    path = split_fixture(repo)
    write_split_marker(path, "preparing")
    valid = path.read_text()
    cases = (
        (valid.replace("## Session log", "## Split\n- Phase: ready\n\n## Session log"),
         "duplicate Split section"),
        (valid.replace(f"- Target: {SPLIT_TARGET}",
                       f"- Target: {SPLIT_TARGET}\n- Target: 2026-01-10-other"),
         "duplicate Split Target"),
        (valid.replace("- Phase: preparing", "- Phase: preparing\n- Phase: ready"),
         "duplicate Split Phase"),
        (valid.replace("- Phase: preparing", "- Phase: finished"), "Split Phase"),
        (valid.replace("session-limit: 5", "session-limit: 5\nsession-limit: 8"),
         "duplicate session-limit"),
        (valid.replace("session-limit: 5", "session-limit: 0"), "positive integer"),
    )
    FakeAgent.script = []
    created = list(FakeAgent.created)
    for content, expected in cases:
        path.write_text(content)
        try:
            new_orch().loop()
            raise AssertionError(f"malformed split state accepted: {expected}")
        except ValueError as err:
            assert expected in str(err)
        assert path.read_text() == content, "malformed state must remain recoverable"
    assert FakeAgent.created == created, "malformed state must refuse before launch"
    print("scenario 48 (duplicate/malformed Split and limit fields refuse "
          "without mutation or agent launch): PASS")


def scenario_49_split_waits_for_remediation(repo: Path) -> None:
    path = split_fixture(repo, verdict="changes-requested")
    work_sid: list[str] = []

    def remediate(agent: FakeAgent, prompt: str) -> None:
        assert "REMEDIATION SESSION" in prompt
        assert not o.parse_task(path).split_phase
        work_sid.append(agent.agent_id)
        bump_est(path, agent)
        path.write_text(path.read_text() + (
            f"\n### 2026-01-10 / {agent.agent_id} / "
            "(in_progress → in_progress)\n- Done: repaired the current finding\n"
            "- Next: remaining planned widget scope\n- Open: none\n"))

    FakeAgent.script = [remediate]
    new_orch().loop()
    assert o.parse_task(path).est_tuple == (6, 6)
    assert not o.parse_task(path).split_phase

    def review(agent: FakeAgent, prompt: str) -> None:
        assert f"review {TASK_ID}" in prompt
        append_review(repo, agent.agent_id, work_sid[0], "pass", DEV_SID,
                      "in_progress")

    FakeAgent.script = [review]
    new_orch().loop()
    assert path.exists(), "--once stops after the passing review"
    assert o.Orchestrator.split_due(o.parse_task(path))

    def split(agent: FakeAgent, prompt: str) -> None:
        assert "split-task" in prompt
        finish_split(repo, agent)

    FakeAgent.script = [split]
    new_orch().loop()
    assert not path.exists() and not FakeAgent.script
    print("scenario 49 (over-limit changes-requested continues remediation; "
          "passing re-review enables split on attach): PASS")


def scenario_50_split_final_gate_completes(repo: Path) -> None:
    path = split_fixture(repo, status="final_review", reviewed=False)
    orch = new_orch()
    orch.once = False
    review_sid: list[str] = []

    def review(agent: FakeAgent, prompt: str) -> None:
        review_sid.append(agent.agent_id)
        assert f"review {TASK_ID}" in prompt
        append_review(repo, agent.agent_id, DEV_SID, "pass", DEV_SID,
                      "completed")

    def closeout(agent: FakeAgent, prompt: str) -> None:
        assert agent.agent_id == review_sid[0]
        assert "ai-sync-v2" in prompt and "split-task" not in prompt
        assert not o.parse_task(path).split_phase
        o.ARCHIVE_DIR.mkdir(exist_ok=True)
        path.rename(o.ARCHIVE_DIR / path.name)
        o.INDEX_FILE.write_text("")
        report_remaining(repo)

    FakeAgent.script = [review, closeout]
    orch.loop()
    assert not FakeAgent.script
    assert o.parse_task(o.ARCHIVE_DIR / path.name).status == "completed"
    assert not (o.TASKS_DIR / f"{SPLIT_TARGET}.md").exists()
    print("scenario 50 (over-limit final pass completes normally without a successor): PASS")


def scenario_51_split_final_review_stall(repo: Path) -> None:
    path = split_fixture(repo, status="final_review")
    orch = new_orch()
    asked: list[str] = []

    def ask(banner: str, kind: str = "") -> str:
        asked.append(kind)
        assert kind == "final-review-stall"
        return "Conclude the final review gate from the recorded evidence."

    orch.ask_human = ask

    def conclude(agent: FakeAgent, prompt: str) -> None:
        assert f"review {TASK_ID}" in prompt
        assert not o.parse_task(path).split_phase
        append_review(repo, agent.agent_id, DEV_SID, "pass", DEV_SID,
                      "completed")

    FakeAgent.script = [conclude]
    orch.loop()
    assert asked == ["final-review-stall"]
    assert o.parse_task(path).status == "completed"
    assert not o.parse_task(path).split_phase
    assert not FakeAgent.script
    print("scenario 51 (passing final_review stall is escalated, never split): PASS")


def scenario_52_split_partial_review_batch(repo: Path) -> None:
    path = split_fixture(repo, reviewed=False)
    path.write_text(path.read_text() + (
        "\n### 2026-01-09 / batched-work-2 / (in_progress → in_progress)\n"
        "- Done: second landed unit\n- Next: remaining scope\n- Open: none\n"
        "\n### 2026-01-09 / batched-work-3 / (in_progress → in_progress)\n"
        "- Done: third landed unit\n- Next: remaining scope\n- Open: none\n"))
    orch = new_orch()
    orch.once = False

    def partial_batch(agent: FakeAgent, prompt: str) -> None:
        assert f"review {TASK_ID}" in prompt
        for sid in (DEV_SID, "batched-work-2"):
            append_review(repo, agent.agent_id, sid, "pass", DEV_SID,
                          "in_progress")
        task = o.parse_task(path)
        assert task.unreviewed_dev_sids() == ["batched-work-3"]
        assert not orch.split_due(task), "batch-internal passes cannot skip pending work"

    def finish_batch(agent: FakeAgent, prompt: str) -> None:
        assert f"review {TASK_ID}" in prompt
        assert not o.parse_task(path).split_phase
        append_review(repo, agent.agent_id, "batched-work-3", "pass", DEV_SID,
                      "in_progress")

    def split(agent: FakeAgent, prompt: str) -> None:
        assert "split-task" in prompt
        finish_split(repo, agent)

    FakeAgent.script = [partial_batch, finish_batch, split]
    orch.loop()
    assert not FakeAgent.script
    assert (o.ARCHIVE_DIR / path.name).is_file()
    print("scenario 52 (partial batched pass reviews every pending unit before split): PASS")


def scenario_53_split_new_reservation_guard(repo: Path) -> None:
    for status, verdict in (("in_progress", "changes-requested"),
                            ("final_review", "pass"), ("completed", "pass")):
        path = split_fixture(repo, status=status, verdict=verdict)
        before = path.read_bytes()
        created = list(FakeAgent.created)
        FakeAgent.script = []
        try:
            new_orch().run_split()
            raise AssertionError(f"new split accepted at {status}/{verdict}")
        except SystemExit as err:
            assert "cannot start split" in str(err)
        assert path.read_bytes() == before
        assert FakeAgent.created == created
    print("scenario 53 (fresh split admission refuses CR and lifecycle-only states): PASS")


# -- dependency wait and unresumable blocked tasks (scenarios 54-56) ---------
#
# Wrappers tell these endings apart by exit code, so the literals are pinned
# here rather than read back from the module under test.
EXIT_DEPENDENCY_WAIT = 3
EXIT_MANUAL_UNBLOCK = 4
DEP_ID = "2026-02-01-dependency-task"
WAITER_ID = "2026-02-01-waiting-task"
BLOCKED_ID = "2026-02-02-blocked-task"


def write_task(repo: Path, tid: str, *, status: str = "pending",
               blockers: str = "[]", claimed: str = "", log: str = "",
               extra: str = "") -> Path:
    p = repo / ".ai-tasks" / f"{tid}.md"
    p.write_text(f"""---
id: {tid}
status: {status}
session-est: 0/1
session-limit: 4
blockers: {blockers}
claimed-by: {claimed}
---

# {tid}

{extra}## Session log
{log}""")
    return p


def refuse_ask(banner: str, kind: str = "") -> str:
    raise AssertionError(f"must not ask the human ({kind}): {banner[:300]}")


def loop_exit_code(orch: o.Orchestrator) -> int | str | None:
    try:
        orch.loop()
    except SystemExit as e:
        return e.code
    raise AssertionError("loop must end with an explicit exit, not return")


def task_orch(tid: str, **kw) -> o.Orchestrator:
    orch = o.Orchestrator(tid, "mock-dev-model", "mock-review-model",
                          api_key=None, once=True, max_sessions=10, **kw)
    orch.log_file = Path(tempfile.mkstemp(suffix=".log")[1])
    orch.ask_human = refuse_ask
    return orch


@contextlib.contextmanager
def no_cli_runs():
    """cc-codex scenarios must never spawn a real `claude`/`codex`."""
    original = o.CliSession.turn

    def refuse(self, prompt: str) -> o.TurnResult:
        raise AssertionError(f"no CLI session may run here: {self.tool} "
                             f"sid={self.sid!r}")

    o.CliSession.turn = refuse
    try:
        yield
    finally:
        o.CliSession.turn = original


def scenario_54_dependency_wait(repo: Path) -> None:
    """A task-id entry in `blockers` is a declared dependency on a pending
    task too, not only a blocked one. While it names an active task file the
    caller starts no session, asks nothing, and ends with the dependency-wait
    exit; once close-out reconciliation removes the archived id, the task is
    an ordinary dev turn."""
    write_task(repo, DEP_ID)
    p = write_task(repo, WAITER_ID, blockers=f"[{DEP_ID}]")
    before = p.read_bytes()
    n_prompts, n_created = len(FakeAgent.prompts), len(FakeAgent.created)
    FakeAgent.script = []
    orch = task_orch(WAITER_ID)
    code = loop_exit_code(orch)
    assert code == EXIT_DEPENDENCY_WAIT, code
    log = orch.log_file.read_text()
    assert f"dependency wait: waiting on {DEP_ID}" in log, log
    assert f"(exit {EXIT_DEPENDENCY_WAIT})" in log, log
    assert "session start:" not in log, "a dependency wait starts no session"
    assert (len(FakeAgent.prompts), len(FakeAgent.created)) \
        == (n_prompts, n_created), "no agent may be created or prompted"
    assert p.read_bytes() == before, "the caller never edits the waiting task"

    # A blocked task with a human question AND an active dependency: the
    # question cannot be acted on until the dependency is archived, so the
    # caller asks nothing (a resume would start a session for the task).
    p = write_task(
        repo, WAITER_ID, status="blocked",
        blockers=f"[{DEP_ID}, external:which API version?]",
        claimed="dev-wait-0001@2026-02-01T00:00:00Z",
        log="\n### 2026-02-01 / dev-wait-0001 / (in_progress → blocked)\n"
            "- Done: adapter stubbed\n- Next: wire the API\n"
            "- Open: which API version?\n")
    orch = task_orch(WAITER_ID)
    orch.backend.resume_session = lambda sid, role: (_ for _ in ()).throw(
        AssertionError("a dependency wait must not resume the blocked sid"))
    assert loop_exit_code(orch) == EXIT_DEPENDENCY_WAIT
    assert f"dependency wait: waiting on {DEP_ID}" in orch.log_file.read_text()

    # A completed task still closes out: completion already happened, and the
    # native hook chain would run that close-out in-session anyway.
    completed = task_orch(WAITER_ID)
    write_task(repo, WAITER_ID, status="completed", blockers=f"[{DEP_ID}]")
    closed: list[bool] = []
    completed.close_out = lambda: closed.append(True)
    completed.loop()
    assert closed == [True], "dependency wait must not hold back close-out"

    # Malformed: an entry naming no active or archived task fails closed with
    # an error exit — neither a wait (nothing will ever archive it) nor a
    # dispatch (the declared dependency may be real but misspelled).
    write_task(repo, WAITER_ID, blockers="[2026-02-01-no-such-task]")
    code = loop_exit_code(task_orch(WAITER_ID))
    assert isinstance(code, str) and "2026-02-01-no-such-task" in code \
        and "names no active or archived task" in code, code
    write_task(repo, WAITER_ID, blockers=f"[{WAITER_ID}]")
    code = loop_exit_code(task_orch(WAITER_ID))
    assert isinstance(code, str) and "names the task itself" in code, code

    # The dependency is archived. Until close-out reconciliation removes the
    # id it is satisfied, never waited on; after removal the task is simply
    # dispatchable (no new status, no caller write).
    archive = repo / ".ai-tasks" / "archive"
    archive.mkdir(exist_ok=True)
    (repo / ".ai-tasks" / f"{DEP_ID}.md").rename(archive / f"{DEP_ID}.md")
    p = write_task(repo, WAITER_ID, blockers=f"[{DEP_ID}]")
    assert task_orch(WAITER_ID).active_dependencies(o.parse_task(p)) == [], \
        "an archived dependency is satisfied"
    p = write_task(repo, WAITER_ID, blockers="[]")

    def dev(agent: FakeAgent, prompt: str) -> None:
        assert f"task {WAITER_ID}" in prompt, prompt[:400]
        bump_est(p, agent)
        t = o.re.sub(r"^status:.*$", "status: in_progress", p.read_text(),
                     flags=o.re.MULTILINE)
        p.write_text(t + (f"\n### 2026-02-01 / {agent.agent_id} / "
                          "(pending → in_progress)\n- Done: wired the API\n"
                          "- Next: review\n- Open: none\n"))

    FakeAgent.script = [dev]
    orch = task_orch(WAITER_ID)
    orch.loop()
    assert not FakeAgent.script, "the unblocked task must get its dev turn"
    assert o.parse_task(p).status == "in_progress"
    assert "dependency wait" not in orch.log_file.read_text()
    print("scenario 54 (task-id blockers: dependency wait exit, no question, "
          "dispatch once removed): PASS")


def blocked_without_claim(repo: Path, *, claimed: str = "",
                          extra: str = "") -> Path:
    return write_task(
        repo, BLOCKED_ID, status="blocked",
        blockers="[external:keep the legacy shim or drop it?]",
        claimed=claimed, extra=extra,
        log="\n### 2026-02-02 / manual-0001 / (in_progress → blocked)\n"
            "- Done: shim isolated\n- Next: apply the ruling\n"
            "- Open: keep the legacy shim or drop it?\n")


def scenario_55_blocked_unresumable_claim(repo: Path) -> None:
    """A blocked task whose `claimed-by` this run cannot reopen asks nothing:
    it prints the blockers plus the manual-unblock guidance and ends with the
    manual-unblock exit, on every backend. Resuming an empty id is an error
    at the backend boundary — never a silently fresh conversation."""
    backends = {
        "cursor": None,
        "cc-codex/claude": ("claude", "claude-opus-5", "max",
                            "codex", "gpt-5.5", "xhigh"),
        "cc-codex/codex": ("codex", "gpt-5.5", "xhigh",
                           "claude", "claude-opus-5", "max"),
    }
    with no_cli_runs():
        for name, agents in backends.items():
            p = blocked_without_claim(repo)
            before = p.read_bytes()
            sessions_before = o._session_map_load()
            n_prompts = len(FakeAgent.prompts)
            orch = task_orch(BLOCKED_ID)
            if agents:
                orch.backend = o.CliBackend(orch, *agents)
            else:
                orch.backend.resume_session = (
                    lambda sid, role: (_ for _ in ()).throw(AssertionError(
                        f"resume must not be attempted for {sid!r}")))
            code = loop_exit_code(orch)
            assert code == EXIT_MANUAL_UNBLOCK, (name, code)
            log = orch.log_file.read_text()
            assert "keep the legacy shim or drop it?" in log, (name, log)
            assert "unblock manually" in log, (name, log)
            assert "manual unblock needed: claimed-by names no session" in log \
                and f"(exit {EXIT_MANUAL_UNBLOCK})" in log, (name, log)
            assert "HUMAN INPUT NEEDED" not in log, name
            assert p.read_bytes() == before, name
            assert o._session_map_load() == sessions_before, \
                f"{name}: nothing may be registered for an empty claim"
            assert len(FakeAgent.prompts) == n_prompts, name

            backend = (o.CliBackend(orch, *agents) if agents
                       else o.CursorBackend(orch, "m", "m", None))
            for sid in ("", "   "):
                try:
                    backend.resume_session(sid, "dev")
                    raise AssertionError(f"{name}: resume({sid!r}) must raise")
                except o.SessionStartError as err:
                    assert "no session" in str(err), (name, err)

    # The session classes hold the same line on their own: a claude resume
    # needs an id, and a codex turn after the first never falls back to a
    # fresh `codex exec` when no id was captured.
    orch = task_orch(BLOCKED_ID)
    try:
        o.ClaudeSession(orch, "claude-opus-5", "max", sid="", resume=True)
        raise AssertionError("ClaudeSession must refuse an empty resume id")
    except o.SessionStartError as err:
        assert "no session" in str(err), err
    xs = o.CodexSession(orch, "gpt-5.5", "xhigh")
    xs.first_turn = False
    try:
        xs._argv("CONTINUE")
        raise AssertionError("a codex continuation without an id must raise")
    except o.SessionStartError as err:
        assert "no session" in str(err), err

    # A record this run cannot honor is the same ending, decided before the
    # question rather than after the human has typed an answer.
    legacy = o._session_map_load()
    legacy["legacy-cx"] = {"tool": "codex", "native_id": "legacy-cx"}
    o.SESSION_MAP.parent.mkdir(parents=True, exist_ok=True)
    o.SESSION_MAP.write_text(json.dumps(legacy))
    blocked_without_claim(repo, claimed="legacy-cx@2026-02-02T00:00:00Z")
    with no_cli_runs():
        orch = task_orch(BLOCKED_ID)
        orch.backend = o.CliBackend(orch, *backends["cc-codex/claude"])
        assert loop_exit_code(orch) == EXIT_MANUAL_UNBLOCK
    log = orch.log_file.read_text()
    assert "--dev-agent codex" in log and "manual unblock needed" in log, log

    # A blocked split transfer with no claimed conversation: same ending.
    marker = ("## Split\n\n- Phase: preparing\n"
              "- Reason: interim review pass at 5 dev sessions, limit 5\n\n")
    blocked_without_claim(repo, extra=marker)
    orch = task_orch(BLOCKED_ID)
    orch.backend.resume_session = lambda sid, role: (_ for _ in ()).throw(
        AssertionError("a blocked split with no claim must not resume"))
    assert loop_exit_code(orch) == EXIT_MANUAL_UNBLOCK
    assert "manual unblock needed: claimed-by names no session" \
        in orch.log_file.read_text()
    print("scenario 55 (blocked, unresumable claim → no question, guidance, "
          "manual-unblock exit on every backend): PASS")


def scenario_56_blocked_resumable_cli_claim(repo: Path) -> None:
    """A recorded cc-codex claim keeps the existing path: the human is asked,
    then the SAME conversation is resumed with the answer."""
    sid = "cc-blocked-0001"
    o._session_map_register(sid, "claude", sid, "claude-opus-5", "max")
    p = blocked_without_claim(repo, claimed=f"{sid}@2026-02-02T00:00:00Z")
    p.write_text(p.read_text().replace("/ manual-0001 /", f"/ {sid} /"))
    asked: list[str] = []
    resumed: list[tuple[str, bool, str]] = []

    def ask(banner: str, kind: str = "") -> str:
        assert kind == "blocked", kind
        asked.append(banner)
        return "drop the shim"

    def resumed_turn(self, prompt: str) -> o.TurnResult:
        resumed.append((self.sid, getattr(self, "resume", False), prompt))
        t = o.re.sub(r"^status:.*$", "status: in_progress", p.read_text(),
                     flags=o.re.MULTILINE)
        p.write_text(o.re.sub(r"^blockers:.*$", "blockers: []", t,
                              flags=o.re.MULTILINE))
        return o.TurnResult(status="finished")

    original = o.CliSession.turn
    o.CliSession.turn = resumed_turn
    try:
        orch = task_orch(BLOCKED_ID)
        orch.ask_human = ask
        orch.backend = o.CliBackend(orch, "claude", "claude-opus-5", "max",
                                    "codex", "gpt-5.5", "xhigh")
        orch.handle_blocked()
    finally:
        o.CliSession.turn = original
    assert len(asked) == 1 and f"BLOCKED by dev session {sid}" in asked[0]
    assert len(resumed) == 1, resumed
    assert resumed[0][:2] == (sid, True), resumed[0][:2]
    assert "drop the shim" in resumed[0][2]
    assert o.parse_task(p).status == "in_progress"
    assert "manual unblock needed" not in orch.log_file.read_text()
    print("scenario 56 (blocked, recorded cc-codex claim → unchanged "
          "ask-then-resume): PASS")


# The question a quantx-lane2 dev session blocked on: one double-quoted
# `external:` entry whose text holds commas, colons, parentheses, semicolons
# (and here a `#`). The comma-splitting reader turned it into five entries,
# four of them "task ids", and the run exited 1 instead of asking.
QUOTED_QUESTION = (
    "external:Q1 may an existing run later move into another group, and may "
    "an instance be linked later? Options: (a) neither, every link fixed at "
    "creation, earlier work organized by new runs (recommended); (b) both, "
    "see issue #12")
OTHER_ID = "2026-02-03-archived-task"


def scenario_57_blockers_entry_syntax(repo: Path) -> None:
    """A blocked question is one `blockers` entry whatever it holds. The run
    that blocked goes on to ask it (no exit 1); quoted and unquoted entries
    mix with task ids; an empty list is empty; an entry naming the task
    itself or no task still fails closed."""
    # 1. The incident, end to end: a dev session blocks with the quoted
    #    question; the same run then asks it and resumes that session.
    p = write_task(repo, WAITER_ID, status="in_progress")

    def dev_blocks(agent: FakeAgent, prompt: str) -> None:
        bump_est(p, agent)
        t = o.re.sub(r"^status:.*$", "status: blocked", p.read_text(),
                     flags=o.re.MULTILINE)
        t = o.re.sub(r"^blockers:.*$",
                     lambda _m: f'blockers: ["{QUOTED_QUESTION}"]', t,
                     flags=o.re.MULTILINE)
        p.write_text(t + (f"\n### 2026-02-03 / {agent.agent_id} / "
                          "(in_progress → blocked)\n- Done: grouping model "
                          "drafted\n- Next: apply the ruling\n"
                          "- Open: Q1, see blockers\n"))

    asked: list[str] = []

    def ask(banner: str, kind: str = "") -> str:
        assert kind == "blocked", kind
        asked.append(banner)
        return "(a) neither"

    blocked_sid: list[str] = []

    def resumed(agent: FakeAgent, prompt: str) -> None:
        blocked_sid.append(agent.agent_id)
        assert "(a) neither" in prompt, prompt[:400]
        t = o.re.sub(r"^status:.*$", "status: in_progress", p.read_text(),
                     flags=o.re.MULTILINE)
        p.write_text(o.re.sub(r"^blockers:.*$", "blockers: []", t,
                              flags=o.re.MULTILINE))

    def review(agent: FakeAgent, prompt: str) -> None:
        sid = o.parse_task(p).entries[-1].session_id
        t = o.re.sub(r"^claimed-by:.*$",
                     f"claimed-by: {agent.agent_id}@2026-02-03T00:00:00Z",
                     p.read_text(), count=1, flags=o.re.MULTILINE)
        p.write_text(t + (f"\n### 2026-02-03 / {agent.agent_id} / review of "
                          f"{sid} / (in_progress → in_progress)\n"
                          f"- Verdict: pass\n- Group: {sid}\n"
                          "- Findings: none\n"))

    FakeAgent.script = [dev_blocks, resumed, review]
    orch = o.Orchestrator(WAITER_ID, "mock-dev-model", "mock-review-model",
                          api_key=None, once=True, max_sessions=10)
    orch.log_file = Path(tempfile.mkstemp(suffix=".log")[1])
    orch.ask_human = ask
    orch.loop()  # dev blocks, --once ends the first pass
    task = o.parse_task(p)
    assert task.status == "blocked", task.status
    assert orch._blocker_items(task.blockers) == [QUOTED_QUESTION], \
        orch._blocker_items(task.blockers)
    orch.loop()  # the next pass must ask, not exit 1
    assert not FakeAgent.script, f"unconsumed: {FakeAgent.script}"
    assert len(asked) == 1 and QUOTED_QUESTION in asked[0], asked
    assert blocked_sid and blocked_sid[0] == task.claimed_by.split("@")[0], \
        "the answer must reach the conversation that blocked"
    log = orch.log_file.read_text()
    assert "names no active or archived task" not in log, log
    assert o.parse_task(p).status == "in_progress"

    # 2. Entries as parse_task reads them, through the same reader every
    #    caller uses (dependency wait, close-out audit, split check).
    archive = repo / ".ai-tasks" / "archive"
    archive.mkdir(exist_ok=True)
    write_task(repo, DEP_ID)
    (archive / f"{OTHER_ID}.md").write_text(f"---\nid: {OTHER_ID}\n---\n")
    cases = {
        # quoted (all three marks) and unquoted, mixed with task ids
        (f"[{DEP_ID}, \"external:a, b\", 'external:c: d; e', "
         f"`external:f #1, (g)`, external:h, i j (k); l, {OTHER_ID}]  # note"):
            [DEP_ID, "external:a, b", "external:c: d; e", "external:f #1, (g)",
             "external:h, i j (k); l", OTHER_ID],
        # the schema's unquoted style parses as it always did
        "[external:awaiting API spec]": ["external:awaiting API spec"],
        f"[{DEP_ID}, external:which API version?]":
            [DEP_ID, "external:which API version?"],
        "[external:mandrel a, external:mandrel b]":
            ["external:mandrel a", "external:mandrel b"],
        f'["{DEP_ID}", `{OTHER_ID}`]': [DEP_ID, OTHER_ID],
        "T02, T03": ["T02", "T03"],
        # a quote mark inside the text that is not followed by a comma
        '["external:the "fast" path, or the safe one?"]':
            ['external:the "fast" path, or the safe one?'],
        # empty
        "[]": [], "[ ]": [], "": [], "[]   # [] = none": [],
    }
    orch = task_orch(WAITER_ID)
    for value, expected in cases.items():
        q = write_task(repo, WAITER_ID, status="blocked", blockers=value)
        task = o.parse_task(q)
        got = orch._blocker_items(task.blockers)
        assert got == expected, (value, got)
        assert "#" not in task.blockers.rsplit("]", 1)[-1], task.blockers
    q = write_task(repo, WAITER_ID, status="blocked",
                   blockers=next(iter(cases)))
    assert orch.active_dependencies(o.parse_task(q)) == [DEP_ID]
    q = write_task(repo, WAITER_ID, blockers=f'["{QUOTED_QUESTION}"]')
    assert orch.active_dependencies(o.parse_task(q)) == []

    # 3. Fail closed, as before: an entry naming the task itself or no task.
    #    A single word after an unquoted external text is read as a task id.
    for value, needle in (
            (f'["{QUOTED_QUESTION}", {WAITER_ID}]', "names the task itself"),
            ('["external:x, y", 2026-02-01-no-such-task]',
             "'2026-02-01-no-such-task' names no active or archived task"),
            ("[external:options A, B]", "'B' names no active or archived")):
        write_task(repo, WAITER_ID, blockers=value)
        code = loop_exit_code(task_orch(WAITER_ID))
        assert isinstance(code, str) and needle in code, (value, code)
    assert "quoted when the text holds a comma" in code, code
    print("scenario 57 (blockers entry syntax: a quoted question with commas "
          "is asked, never exit 1; fail-closed entries kept): PASS")


@contextlib.contextmanager
def isolated_mock_repo():
    repo = make_repo()
    try:
        patch_module(repo)
        yield repo
    finally:
        with contextlib.suppress(Exception):
            shutil.rmtree(repo)


def scenario_58_closeout_actions(repo: Path) -> None:
    tid = "2026-01-16-closeout-actions"
    task = write_task(repo, tid, status="completed")
    archived = task.parent / "archive" / task.name
    archived.parent.mkdir(exist_ok=True)
    audit = "Remaining-task audit: checked 1 active task(s); updated none; unchanged " + TASK_ID
    orch = o.Orchestrator(tid, "mock-dev-model", "mock-review-model",
                          api_key=None, once=False, max_sessions=10)
    orch.log_file = repo.parent / (repo.name + ".log")
    assert orch._remaining_task_audit_seen(audit)
    for invalid in (audit.replace("1 active", "2 active"), audit.replace(TASK_ID, tid),
                    audit.replace("none", TASK_ID), audit + "\n" + audit):
        assert not orch._remaining_task_audit_seen(invalid), invalid
    orch.last_review_agent = "previous-review"
    seen = []
    def ask(banner: str, kind: str) -> str:
        assert kind == "closeout-incomplete" and "Closeout action: retry-closeout" in banner
        seen.append(banner)
        assert len(seen) <= 2
        return "done" if len(seen) == 1 else "retry-closeout"

    def failed(agent: FakeAgent, prompt: str) -> None:
        assert agent.agent_id == "previous-review"
        raise o.SessionStartError("resume unavailable")

    def finish(agent: FakeAgent, prompt: str) -> None:
        assert agent.agent_id != "previous-review"
        assert tid in prompt and "close-out only" in prompt and "Remaining-task audit" in prompt
        task.rename(archived)
        assistant_text(audit)

    FakeAgent.script = [failed, finish]
    orch.ask_human = ask
    orch.close_out()
    assert len(seen) == 2 and not FakeAgent.script
    assert "archive copy missing" in seen[1]
    assert "close-out done" in orch.log_file.read_text()

    seen.clear()
    def native_ask(banner: str, kind: str) -> str:
        assert kind == "closeout-incomplete" and "audit evidence missing" in banner
        seen.append(banner)
        assert ("Closeout action: retry-closeout" in banner) == (len(seen) == 1)
        return ["retry-closeout", "retry-closeout", "done", "done\n" + audit][len(seen)-1]

    orch._native_closeout_text = "Remaining-task audit:"
    orch.ask_human = native_ask
    FakeAgent.script = [lambda *_: assistant_text("no audit")]
    orch._verify_native_closeout()
    assert len(seen) == 4 and not FakeAgent.script
    assert "performed in-session" in orch.log_file.read_text()
    orch.log_file.unlink()
    print("scenario 58 (close-out recheck, session failure, bounded retry and native audit): PASS")


def main() -> None:
    with isolated_mock_repo() as repo:
        scenario_1_happy_interim(repo)
        scenario_2_dirty_tree_followup(repo)
        scenario_3_budget_escalation(repo)
        scenario_4_blocked(repo)
        scenario_5_event_stream_logging(repo)
        scenario_6_plan_gate(repo)
        scenario_7_cli_event_parsers(repo)
        scenario_8_cursor_effort_selection(repo)
        scenario_9_dispute_escalation(repo)
        scenario_10_context_budget(repo)
        scenario_11_continuation_same_role(repo)
        scenario_12_est_increment_enforced(repo)
        scenario_13_final_gate_loop(repo)
        scenario_14_blocked_review_resume(repo)
        scenario_15_native_closeout_archival(repo)
        scenario_16_advancement_wrapup_review_next(repo)
        scenario_17_final_review_stall(repo)
        scenario_18_native_closeout_incomplete(repo)
        scenario_19_blocked_foreign_sid_exit(repo)
        scenario_20_cli_argv_and_resume_routing(repo)
        scenario_21_blocked_resume_native_closeout(repo)
        scenario_22_closeout_reconciles_remaining_tasks(repo)
        scenario_23_control_dir_channel(repo)
        scenario_24_control_dir_malformed_answers(repo)
        scenario_25_control_dir_stale_files(repo)
        scenario_26_control_dir_stop_answer_and_flag(repo)
        scenario_27_control_dir_graceful_loop_stop(repo)
        scenario_28_session_start_error_logged(repo)
        scenario_29_escalation_discussion(repo)
        scenario_30_prompt_template_validation(repo)
        scenario_31_option_catalog(repo)
    with isolated_mock_repo() as repo:
        scenario_32_split_limit_persists(repo)
    with isolated_mock_repo() as repo:
        scenario_33_split_review_boundary(repo)
    with isolated_mock_repo() as repo:
        scenario_34_roleless_split(repo)
    with isolated_mock_repo() as repo:
        scenario_35_split_open_remediation(repo)
    with isolated_mock_repo() as repo:
        scenario_36_completed_before_split(repo)
    with isolated_mock_repo() as repo:
        scenario_37_split_interruption_recovery(repo)
    with isolated_mock_repo() as repo:
        scenario_38_split_missing_successor_followup(repo)
    with isolated_mock_repo() as repo:
        scenario_39_split_convergence_priority(repo)
    with isolated_mock_repo() as repo:
        scenario_40_split_entry_parsing(repo)
    with isolated_mock_repo() as repo:
        scenario_41_split_invalid_baseline(repo)
    with isolated_mock_repo() as repo:
        scenario_42_split_legacy_reservation(repo)
    with isolated_mock_repo() as repo:
        scenario_43_split_completed_ready_recovery(repo)
    with isolated_mock_repo() as repo:
        scenario_44_split_archived_recovery(repo)
    with isolated_mock_repo() as repo:
        scenario_45_split_archived_stop(repo)
    with isolated_mock_repo() as repo:
        scenario_46_split_successor_identity(repo)
    with isolated_mock_repo() as repo:
        scenario_47_split_limit_immutable_postcheck(repo)
    with isolated_mock_repo() as repo:
        scenario_48_split_malformed_state(repo)
    with isolated_mock_repo() as repo:
        scenario_49_split_waits_for_remediation(repo)
    with isolated_mock_repo() as repo:
        scenario_50_split_final_gate_completes(repo)
    with isolated_mock_repo() as repo:
        scenario_51_split_final_review_stall(repo)
    with isolated_mock_repo() as repo:
        scenario_52_split_partial_review_batch(repo)
    with isolated_mock_repo() as repo:
        scenario_53_split_new_reservation_guard(repo)
    with isolated_mock_repo() as repo:
        scenario_54_dependency_wait(repo)
    with isolated_mock_repo() as repo:
        scenario_55_blocked_unresumable_claim(repo)
    with isolated_mock_repo() as repo:
        scenario_56_blocked_resumable_cli_claim(repo)
    with isolated_mock_repo() as repo:
        scenario_57_blockers_entry_syntax(repo)
    with isolated_mock_repo() as repo:
        scenario_58_closeout_actions(repo)
    print("\nALL MOCK-LOOP SCENARIOS PASSED")


if __name__ == "__main__":
    main()
