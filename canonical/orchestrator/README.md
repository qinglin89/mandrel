# Orchestrator operations manual

Runs the `dev → review → dev → …` loop over one `.ai-tasks/` task with an
independently configured agent, model, and effort for each role; both roles may
use the same selection. The orchestrator is the **machine executor** of the
workflow spec (`.ai-protocol/workflow/runbook.md` + `rolemapping.md`) — a
dumb scheduler: it reads the task file (status + session log), dispatches the
next session, verifies declared outputs afterwards, and pauses for a human on
every decision it is not allowed to make itself. All protocol semantics live
in the deployed suite (`.ai-protocol/`: role contracts, taskfile schema); the
orchestrator only counts and checks. This README is the machine-side
implementation notes; the runbook is the executor-neutral spec.

Everything in this directory is gitignored.

---

## 0. Execution backends (`--backend`)

The scheduler/state machine is backend-independent; only session execution
is pluggable:

| | `--backend cursor` | `--backend cc-codex` (default) |
|---|---|---|
| dev role | Cursor SDK agent, `claude-opus-5-5` | `--dev-agent claude` (default): Claude Code headless (`claude -p`), `claude-opus-5-5` @ `high` effort; `--dev-agent codex`: Codex CLI (`codex exec`), `gpt-6.2-sol` @ `high` effort |
| review role | Cursor SDK agent, `gpt-6.2-sol` | `--review-agent codex` (default): Codex CLI (`codex exec`), `gpt-6.2-sol` @ `high` effort; `--review-agent claude`: Claude Code headless, `claude-opus-5-5` @ `high` effort |
| auth | `CURSOR_API_KEY` (SDK; login not enough) | each selected CLI's own login: `claude` `/login` for any role on the Claude agent, `codex login` for any role on the Codex agent |
| subscription | Cursor only (cheapest) | Claude + OpenAI by default; one provider only when both roles select the same agent |
| protocol context | orchestrator injects it (SDK doesn't run hooks); `AI_ORCH=1` keeps `.cursor` hooks quiet | native: CC hooks + CLAUDE.md import chain, Codex `.codex` hooks (verified firing in `codex exec` and `claude -p`); no injection, no `AI_ORCH` |
| end discipline | orchestrator post-checks (sole enforcement) | each tool's Stop-hook chain + the same post-checks as backstop |
| session ids | SDK agent id | CC: uuid chosen by orchestrator (`--session-id`); Codex: captured from `thread.started`; both recorded in `logs/sessions.json` with the launch model/effort, for resume routing (§5.4) |

## 1. Prerequisites

| Requirement | Why / how |
|---|---|
| `CURSOR_API_KEY` set (`cursor` backend only) | The SDK needs a real API key; `cursor-agent login` is NOT sufficient for the SDK. Put it in `.mandrel/orchestrator/.env` (copy `.env.example`; loaded automatically at startup, file values win) — or export it (fallback when the file is missing or the key is empty there). |
| selected CLIs logged in (`cc-codex` backend only) | Log in to whichever CLI the two roles select. Defaults are Claude Code for dev (check: `claude -p "hi"`) and Codex for review (`codex login`); `--dev-agent` / `--review-agent` change which login a run needs. |
| Clean working tree | Startup refuses otherwise (`working tree is not clean — resolve before orchestrating`). |
| A **real terminal** (tty) | Every escalation reads an answer from stdin. Running with `< /dev/null` EOF-crashes at the first `HUMAN INPUT NEEDED`. `--once` for a single non-interactive-ish session is usually safe but not guaranteed (a blocked session or request event still needs stdin). **Exception:** with `--control-dir` no tty is needed — escalations go through question/answer files (§5). |
| `.venv` in this directory | python3.14 + `cursor-sdk` (see `requirements.txt`; the SDK is optional for `cc-codex`). |

## 2. Invocation

```bash
cd /absolute/path/to/target-repo
# one-time runtime setup can be done by deployment:
#   mandrel deploy --bootstrap-orchestrator /absolute/path/to/target-repo
# or manually: python3.14 -m venv .mandrel/orchestrator/.venv && .mandrel/orchestrator/.venv/bin/python -m pip install -r .mandrel/orchestrator/requirements.txt
# edit .mandrel/orchestrator/.env only for overrides (and CURSOR_API_KEY when using Cursor)
.mandrel/orchestrator/.venv/bin/python .mandrel/orchestrator/orchestrator.py <task-id> [flags]
```

Runtime defaults and named profiles live in `orchestrator.toml`. All
`ORCH_*` variables and `CURSOR_API_KEY` are read from
`.mandrel/orchestrator/.env` first, then from the exported environment. The
selection precedence is:

```text
explicit role flag > role-specific profile > named --profile
  > environment > orchestrator.toml
```

`--profile` is optional: existing commands with no profile keep working.
It remains a backward-compatible shorthand that applies the same named
profile to both roles. `--dev-profile` and `--review-profile` independently
select a role; omitting either inherits `--profile`, while explicitly passing
`default` restores environment/config inheritance for that role.
`default` resolves to Opus 5.5 @ high + GPT-6.2 Sol @ high.
`standard` uses the same models at xhigh; `excellent` uses them at max.
Profiles use Claude Code's full model name (`claude-opus-5-5`); `opus` is the
CLI alias for the latest model in that family, and short forms such as
`opus-5-5` are not valid. An explicit role
flag overrides the corresponding profile field. If `--dev-agent` or `--review-agent` changes a
profile from Claude to Codex or vice versa, that role's `--…-model` and
`--…-effort` must also be explicit: a profile states one complete
agent+model+effort selection, so swapping only the agent would otherwise
launch the other agent's model.

On `cc-codex` both roles select a CLI agent the same way, and each agent
carries its own model namespace, its own environment variables, and its own
effort axis — Claude Code `low..max`, Codex
`none/minimal/low/medium/high/xhigh/max`. A `--review-effort` legal for one
review agent is refused for the other, naming the axis. Selecting the same
agent AND model for both roles is allowed but logs a `NOTICE:` line at launch.
The run still has fresh-context independence because the roles use separate
conversations; it lacks only cross-model diversity. A supervisor can derive the
same condition from `--print-config` (`dev.agent`/`dev.model` versus
`review.agent`/`review.model`).

Supervisors can query the exact effective launch values without a task,
credentials, model-catalog call, or clean-tree check:

```bash
# inherited default
.mandrel/orchestrator/.venv/bin/python \
  .mandrel/orchestrator/orchestrator.py --print-config

# named profile for a selected backend
.mandrel/orchestrator/.venv/bin/python \
  .mandrel/orchestrator/orchestrator.py --print-config \
  --backend cc-codex --profile excellent

# independently select each role
.mandrel/orchestrator/.venv/bin/python \
  .mandrel/orchestrator/orchestrator.py --print-config \
  --dev-profile standard --review-profile excellent
```

The JSON includes `config_revision`, an `effective_revision` that also changes
with environment/resolved values, the available profiles, the authoritative
per-role selections in `profiles.dev` and `profiles.review`, every resolved
model/effort, backend and per-role agent, session/context limits, launch
booleans, control directory, and a per-field `sources` map (`cli`, `profile:<name>`,
`env:<name>`, or `config`). The legacy top-level `profile` field remains the
run-wide `--profile` selection (or `default`) for compatibility. Every real
run writes the same JSON on the stable startup log line
`effective-config: {...}` so a supervisor can persist the actual launch
snapshot.

Beside those resolved values the same JSON carries `options`: everything a
launch MAY select, independent of what this query did select. It lists
`backends`, `run_profiles`, `role_profiles` (the role-flag vocabulary,
including `default`), `codex_sandbox`, the ascending effort vocabulary per
axis in `efforts` (plus `effort_aliases` for spellings accepted but never
offered), and `agents[<backend>][<role>][<agent>]` with that agent's
`effort_axis`, `efforts`, and catalogued `models`. A caller can therefore
build role-correct controls by filtering on backend, role, and agent without
restating which axis applies: on `cc-codex` the selected agent fixes the
axis; on `cursor` both roles run the one SDK — published under the agent name
`cursor`, and the axis belongs to the model family, so the agent-level
`effort_axis`/`efforts` are null and each model entry states its own. A role
whose resolved `agent` is null (cursor dev) looks itself up under the
backend's own name.

Model ids come from the `[catalog.<backend>.<agent>]` tables in
`orchestrator.toml` and are advisory: they state what a caller may offer,
never what a run may launch. `--dev-model` / `--review-model` still accept an
id outside the catalog, so a new model needs a config edit to be *offered*,
never to be *used*. Effort values are not advisory — they are the startup
allowlist itself.

| Flag / env | Default | Meaning |
|---|---|---|
| `<task-id>` | — | e.g. `2026-06-23-v1-risk-control` (file `.ai-tasks/<id>.md` must exist; trailing `.md` tolerated) |
| `--print-config` | off | print effective launch configuration as JSON and exit; `<task-id>` is optional in this mode |
| `--profile` | unset | backward-compatible run-wide `standard` or `excellent` selection; applies to both roles unless a role-specific profile overrides it |
| `--dev-profile` | unset | `default`, `standard`, or `excellent` for dev; unset inherits `--profile`, while `default` explicitly inherits environment/config |
| `--review-profile` | unset | `default`, `standard`, or `excellent` for review; unset inherits `--profile`, while `default` explicitly inherits environment/config |
| `--once` | off | run exactly ONE session (dev, review, or split, whichever is due), then exit |
| `--backend` / `ORCH_BACKEND` | `cc-codex` | `cursor` or `cc-codex` (see §0) |
| `--dev-agent` / `ORCH_CC_DEV_AGENT` (`cc-codex` only) | `claude` | `claude` = Claude Code headless for dev sessions; `codex` = Codex CLI for dev sessions |
| `--review-agent` / `ORCH_CC_REVIEW_AGENT` (`cc-codex` only) | `codex` | same axis for the review role, including the close-out session it resumes |
| `--plan-gate` | off | every dev session first proposes goal+plan and blocks for your confirmation before implementing (see §5.8) |
| `--dev-model` / `ORCH_DEV_MODEL` (cursor) / `ORCH_CC_MODEL` (`cc-codex --dev-agent claude`) / `ORCH_CODEX_DEV_MODEL` (`cc-codex --dev-agent codex`) | `claude-opus-5-5` (cursor) / `claude-opus-5-5` (Claude dev) / `gpt-6.2-sol` (Codex dev) | dev-role model, in the selected agent's own namespace (SDK wants **base** ids, not the `-thinking-high` variants `cursor-agent models` lists) |
| `--review-model` / `ORCH_REVIEW_MODEL` (cursor) / `ORCH_CODEX_MODEL` (`cc-codex --review-agent codex`) / `ORCH_CC_REVIEW_MODEL` (`cc-codex --review-agent claude`) | `gpt-6.2-sol` (cursor) / `gpt-6.2-sol` (Codex review) / `claude-opus-5-5` (Claude review) | review-role model, in the selected agent's own namespace |
| `--dev-effort` / `ORCH_CURSOR_DEV_EFFORT` (cursor) / `ORCH_CC_EFFORT` (`cc-codex --dev-agent claude`) / `ORCH_CODEX_DEV_EFFORT` (`cc-codex --dev-agent codex`) | `high` (Cursor) / `high` (Claude dev) / `high` (Codex dev) | dev-role effort. Cursor and Claude Code use the claude effort axis `low..max`; Codex dev uses the reasoning axis `none/minimal/low/medium/high/xhigh/max` |
| `--review-effort` / `ORCH_CURSOR_REVIEW_EFFORT` (cursor) / `ORCH_CODEX_EFFORT` (`cc-codex --review-agent codex`) / `ORCH_CC_REVIEW_EFFORT` (`cc-codex --review-agent claude`) | `high` (Cursor) / `high` (Codex review) / `high` (Claude review) | review-role effort, validated on the selected review agent's axis. Codex/Cursor-gpt reasoning: `none/minimal/low/medium/high/xhigh/max` (the extra-high tier is spelled `xhigh`; Cursor calls it `extra-high`, and the orchestrator translates either spelling). Claude Code: `low..max` |
| `ORCH_CODEX_SANDBOX` | `danger-full-access` | cc-codex only: codex `-s` sandbox mode. Full access by default (ruled 2026-07-04): `workspace-write` leaves `.git` read-only, so review-side ai-sync commits and close-out absorption fail |
| `--max-sessions` / `ORCH_MAX_SESSIONS` | 40 | safety budget per run; exit (resumable) when exhausted |
| `ORCH_CONTEXT_BUDGET` | 200000 | per-session context ceiling |
| `--control-dir` | unset | file-based control channel for orch-hub: questions/answers plus `stop.flag` (§5); unset preserves interactive stdin |

Effort values are validated at startup against a per-axis allowlist —
claude/fable axis: `low/medium/high/xhigh/max`; gpt/codex axis:
`none/minimal/low/medium/high/xhigh/max` (+ `extra-high` alias). The server
accepts unknown effort values **silently** and falls back to the default
effort (verified with a bogus value), so a typo would otherwise silently
downgrade the run; the orchestrator refuses instead.

Constants in the source: `MAX_FOLLOWUPS = 3` (post-check fix round-trips per
session) and `GROUP_BUDGET = 2` (changes-requested re-reviews per convergence
group). Configurable launch defaults are in `orchestrator.toml`, not duplicated
as source literals.

### Exit codes

A wrapper (orch-hub, a shell loop) can tell how a run ended from the exit code
alone; the matching log line is the human-readable record.

| Exit | Meaning | Log line |
|---|---|---|
| 0 | finished: close-out or split done, `--once` session done, or `stop.flag` honored at a session boundary | `orchestrator done` (after `control-dir stop request …` for `stop.flag`) |
| 1 | error: startup/session failure, malformed task state, exhausted `--max-sessions`, `stop` answered, a resume that failed after the answer | message on stderr; `ERROR: …` where a session failed to start |
| 2 | usage error (argparse) | usage text on stderr |
| 3 | **dependency wait** — `blockers` names an active task; no session started, nothing asked (§3) | `dependency wait: waiting on <ids> — … (exit 3)` |
| 4 | **manual unblock needed** — blocked, and this run cannot reopen the `claimed-by` conversation; nothing asked (§5.4) | `manual unblock needed: <reason> — … (exit 4)` |

Codes 3 and 4 are clean, not-dispatchable endings: the task file is
unchanged (bar a legacy `session-limit` freeze) and a rerun re-derives the
turn. Neither is finished work: 3 clears once the dependency is archived (its
close-out reconciliation removes the id), 4 after a manual unblock.

Note on cc-codex permissions: `claude -p` runs with
`--dangerously-skip-permissions` and codex with `danger-full-access` (both
overridable) — the safety gates are the protocol layer (conduct-annex
blocking rules, authority tiers) plus the post-checks, not per-command
approval prompts or filesystem sandboxes.

## 3. How a turn is chosen (state machine)

Turn selection is specified in the runbook (`.ai-protocol/workflow/runbook.md`
§2) — the orchestrator implements it verbatim. Each loop iteration re-parses
the task file from scratch — there is no in-memory flow state. That means you
can stop the orchestrator at any point (Ctrl-C between sessions, `stop` at a
prompt) and later restart it, or interleave manual Claude Code / Codex /
Cursor sessions: it re-derives the turn from the file. Implementation view:

```mermaid
flowchart TD
    P[parse task file] --> D{not completed and\nblockers name an\nactive task?}
    D -- yes --> W[dependency wait\nno session, exit 3]
    D -- no --> C{status?}
    C -- recorded Split --> S[resume split transfer\ndev agent, no role contract] --> X
    C -- completed --> CO[close-out: ai-sync-v2\nverify archive] --> X[exit]
    C -- blocked --> RB{claimed-by\nreopenable here?}
    RB -- no --> MU[guidance only\nno question, exit 4]
    RB -- yes --> H[HUMAN: answer blocker] --> R1[resume blocked\nconversation] --> P
    C -- else --> O{open remediation\nfix set?}
    O -- yes --> DEV
    O -- no --> U{unreviewed\ndev entries?}
    U -- yes --> REV[review session\nreview agent+model] --> CV{verdict\nchanges-requested?}
    CV -- no --> P
    CV -- yes --> B{group budget\nexceeded or reviewer\nescalated?}
    B -- no --> P
    B -- yes --> H2[HUMAN: binding ruling] --> P
    U -- no --> L{in_progress, review pass\nand current >= session-limit?}
    L -- yes --> S
    L -- no --> F{status ==\nfinal_review?}
    F -- yes --> V{latest verdict\nchanges-requested?}
    V -- yes --> DEV
    V -- no --> H3[HUMAN: ruling for\nfresh review] --> REV
    F -- no --> DEV[dev session\ndev agent+model] --> P
```

A task-id entry in `blockers` is a declared dependency, on a `pending` task as
much as a `blocked` one. While any names a task file still in `.ai-tasks/`,
the loop starts no session of any kind for the task and asks nothing: it logs
the ids and exits 3 (§2, Exit codes). The loop never edits `blockers`; the
wait ends once the named task is archived (its close-out reconciliation then
removes the id) or the id is removed, and the task dispatches normally. An
entry naming the task itself or no active or archived task refuses with
exit 1. `external:` entries never cause a wait. Entries are read per the
taskfile schema's entry syntax: a quoted entry is one entry whatever it
holds, and an unquoted `external:` text runs on across commas until a
quoted entry, another `external:` entry, or a bare task id — so a blocked
question with commas is never mistaken for task ids. A `completed` task
still closes out.

`session-limit` is a task-level **review-boundary** safeguard, distinct from
the run-local `--max-sessions` budget. Intake freezes it at the initial
`session-est` total + 3. For an existing task without this field, the first
orchestrator attach writes then-current total + 3 before any session can
re-estimate; subsequent runs preserve it. Malformed estimates/limits refuse
dispatch rather than guessing. `--print-config` remains read-only.

After a completed review returns `pass`, an `in_progress` task at
`current >= session-limit` dispatches `/split-task` for its remaining work.
A passed final gate sets `completed` and closes out normally. Failed reviews
continue remediation even beyond the threshold, with the normal group-budget
and dispute rulings. Open fix sets and pending reviews finish before the
split check. The skill verifies that substantive work remains; a plan-slice
label or lifecycle bookkeeping alone does not justify creating a successor.

Split uses a fresh session with the dev agent/model/effort, without a dev or
review role, plan gate, or dev counter increment. The scheduler reserves
`## Split` before launch; the skill persists its successor id before intake.
Preparing/ready transfers resume before ordinary dispatch, including a
completed or archived source whose closeout was interrupted. A blocked split
resumes its recorded conversation after a human answer. Post-checks verify
the source archive, unchanged count/limit, the same independent pending
successor and its index row, and ordinary closeout obligations. The skill
verifies semantic coverage and moves dependencies on unfinished work to the
successor. Split bookkeeping carries `Kind: split` and is not pending dev
work. Successful transfer ends this run; the successor is not auto-started.

Split completion is administrative closure, not a review pass. Consumers
that need the original whole scope completed must follow the recorded
successor rather than treating the source archive alone as delivery evidence.


## 4. What one session looks like

Each protocol session = one **fresh** conversation on the backend (fresh
context; resume is used only for blocked sessions, post-check followups,
and close-out). Every prompt/banner text lives as a single-source template
file under `prompts/` (`entry/` + `midflight/`, one file per
prompt/fragment, strict `{{var}}` substitution; post-session requirement
lines live in `prompts/postcheck-contract.md` keyed by check-id) — the same
files a human standing in for the orchestrator reads. Startup validates the
whole surface (missing/malformed template, undeclared placeholder, or a
contract↔check mapping that isn't 1:1 both ways refuses the run, like the
effort allowlist); composition stays in builder code. The first prompt is
assembled by the orchestrator:

- protocol block — `cursor` backend only: generated by piping
  `{"conversation_id": <agent-id>}` into `.cursor/hooks/session-start.sh`
  (with `AI_ORCH` stripped for that one call). The `cc-codex` backend skips
  this — CC's CLAUDE.md import chain / hooks and Codex's hooks load the
  protocol natively (verified: both fire headless);
- the conduct annex (`prompts/entry/conduct-annex.md`) — headless rules:
  never ask inline, block via `status: blocked` instead; self-enforce the
  session-end bookkeeping (clean tree, session-log entry, role-legal
  status);
- role invocation line (`task <id>` / `review <id>`) plus the role contract
  text inlined ahead of it: review prompts carry the full review contract
  (`.ai-protocol/protocols/review.md`); dev prompts carry the mode contract
  selected by the caller's remediation predicate
  (`.ai-protocol/protocols/dev-remediation.md` when the latest review
  verdict is `changes-requested`, else
  `.ai-protocol/protocols/dev-advancement.md`);
- an **ENTRY CHECKLIST** instantiated with this session's concrete values
  (claimed-by id@timestamp; dev: `session-est: 1/3 → 2/3` and
  `pending → in_progress` when applicable; review: the pending review set
  at dispatch, and a no-est reminder);
- dev advancement prompts include the protocol's **preReEst** step: compare
  overall Scope/Acceptance, any `## Session plan`, and the latest Next/Open;
  split only current/future unimplemented slices if the current slice is too
  large; then work one clear slice and optionally log `Plan-slice: <slice>`.
  Remediation prompts explicitly skip preReEst and may log
  `Plan-slice: remediation for review group <sid>`;
- a **POST-SESSION CHECKS** preview — rendered from the SAME spec table
  `post_checks` executes afterwards (single-sourced, so prompt and checker
  cannot drift). The status line of the preview is the per-session-kind
  menu from the taskfile transition table, instantiated with the entry
  status (advancement / remediation / interim / final gate).

The **conversation id is the session id** — it's what appears in
`### <date> / <session-id> / …` log entries and in `claimed-by`. For CC the
orchestrator picks the uuid itself (`--session-id`) so the first prompt can
name it; Codex assigns its own on the first event and the orchestrator
tells the agent to use the id from its session-start context.

After the agent ends, the orchestrator replays the Stop-hook checks:

1. clean tree (`git status --porcelain` empty);
2. a `## Session log` entry exists for this session id;
3. status legal for the role (dev: `in_progress|final_review|blocked`,
   never `completed`; review: strict transition table keyed by the status
   found at entry);
4. review entries additionally need `Verdict:` and `Group:` lines;
5. dev sessions must have incremented `session-est` `<current>` (part of
   the claim; review sessions don't consume the estimate);
6. a remediation session (latest review verdict was changes-requested at
   entry) must not have changed `status` at all.

Violations are sent back **into the same conversation** to fix — up to 3
followups, then it escalates to you.

**Context budget** (port of the interactive Stop hook's
`stop-context-check.sh`): after every turn the orchestrator estimates the
conversation size — cursor backend: full conversation JSON / 4 chars per
token; claude: the per-request usage of the latest MAIN-thread assistant
event (input + cache reads/creation + output; subagent events and the
`result` event's usage are ignored — the latter is CUMULATIVE across the
run's requests and overcounts by orders of magnitude); codex: the session
rollout transcript's chars / 4 (`$CODEX_HOME/sessions/…/rollout-*-<thread-
id>.jsonl`, the same approximation codex's own Stop hook applies; file not
found → estimate unavailable → budget check skipped). Every `run finished`
log line carries `context≈N tokens` (both backends; live cc-codex values
run tens-of-k — 46k–87k observed across the 2026-07-04 drills). Over
`CONTEXT_BUDGET` (200k default):

- post-checks clean → the session simply takes no further turns (any
  remaining work lands in a fresh session — the loop re-derives the turn);
- post-checks failing → the followup becomes a **wrap-up instruction**
  (clean tree, session-log handoff entry, no new work). For dev advancement
  with a `## Session plan`, the wrap-up prompt asks the agent to split the
  remaining current slice into one-session-sized continuation work, preferably
  by adding a slice like `session-2-cont` instead of renumbering later slices.
  If wrap-up still fails after `MAX_FOLLOWUPS`, you're asked to fix manually.

**One dev session = one reviewable unit** (runbook §3): an ADVANCEMENT session's
landed work is reviewed before the next dev session advances, no matter
why the session ended (planned convergence or context overage) — its
wrap-up is an ordinary clean handoff and never opens a fix set
(post-checked). The frontmatter `fix-set: open` flag is
**remediation-only**: a remediation session that wraps before its fix set
is complete sets it, and the loop dispatches a fresh DEV (remediation)
session instead of a re-review; re-review waits until the fix set
completes (the `fix-set` line removed). The flag without an open
remediation is ignored with a WARNING. Review-side continuation needs no
flag: a review that wraps mid-set leaves sids pending, so the next turn is
a review anyway (one review entry per pending sid — a sid named only in
prose stays pending).

Escalation prompts are hardened: every `HUMAN INPUT NEEDED` banner is also
written to the log file (auditable afterwards), stale buffered stdin lines
are drained before reading (a stray Enter pressed during an hour-long run
can no longer silently answer a blocker), and empty answers are re-prompted.

## 5. Human interactions (all of them)

Escalation semantics (budgets, rulings, what each escalation means) are
specified in the runbook (`.ai-protocol/workflow/runbook.md` §4); this
section is the machine-side mechanics. Every escalation looks the same on
the terminal:

```
========================================================================
HUMAN INPUT NEEDED
========================================================================
<banner explaining the situation>
(discussion-capable escalations also show the opt-in reply hint)
(type your answer; 'stop' aborts the orchestrator)
answer>
```

`stop` always aborts the whole orchestrator cleanly (tree is clean between
sessions, so a later restart just re-derives the turn). A **plain answer is
binding exactly as before**. When the escalation has a live or resumable
agent session, an answer beginning with `?`, `？`, or `discuss:`
(case-insensitive) is instead a discussion turn: the marker is stripped and
the rest is sent into that escalation's own session under a strict read-only
instruction. The agent's reply is surfaced as a new `HUMAN INPUT NEEDED`
question, and the loop repeats until you give a plain binding answer. The
banner advertises this option only when discussion is available.

Every discussion round is an ordinary question/answer pair. Under
`--control-dir`, it therefore gets a new sequence number and retains the
original escalation `kind`; no hub-specific protocol or discussion kind is
needed. If a no-session escalation receives a marker anyway, the orchestrator
re-asks with `Discussion not available on this escalation` instead of
recording the marker text as a ruling. `plan-gate` is deliberately unchanged:
its existing confirmation loop already sends every non-confirm answer back to
the planning session, so marker-looking text there remains ordinary plan
feedback.

With `--control-dir DIR` the same escalations flow through files instead of
stdin (for an external supervisor such as orch-hub; no tty needed):

- Each escalation atomically writes `NNN-question.json` — `{seq, ts, kind,
  banner, message}` (`message` = `banner` for now; `kind` names the
  escalation per §5.1–5.8: `request | run-error | followups-exhausted |
  blocked | convergence-budget | dispute-unresolved | final-review-stall |
  closeout-incomplete | plan-gate`) — then polls for `NNN-answer.json`
  once a second. Only a non-empty string `answer` is required of the answer
  file (`seq`/`ts`/`responder` are optional extras); a malformed or partial
  file is logged and re-read each tick, never silently swallowed.
  `"answer": "stop"` behaves exactly like typing `stop`.
- A `stop.flag` file in the dir stops the run gracefully at the next
  session boundary (logged, exit code 0). While a question is pending it
  aborts the wait like a `stop` answer (nonzero exit). The orchestrator
  never deletes the flag — use a fresh run dir per run. Numbering continues
  after any stale `NNN-*` files in a reused dir; they are never overwritten
  or consumed.
- Keep the dir OUTSIDE the repo working tree (an in-repo dir would dirty
  the tree and fail post-checks; startup warns). The banner still goes to
  the run log in both modes, and `human answered:` is logged identically.

### 5.1 Request event (agent tried to ask interactively)

The conduct annex forbids inline questions; if an agent still emits a
`request` (awaiting input/approval), the orchestrator cancels the run and
asks you. Your answer is sent into the same conversation with an instruction
to continue headless. This is a backstop — reaching it at all means the
agent ignored the automation rules.

Marked discussion turns ask that same paused conversation for clarification
without letting it continue work.

### 5.2 Run errored mid-flight

The run started, then failed (SDK/infra error). You're asked for an
instruction; it is sent into the same conversation as a retry prompt.
Startup failures (agent never ran) are different: those exit the
orchestrator immediately with the error.

The errored conversation remains available for marked clarification rounds
before the retry instruction.

### 5.3 Post-checks still failing after 3 followups

The agent couldn't (or wouldn't) satisfy clean-tree / session-log / status
after 3 fix round-trips. You're shown the violation list; your answer is
forwarded verbatim as `[orchestrator] Human instruction: …` and the
followup counter resets. Useful answers: a concrete fix instruction, or
`stop` and fix by hand.

Marked turns discuss the violations with the same live session first.

### 5.4 Blocked task (`status: blocked`)

The agent hit a Confirm-tier change, load-bearing uncertainty, or a
disputed finding, and blocked per the conduct annex. You're shown
`blockers:` plus the `Open` section of the latest log entry. Your answer is
sent via `Agent.resume` into the ORIGINAL conversation (full context
preserved), with instructions to restore the pre-blocked status (the left
side of `→ blocked` in its entry heading), clear `blockers`, and continue.
The resume uses the blocked session's own role — any session may block per
the transition table (e.g. a reviewer escalating), so a blocked reviewer
resumes as review and is post-checked against the review transitions for
the status it entered with.

A marked answer resumes the original conversation for a read-only
clarification turn only. Its reply becomes a new `blocked` question; the task
file, status, session log, and working tree must remain untouched. A later
plain answer is then sent through the normal unblock prompt above. On the
plain-answer common path, the session is still resumed only after the answer,
as before.

**Caveat**: this works when the configured backend can resume the id in
`claimed-by` (including cc-codex sessions recorded in `sessions.json`). What
is known before asking is checked before asking: an empty `claimed-by` (every
backend), or a `sessions.json` record this run cannot honor (unknown tool, or a
cross-agent record without its launch pair). Then nothing is asked: the
banner context, `blockers:`, and the manual-unblock guidance are logged and
the run exits 4 (§2, Exit codes). The same holds for a blocked split. No
backend resumes an empty id: each raises instead of opening a new
conversation that would hold only your answer (Codex previously did exactly
that), and a Codex continuation whose thread id was never captured raises
too. What is only known by trying still fails after the answer: a foreign id
the Cursor SDK rejects exits 1 with the same guidance, while an unrecorded id
the role's CLI cannot reopen comes back as a failed run and the blocked
question is asked again (answer `stop`). Unblock manually first (answer the
blocker in that tool, or edit the task file), then restart the orchestrator.

On `cc-codex` the record also decides the resume model/effort whenever the
run now selects the *other* agent for that role: the recorded CLI is the only
one that can reopen the thread, and this run's role pair names a model it
does not have and an effort from the other axis. Such a session resumes on
the pair it was launched with (logged as a NOTE); the role pair is used only
while the role's agent agrees with the record. A pre-existing record from
before launch pairs were kept has no usable pair for the other agent, so that
one resume is refused with both ways out: rerun with `--<role>-agent <the
recorded tool>`, or continue that session manually in it.

### 5.5 Convergence budget exhausted / dispute

After a `changes-requested` review, the orchestrator counts
changes-requested entries sharing the same `Group:` anchor. If the count
exceeds `GROUP_BUDGET` (2), you're shown the latest findings and asked for a
**binding ruling**. The ruling is injected into the NEXT dev prompt as
`HUMAN RULING (binding for this session): …`. (A final-gate rejection
keeping `final_review` is the NORMAL handback per the transition table —
not an escalation signal.)

**Unresolved disputes skip the budget**: when a dev session disputed a
finding and the re-review still holds it valid, the reviewer writes a
`Dispute-unresolved: …` line in its entry (per the review contract);
the orchestrator pauses on that marker immediately — a two-sided
disagreement is escalated on round 1, not looped until the budget runs
out. Same banner mechanics (`DISPUTE UNRESOLVED`), same binding-ruling
injection.

Marked clarification turns resume the reviewer session that produced the
budget exhaustion or unresolved-dispute entry. The eventual plain answer —
not the discussion text — is the binding ruling injected into the next dev
session.

**Caveat**: the pending ruling lives in memory only. If you `stop` here and
restart later, the next dev session dispatches WITHOUT re-asking; the
budget re-escalates only after the next failed review. If that matters,
keep the ruling in your answer to the next escalation, or note it in the
task file yourself before restarting.

### 5.6 final_review stall

Everything is reviewed, status sits at `final_review`, and the latest
review did NOT conclude with `changes-requested` (which would dispatch dev
remediation) — i.e. the last review died without a verdict-driven handback.
A dumb scheduler doesn't loop on this: you're asked for a ruling, which is
appended to a fresh review session's prompt.

When the latest review entry identifies a resumable reviewer session, marked
answers may clarify with that session first. If no such session exists, a
marker gets the standard discussion-not-available re-ask.

### 5.7 Close-out incomplete

After `completed`, the review agent is resumed to run `/ai-sync-v2`
(absorb + archive). The orchestrator verifies: task file gone from
`.ai-tasks/`, archive copy exists, index row removed, no active task still
lists an archived task id in `blockers`, no `blocked` task has empty blockers,
the close-out response includes `Remaining-task audit: ...`, and the tree is
clean. After up to three followups or a failed session, an incomplete
close-out stays on the original run. The question offers `retry-closeout`
once for a fresh review session limited to unfinished close-out work.
For manual completion reply `done`. If the report is missing, include
the skill's remaining-task audit on the next line. Report the active count
and list each remaining task ID exactly once under updated or unchanged.
Separate IDs with commas and use none for an empty list. Both paths recheck
the archive, index, remaining tasks, audit and clean tree before returning.

cc-codex usually never reaches this path: a final-gate pass trips the
review session's own Stop hook, which forces `/ai-sync-v2` INSIDE that
session (verified live 2026-07-04, incl. correct admission rejection of
non-absorbable content). The orchestrator recognizes the already-archived
task — it skips post-checks for that session, verifies archive/index/tree plus
remaining-task reconciliation evidence/invariants, logs `close-out done
(performed in-session by the native hook chain)`, and exits. The same
recognition covers a RESUMED blocked reviewer that
concludes pass → completed (handle_blocked; verified live 2026-07-04 —
previously a crash). §5.7 remains the cursor-backend path and the
backstop.

The normal close-out path keeps its review session live while asking, and the
native-close-out verifier resumes the responsible reviewer when its id is
known, so both support marked clarification rounds. A verifier with no known
session uses the standard no-session re-ask.

### 5.8 Plan confirmation (`--plan-gate`)

With the flag on, every formal dev advancement session is preceded by a
separate **read-only shadow planning session** under the plan contract
(`.ai-protocol/protocols/plan.md` — read-only bounds, the six report
headings, and the revision shapes live there). Remediation sessions after a
`changes-requested` review skip this gate because the review findings already
define the repair plan.

The loop revolves around that reply as a **plan-report artifact**: everything
from the `## Goal / Acceptance` line to the end of the reply is captured as
plan-report rev 1. Each further round has exactly three possible outcomes:

- **Revised** — the session restates the COMPLETE report (optionally a short
  change summary first, then `## Goal / Acceptance` onward, unchanged sections
  kept verbatim). The restated report replaces the current one wholesale and
  the banner shows it as the next rev. Any new fact, constraint, or decision
  the discussion produced must be folded into the report, because only the
  report is ever delivered.
- **Unchanged** — a purely clarifying answer ends with the exact line
  `PLAN-REPORT: unchanged`. The banner shows the answer plus a pointer
  (“still rev N from round M”) instead of re-attaching the report.
- **Neither shape** (warn-and-keep) — the banner shows the reply with a
  WARNING that the current rev is kept and is what `confirm` delivers. (A
  first reply carrying no `## Goal / Acceptance` heading at all is adopted
  wholesale as rev 1, with a warning — there is nothing older to keep.)

Banners are capped at 12,000 characters; every round's full reply — and, on
confirmation, the delivered report — goes to the orchestrator log in full.
Reply with `confirm` to authorize implementation of the CURRENT plan-report.
Confirmation requires a standalone recognized approval word (matched after
trimming whitespace and ignoring case); an approval word with any additional
text is not confirmation. Any other answer is treated as feedback and sent
back into the SAME planning session.
This repeats until you confirm or type `stop`. Once confirmed, the
orchestrator closes the planning session, starts a fresh formal dev session,
and injects only the approved plan-report and the human ruling into the formal
dev prompt — never the last turn's raw text, never conversation history. That
formal session then runs the normal entry checklist, owns the real session id,
and ends with the normal single session-log entry. If a planning turn dirties
the tree anyway, the banner warns you (consider `stop`).

If the orchestrator dies between plan and confirmation, nothing was
persisted — a restart simply proposes a fresh plan (stateless turn
detection sees an ordinary dev turn).

Without the flag, dev sessions start implementing immediately (the §7
authority tiers still escalate Confirm-tier changes via the ordinary
blocked path). The gate catches direction errors; the tiers catch
change-level risk — they are complementary.

## 6. Attaching to an in-flight task

Fully supported — turn detection is stateless (§3). The attach table
(task state → first action) and the session-mode taxonomy live in
`.ai-protocol/workflow/rolemapping.md`. Machine-side specifics: a task left
`blocked` by a manual session whose id the configured backend cannot resume
exits with guidance instead of resuming — before any question when that is
known up front (exit 4), after the answer otherwise (§5.4 caveat); a task
whose `blockers` name an active task exits 3 without a session (§3);
`completed` attaches straight to close-out with a fresh review-model session;
group budgets are continuous across attach (counting re-scans ALL review
entries in the file, including pre-orchestrator ones).

## 7. Logs and monitoring

- Per-run log: `logs/<utc-ts>-<task-id>.log` — state lines, session
  start/end, post-check violations, convergence counts, human answers, and
  the assistant text of every run (`--- <agent-id> ---` blocks).
- The terminal shows status-level lines only (session start/end, violations,
  escalations). The log file additionally carries a **live event stream** —
  `tail -f` it to watch liveness:
  - `[tool] <name> <args…>` — each tool call as it starts (`[tool-error]`
    on failure; completions are not logged);
  - `[gen] text +234 chars, thinking +4.1k chars (28 events / 30s)` —
    high-rate text/thinking char events aggregate into one line per 30s
    window (`GEN_WINDOW`); the window flushes early BEFORE any immediate
    line ([tool]/[status]/…, so the file reads in stream order) and at run
    end. Full assistant text still lands in the `--- <agent-id> ---`
    transcript block after the run;
  - `[thinking] <n>s` — duration-carrying thinking blocks (per-block, low
    rate) stay immediate; codex reasoning items log as `[thinking] block`;
    claude's `system/thinking_tokens` events (one per ~1.5s of thinking,
    237 observed in one session) collapse to ONE `[status] thinking_tokens
    (burst …)` line per burst — any other event ends the burst;
  - `[status] …` — SDK status events;
  - `[heartbeat] still running: <n>s since last stream event` — written
    after every 30s of stream silence (`HEARTBEAT_SILENCE`). Events flowing
    = working; heartbeats accumulating for many minutes = likely hung (or a
    very long generation — judge by the last `[tool]`/`[gen]` line).
- The task file itself is the ground truth for progress.

## 8. Testing / maintenance

- `test_loop_mock.py` — offline mock-loop tests (no network, temp repo),
  56 scenarios: loop mechanics (review dispatch, followups, budgets,
  blocked resume — dev and review roles, foreign-sid guidance exit,
  unreopenable claims ending with exit 4 on every backend, dependency wait
  ending with exit 3 and dispatching once the blocker is removed,
  close-out plain / native / native-incomplete / native-on-blocked-resume,
  final_review stall), prompt instantiation, context-budget wrap-ups (both
  session kinds), event-stream logging, CLI argv shapes + sessions.json
  resume routing (both cross-agent directions, on efforts disjoint across
  the two axes), the `--control-dir` file channel (question/answer
  files, malformed/stale handling, stop.flag, same-kind escalation
  discussion rounds, no-session marker rejection, and unchanged plan-gate
  feedback semantics), prompt-template startup validation, and launch-option
  catalog publication (operator-extended model ids, malformed catalog
  tables refused). Run after ANY orchestrator change:
  `.venv/bin/python test_loop_mock.py` (needs to run outside a sandbox; it
  shells out to git).
- `smoke_hooks.py` — one-off empirical checks of hook behavior under the
  SDK (kept for reference).
- Hooks: both `.cursor/hooks/*.sh` no-op when `AI_ORCH=1` (exported by the
  orchestrator; SDK sessions inherit it). Interactive sessions are
  unaffected.

## 9. Known limitations

- Without `--control-dir`, escalation is stdin-only: no tty → EOF-crash at
  the first prompt (`--control-dir` IS the file-based answer drop, §5).
- Pending ruling not persisted across restarts (§5.5 caveat).
- Blocked-by-foreign-session exits with guidance instead of resuming
  (§5.4 caveat; only empty and unhonorable recorded claims are refused
  before the question); on `cc-codex`, resume routing relies on
  `logs/sessions.json` — a sid missing there falls back to
  role→configured-tool guessing with a logged warning, and a sid recorded
  under the agent this run did NOT select for that role resumes on its own
  recorded model/effort (refused outright when the record predates them).
- Single task per run; no multi-task queue.
- Codex TUI hook firing is unverified (`codex exec` verified; also
  irrelevant to the `cursor` backend — SDK sessions bypass hooks).
- VERIFIED live 2026-07-04 (drill fixtures): CC SessionStart + Stop hooks
  fire under `-p` and decide correctly against an active task; codex
  SessionStart + Stop hooks fire under `codex exec` (incl. the
  status=completed → ai-sync block, and re-injection with `source=resume`
  on `codex exec resume`); `claude --resume` (blocked dev session answered
  → same conversation continues, single transcript file); `codex exec
  resume` (blocked final-gate reviewer answered → same thread concludes).
  NOTE: codex 0.142.5 REJECTS `-s` on the `exec resume` subcommand
  ("unexpected argument") — the resume argv carries the sandbox as
  `-c sandbox_mode=…` instead and pins the role model with `-m` on every resume.
  No `request`-event equivalent exists for CLIs (an agent waiting for
  input would look like a hang — watch the heartbeat).
- codex `--json` emits no reasoning items at any effort (observability gap
  — `[thinking] block` lines never appear for codex; same class as the CC
  thinking-block skip).
- cc-codex JSONL schemas are version-sensitive (parsers written against
  claude 2.1.196 / codex 0.142.5; unknown events degrade to `[status]` /
  `[raw]` log lines, never crash).
