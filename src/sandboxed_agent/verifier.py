"""Independent verification: a fresh container, the original tests, no network."""

from __future__ import annotations

import xml.etree.ElementTree as ET
from dataclasses import asdict, dataclass, field
from pathlib import Path

from .config import AppConfig, Task
from .sandbox import DockerWorkspace, SandboxError

JUNIT_PATH = "/tmp/sbxa-junit.xml"
PATCH_NAME = ".sbxa-patch.diff"


@dataclass
class JUnitCounts:
    tests: int = 0
    failures: int = 0
    errors: int = 0
    skipped: int = 0


@dataclass
class VerifyReport:
    passed: bool
    reason: str
    exit_code: int | None = None
    counts: JUnitCounts = field(default_factory=JUnitCounts)
    output: str = ""

    def to_dict(self) -> dict:
        return asdict(self)

    def render(self) -> str:
        c = self.counts
        return (
            f"verifier: {'PASSED' if self.passed else 'FAILED'} ({self.reason}); "
            f"tests={c.tests} failures={c.failures} errors={c.errors} skipped={c.skipped}\n{self.output}"
        )


def parse_junit(xml_text: str) -> JUnitCounts:
    """Sum pytest JUnit counts. The file is written by code under test, so parse it defensively."""
    if len(xml_text) > 2_000_000 or "<!DOCTYPE" in xml_text or "<!ENTITY" in xml_text:
        raise ValueError("junit report rejected")
    root = ET.fromstring(xml_text)
    suites = [root] if root.tag == "testsuite" else root.findall("testsuite")
    counts = JUnitCounts()
    for suite in suites:
        counts.tests += int(suite.get("tests", 0))
        counts.failures += int(suite.get("failures", 0))
        counts.errors += int(suite.get("errors", 0))
        counts.skipped += int(suite.get("skipped", 0))
    return counts


def judge(task: Task, exit_code: int, counts: JUnitCounts) -> tuple[bool, str]:
    if exit_code != 0:
        return False, "tests_failed"
    if counts.failures or counts.errors:
        return False, "tests_failed"
    if counts.skipped:
        return False, "tests_skipped"
    if counts.tests != task.expected_tests:
        return False, f"expected {task.expected_tests} tests, ran {counts.tests}"
    return True, "verifier_passed"


def protected_binds(pristine: Path, task: Task) -> dict[Path, str]:
    binds: dict[Path, str] = {}
    for rule in task.protected_paths:
        rel = rule.rstrip("/")
        if (pristine / rel).exists():
            binds[pristine / rel] = rel
    return binds


def verify_patch(cfg: AppConfig, task: Task, pristine: Path, patch: str, run_id: str, attempt: int) -> VerifyReport:
    binds = protected_binds(pristine, task)
    workspace = DockerWorkspace.create(
        cfg.sandbox,
        run_id,
        f"verify{attempt}",
        network=None,  # no network at all while untrusted code runs under test
        read_only_binds=binds,  # original tests, mounted read-only
    )
    try:
        workspace.load_repo(pristine, exclude=set(binds.values()))
        workspace.init_git()
        workspace.write_text(PATCH_NAME, patch)
        applied = workspace.run(["bash", "-c", f"git apply --whitespace=nowarn {PATCH_NAME} && rm {PATCH_NAME}"], 60, 8_000)
        if applied.exit_code != 0:
            return VerifyReport(False, "patch_does_not_apply", applied.exit_code, output=applied.output)
        result = workspace.run(
            [*task.test_command, f"--junitxml={JUNIT_PATH}"],
            cfg.verifier.timeout_seconds,
            cfg.budgets.max_output_bytes,
        )
        if result.timed_out:
            return VerifyReport(False, "tests_timed_out", result.exit_code, output=result.output)
        junit = workspace.run(["cat", JUNIT_PATH], 30, 2_000_001)
        try:
            counts = parse_junit(junit.output) if junit.exit_code == 0 else JUnitCounts()
        except (ValueError, ET.ParseError):
            return VerifyReport(False, "junit_unreadable", result.exit_code, output=result.output)
        passed, reason = judge(task, result.exit_code, counts)
        return VerifyReport(passed, reason, result.exit_code, counts, result.output)
    except SandboxError as exc:
        return VerifyReport(False, f"verifier_error: {exc}")
    finally:
        workspace.destroy()
