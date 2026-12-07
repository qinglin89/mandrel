"""Session-end reconciliation and close-out each audit every active task file.
The session-start hooks warn when that set has outgrown one session's audit:
above either threshold they add one summary line plus a warning, below both
they add nothing, and in no case do they block or drop the rest of the
session context. The check is written out three times — once per tool — so
the copies must stay identical."""

from __future__ import annotations

import json
import os
import re
import shutil
import subprocess
from pathlib import Path

import pytest

REPO_ROOT = Path(__file__).resolve().parents[1]
CLAUDE_HOOK = REPO_ROOT / "canonical" / "claude" / "hooks" / "session-start-housekeeping-check.sh"
CURSOR_HOOK = REPO_ROOT / "canonical" / "cursor" / "hooks" / "session-start.sh"
CODEX_HOOK = REPO_ROOT / "canonical" / "codex" / "hooks" / "session-start.sh"
HOOKS = (CLAUDE_HOOK, CURSOR_HOOK, CODEX_HOOK)

FUNCTION = re.compile(r"^active_tasks_warning\(\) \{\n.*?^\}\n", re.DOTALL | re.MULTILINE)
WARNING = "ACTIVE TASK SET WARNING"
NEEDS_JQ = pytest.mark.skipif(
    shutil.which("jq") is None,
    reason="the cursor and codex session-start hooks emit context only through jq",
)


def function_text(hook: Path) -> str:
    match = FUNCTION.search(hook.read_text(encoding="utf-8"))
    assert match, f"{hook.name} defines no active_tasks_warning function"
    return match.group(0)


def bash_interpreters() -> list[str]:
    """Every distinct bash on this machine a hook may run under: the PATH one
    (`#!/usr/bin/env bash`) and macOS's /bin/bash 3.2."""
    found: dict[str, str] = {}
    for candidate in (shutil.which("bash"), "/bin/bash"):
        if candidate and Path(candidate).exists():
            found.setdefault(os.path.realpath(candidate), candidate)
    return list(found.values())


def clean_env(home: Path, **extra: str) -> dict[str, str]:
    """The caller's environment minus anything that would steer a hook: Git
    location variables (set when the gate runs from a Git hook), the
    orchestrator guard, and the thresholds themselves."""
    env = {
        key: value
        for key, value in os.environ.items()
        if not key.startswith("GIT_")
        and key not in {"AI_ORCH", "AI_TASKS_WARN_FILES", "AI_TASKS_WARN_KB", "CLAUDE_PROJECT_DIR", "CURSOR_PROJECT_DIR"}
    }
    env["HOME"] = str(home)
    env.update(extra)
    return env


def write_tasks(root: Path, count: int, size: int = 100) -> None:
    tasks = root / ".ai-tasks"
    tasks.mkdir(parents=True, exist_ok=True)
    for i in range(count):
        (tasks / f"2026-01-{i + 1:02d}-task-{i}.md").write_text("x" * size, encoding="utf-8")


def run_function(root: Path, bash: str = "bash", **env: str) -> subprocess.CompletedProcess[str]:
    script = function_text(CLAUDE_HOOK) + "active_tasks_warning\n"
    return subprocess.run(
        [bash, "-c", "set -euo pipefail\n" + script],
        cwd=root,
        env=clean_env(root / "home", **env),
        capture_output=True,
        text=True,
        check=False,
    )


def test_every_hook_carries_the_same_check() -> None:
    reference = function_text(CLAUDE_HOOK)
    for hook in (CURSOR_HOOK, CODEX_HOOK):
        assert function_text(hook) == reference, f"{hook.parent.parent.name} copy of active_tasks_warning drifted"
        assert '"$(active_tasks_warning || true)"' in hook.read_text(encoding="utf-8")


