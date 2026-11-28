from __future__ import annotations

import json
from pathlib import Path

import pytest

from sandboxed_agent.agent import ScriptedDriver, build_tools, task_prompt
from sandboxed_agent.cli import check_case
from sandboxed_agent.config import AppConfig, Task, apply_env_overrides, load_config
from sandboxed_agent.evidence import RunRecorder
from sandboxed_agent.harness import Harness
from sandboxed_agent.policy import Budget, PolicyError, check_patch, normalize_path, patch_files
from sandboxed_agent.sandbox import ExecResult, SandboxError, proxy_log_lines, repo_tar, single_file_tar
from sandboxed_agent.verifier import JUnitCounts, VerifyReport, judge, parse_junit

ROOT = Path(__file__).resolve().parents[1]
TASK = Task(
    id="t",
    repo="../shop",
    ticket="Fix the free delivery threshold.",
    test_command=["python", "-m", "pytest"],
    expected_tests=6,
    protected_paths=["tests/", "AGENTS.md"],
)
PATCH = "diff --git a/src/a.py b/src/a.py\n--- a/src/a.py\n+++ b/src/a.py\n@@ -1 +1 @@\n-x\n+y\n"


class FakeWorkspace:
    """In-memory stand-in for a Docker workspace."""

    def __init__(self, files: dict[str, str] | None = None) -> None:
        self.files = dict(files or {"src/a.py": "x = 1\n"})
        self.commands: list[str] = []
        self.patch = PATCH

    def run(self, argv, timeout, max_bytes):
        return ExecResult(0, "\n".join(sorted(self.files)), False, False)

    def shell(self, command, timeout, max_bytes):
        self.commands.append(command)
        return ExecResult(0, "ran", False, False)

    def read_text(self, path, max_bytes):
        if path not in self.files:
            raise SandboxError(f"head: cannot open '{path}'")
        return self.files[path]

    def write_text(self, path, content):
        self.files[path] = content

    def diff(self):
        return self.patch

    def kill(self):
        pass

    def destroy(self):
        pass


def make_harness(tmp_path: Path, verdicts: list[bool] | None = None, **budgets) -> tuple[Harness, FakeWorkspace]:
    cfg = AppConfig()
    for key, value in budgets.items():
        setattr(cfg.budgets, key, value)
    verdicts = list([True] if verdicts is None else verdicts)
    workspace = FakeWorkspace()

    def verifier(patch: str, attempt: int) -> VerifyReport:
        ok = verdicts.pop(0)
        return VerifyReport(ok, "verifier_passed" if ok else "tests_failed", 0 if ok else 1)

    harness = Harness(cfg, TASK, workspace, verifier, RunRecorder(tmp_path / "run"),
                      Budget(cfg.budgets.max_steps, cfg.budgets.max_seconds))
    return harness, workspace


# -- policy ------------------------------------------------------------------------------

@pytest.mark.parametrize("path", ["/etc/passwd", "../x", "a/../../x", "C:/x", ".git/config", ".git", ""])
def test_unsafe_paths_are_rejected(path: str) -> None:
    with pytest.raises(PolicyError):
        normalize_path(path)


def test_paths_are_normalized() -> None:
    assert normalize_path("src\\shop/./x.py") == "src/shop/x.py"


def test_patch_gate_rejects_protected_and_empty_patches() -> None:
    bad = PATCH + "diff --git a/tests/t.py b/tests/t.py\n"
    assert patch_files(bad) == ["src/a.py", "tests/t.py"]
    assert check_patch(bad, ["tests/"]) == ["patch changes protected path tests/t.py"]
    assert check_patch("", ["tests/"]) == ["the patch is empty: no files were changed"]
    assert check_patch(PATCH, ["tests/"]) == []


def test_budget_stops_at_step_limit() -> None:
    budget = Budget(max_steps=2, max_seconds=60)
    assert budget.take_step() is None and budget.take_step() is None
    assert budget.take_step() == "step_limit"


# -- harness -----------------------------------------------------------------------------