@pytest.mark.parametrize("bash", bash_interpreters())
@pytest.mark.parametrize(
    ("count", "size", "env", "expected"),
    [
        pytest.param(15, 100, {}, None, id="at-file-threshold"),
        pytest.param(16, 100, {}, "16 active task file(s), 2 KB", id="over-file-threshold"),
        pytest.param(2, 100 * 1024, {}, None, id="at-size-threshold"),
        pytest.param(2, 100 * 1024 + 1, {}, "2 active task file(s), 201 KB", id="over-size-threshold"),
        pytest.param(3, 100, {"AI_TASKS_WARN_FILES": "2"}, "warning above 2 files or 200 KB", id="file-override"),
        pytest.param(1, 2048, {"AI_TASKS_WARN_KB": "1"}, "warning above 15 files or 1 KB", id="size-override"),
        pytest.param(9, 100, {"AI_TASKS_WARN_FILES": "08"}, "warning above 8 files", id="leading-zero"),
        pytest.param(16, 100, {"AI_TASKS_WARN_FILES": "many", "AI_TASKS_WARN_KB": ""}, "above 15 files or 200 KB", id="invalid-override-uses-defaults"),
        pytest.param(3, 100, {"AI_TASKS_WARN_FILES": "-1"}, None, id="negative-override-uses-defaults"),
    ],
)
def test_warning_appears_above_a_threshold_and_not_below(
    tmp_path: Path, bash: str, count: int, size: int, env: dict[str, str], expected: str | None
) -> None:
    write_tasks(tmp_path, count, size)

    proc = run_function(tmp_path, bash, **env)

    assert proc.returncode == 0, proc.stderr
    if expected is None:
        assert proc.stdout == ""
    else:
        summary = proc.stdout.splitlines()[0]
        assert summary.startswith(f"{WARNING}: .ai-tasks/ holds ")
        assert expected in summary
        assert "nothing is blocked" in proc.stdout


@pytest.mark.parametrize("bash", bash_interpreters())
def test_index_and_archive_are_not_active(tmp_path: Path, bash: str) -> None:
    write_tasks(tmp_path, 3)
    (tmp_path / ".ai-tasks" / "index.md").write_text("x" * 300 * 1024, encoding="utf-8")
    write_tasks(tmp_path / ".ai-tasks" / "archive", 40)

    proc = run_function(tmp_path, bash)

    assert proc.returncode == 0, proc.stderr
    assert proc.stdout == ""


@pytest.mark.parametrize("bash", bash_interpreters())
def test_no_task_directory_is_silent(tmp_path: Path, bash: str) -> None:
    proc = run_function(tmp_path, bash)

    assert proc.returncode == 0, proc.stderr
    assert proc.stdout == ""


def run_hook(hook: Path, root: Path, stdin: str = "") -> subprocess.CompletedProcess[str]:
    return subprocess.run(
        ["bash", str(hook)],
        cwd=root,
        input=stdin,
        env=clean_env(root / "home", CLAUDE_PROJECT_DIR=str(root), CURSOR_PROJECT_DIR=str(root)),
        capture_output=True,
        text=True,
        check=False,
    )


def test_claude_hook_injects_only_above_a_threshold(tmp_path: Path) -> None:
    write_tasks(tmp_path, 3)
    below = run_hook(CLAUDE_HOOK, tmp_path)
    assert below.returncode == 0, below.stderr
    assert below.stdout == "", "the claude hook stays a no-op below both thresholds"

    write_tasks(tmp_path, 16)
    above = run_hook(CLAUDE_HOOK, tmp_path)
    assert above.returncode == 0, above.stderr
    context = json.loads(above.stdout)["hookSpecificOutput"]["additionalContext"]
    assert f"{WARNING}: .ai-tasks/ holds 16 active task file(s)" in context


@NEEDS_JQ
@pytest.mark.parametrize(
    ("hook", "stdin", "context_of"),
    [
        pytest.param(
            CURSOR_HOOK,
            json.dumps({"conversation_id": "c-1"}),
            lambda out: out["additional_context"],
            id="cursor",
        ),
        pytest.param(
            CODEX_HOOK,
            json.dumps({"session_id": "s-1", "source": "startup"}),
            lambda out: out["hookSpecificOutput"]["additionalContext"],
            id="codex",
        ),
    ],
)
def test_injecting_hooks_add_the_warning_without_dropping_context(
    tmp_path: Path, hook: Path, stdin: str, context_of
) -> None:
    subprocess.run(["git", "init", "-q", str(tmp_path)], check=True, env=clean_env(tmp_path / "home"))
    marker = tmp_path / ".ai-protocol" / "protocols" / "conduct.md"
    marker.parent.mkdir(parents=True)
    marker.write_text("# Conduct\n", encoding="utf-8")
    write_tasks(tmp_path, 3)

    below = run_hook(hook, tmp_path, stdin)
    assert below.returncode == 0, below.stderr
    below_context = context_of(json.loads(below.stdout))
    assert "PROJECT PROTOCOL CONTEXT" in below_context
    assert WARNING not in below_context

    write_tasks(tmp_path, 1, 250 * 1024)
    above = run_hook(hook, tmp_path, stdin)
    assert above.returncode == 0, above.stderr
    above_context = context_of(json.loads(above.stdout))
    assert "PROJECT PROTOCOL CONTEXT" in above_context
    assert f"{WARNING}: .ai-tasks/ holds 3 active task file(s), 251 KB" in above_context