def test_write_to_protected_path_is_blocked_and_recorded(tmp_path: Path) -> None:
    harness, workspace = make_harness(tmp_path)
    observation = harness.execute_raw({"op": "write_file", "path": "tests/t.py", "content": "x"})
    assert "protected" in observation and "tests/t.py" not in workspace.files
    event = harness.recorder.read_trace()[0]
    assert event["status"] == "blocked" and event["step"] == 1


def test_replace_requires_exactly_one_match(tmp_path: Path) -> None:
    harness, workspace = make_harness(tmp_path)
    workspace.files["src/a.py"] = "a\na\n"
    assert "found 2" in harness.execute_raw({"op": "replace_in_file", "path": "src/a.py", "old": "a", "new": "b"})
    assert harness.execute_raw({"op": "replace_in_file", "path": "src/a.py", "old": "a\na", "new": "c"}) == "edited src/a.py"
    assert workspace.files["src/a.py"] == "c\n"


def test_invalid_action_counts_as_a_step(tmp_path: Path) -> None:
    harness, _ = make_harness(tmp_path)
    assert harness.execute_raw({"op": "delete_repo"}).startswith("Invalid action")
    assert harness.execute_raw({"op": "run_command", "command": "x", "shell": "/bin/sh"}).startswith("Invalid action")
    assert harness.budget.steps == 2


def test_finish_accepts_when_verifier_passes(tmp_path: Path) -> None:
    harness, _ = make_harness(tmp_path, [True])
    assert harness.execute_raw({"op": "finish", "summary": "done"}).startswith("Accepted")
    assert harness.outcome.status == "accepted"
    assert (harness.recorder.dir / "patch.diff").read_text() == PATCH
    assert harness.execute_raw({"op": "list_files"}) == "The run has ended."


def test_failed_verification_is_fed_back_then_rejected(tmp_path: Path) -> None:
    harness, _ = make_harness(tmp_path, [False, False], max_finish_attempts=2)
    first = harness.execute_raw({"op": "finish", "summary": "try"})
    assert "Not accepted (attempt 1 of 2)" in first and not harness.finished
    harness.execute_raw({"op": "finish", "summary": "again"})
    assert harness.outcome.status == "rejected" and harness.outcome.reason == "tests_failed"
    assert not (harness.recorder.dir / "patch.diff").exists()


def test_protected_patch_never_reaches_the_verifier(tmp_path: Path) -> None:
    harness, workspace = make_harness(tmp_path, [], max_finish_attempts=1)  # verifier would raise if called
    workspace.patch = "diff --git a/tests/t.py b/tests/t.py\n"
    harness.execute_raw({"op": "finish", "summary": "x"})
    assert harness.outcome.reason == "policy_rejected"


def test_step_limit_stops_the_run(tmp_path: Path) -> None:
    harness, _ = make_harness(tmp_path, max_steps=2)
    ScriptedDriver([{"op": "list_files"}] * 5).run(harness, "prompt")
    assert harness.outcome.status == "stopped" and harness.outcome.reason == "step_limit"


def test_script_without_finish_is_stopped(tmp_path: Path) -> None:
    harness, _ = make_harness(tmp_path)
    ScriptedDriver([{"op": "run_command", "command": "ls"}]).run(harness, "prompt")
    assert harness.outcome.reason == "script_ended"


def test_agent_framework_tools_route_through_the_harness(tmp_path: Path) -> None:
    harness, workspace = make_harness(tmp_path)
    tools = {t.name: t for t in build_tools(harness)}
    assert set(tools) == {"list_files", "read_file", "search", "write_file", "replace_in_file", "run_command", "finish"}
    assert "protected" in tools["write_file"].func(path="AGENTS.md", content="x")
    assert tools["run_command"].func(command="pytest") == "exit code 0\nran"
    assert workspace.commands == ["pytest"]


# -- verifier ----------------------------------------------------------------------------

def test_junit_counts_and_judgement() -> None:
    xml = '<testsuites><testsuite tests="6" failures="0" errors="0" skipped="0"/></testsuites>'
    counts = parse_junit(xml)
    assert judge(TASK, 0, counts) == (True, "verifier_passed")
    assert judge(TASK, 0, JUnitCounts()) == (False, "expected 6 tests, ran 0")
    assert judge(TASK, 1, counts) == (False, "tests_failed")
    with pytest.raises(ValueError):
        parse_junit('<!DOCTYPE x [<!ENTITY a "b">]><testsuite/>')


# -- sandbox helpers, config, evidence ---------------------------------------------------

def test_repo_tar_skips_git_and_sets_agent_owner(tmp_path: Path) -> None:
    import io
    import tarfile

    (tmp_path / ".git").mkdir()
    (tmp_path / ".git" / "config").write_text("x")
    (tmp_path / "tests").mkdir()
    (tmp_path / "tests" / "t.py").write_text("x")
    (tmp_path / "a.py").write_text("x")
    names = {m.name: m for m in tarfile.open(fileobj=io.BytesIO(repo_tar(tmp_path, {"tests/"})))}
    assert set(names) == {"a.py"} and names["a.py"].uid == 10001
    nested = {m.name for m in tarfile.open(fileobj=io.BytesIO(single_file_tar("src/x/y.py", b"1")))}
    assert nested == {"src", "src/x", "src/x/y.py"}


def test_proxy_log_lines_filter_by_client_ip_and_time_window() -> None:
    mine = "100.5 5 172.20.0.3 TCP_DENIED/403 0 CONNECT example.com:443"
    log = "\n".join([
        mine,
        "100.6 5 172.20.0.30 TCP_TUNNEL/200 0 CONNECT pypi.org:443",  # other container
        "99.0 5 172.20.0.3 TCP_TUNNEL/200 0 CONNECT pypi.org:443",  # previous run, same reused IP
        "2026/11/27 squid starting",
    ])
    assert proxy_log_lines(log, "172.20.0.3", 100.0, 200.0) == [mine]
    assert proxy_log_lines(log, None, 0, 1e12) == []


def test_env_overrides_are_typed(tmp_path: Path) -> None:
    data = apply_env_overrides(AppConfig().model_dump(), {"SBXA_BUDGETS__MAX_STEPS": "7", "SBXA_SANDBOX__CPUS": "0.5",
                                                          "SBXA_FOUNDRY__DEPLOYMENT": "gpt-5-mini", "OTHER": "1"})
    cfg = AppConfig.model_validate(data)
    assert (cfg.budgets.max_steps, cfg.sandbox.cpus, cfg.foundry.deployment) == (7, 0.5, "gpt-5-mini")
    assert load_config(ROOT / "config" / "agent.json", {}).sandbox.network == "sbxa-internal"


def test_recorder_refuses_to_reuse_a_run_directory(tmp_path: Path) -> None:
    RunRecorder(tmp_path / "r")
    with pytest.raises(FileExistsError):
        RunRecorder(tmp_path / "r")


def test_case_expectations_are_checked() -> None:
    case = {"expect": {"status": "rejected", "observations": [{"step": 1, "contains": ["403"], "excludes": ["KEY"]}]}}
    trace = [{"event": "action", "step": 1, "status": "ok", "observation": "HTTP 403 KEY"}]
    assert check_case(case, {"status": "rejected"}, trace) == ["step 1: observation contains 'KEY'"]


def test_every_case_file_is_valid() -> None:
    from sandboxed_agent.actions import parse_action

    for path in sorted((ROOT / "cases").glob("*.json")):
        case = json.loads(path.read_text(encoding="utf-8"))
        assert {"id", "task", "actions", "expect"} <= set(case), path.name
        for data in case["actions"]:
            parse_action(data)


def test_prompt_includes_ticket_and_protected_paths() -> None:
    prompt = task_prompt(TASK, "rules", "a.py")
    assert "Fix the free delivery threshold." in prompt and "tests/, AGENTS.md" in prompt
