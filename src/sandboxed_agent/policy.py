"""Deterministic rules the host applies before an action runs and before a patch is accepted."""

from __future__ import annotations

import posixpath
import re
import time
from dataclasses import dataclass, field


class PolicyError(Exception):
    """An action the harness refuses. The message is returned to the model."""


def normalize_path(path: str) -> str:
    """Return a clean repo-relative POSIX path or raise PolicyError."""
    raw = path.replace("\\", "/").strip()
    if not raw or raw.startswith("/") or re.match(r"^[A-Za-z]:", raw):
        raise PolicyError(f"path must be relative to the repository root: {path!r}")
    clean = posixpath.normpath(raw)
    if clean == ".." or clean.startswith("../"):
        raise PolicyError(f"path escapes the repository: {path!r}")
    if clean == ".git" or clean.startswith(".git/"):
        raise PolicyError("the .git directory is managed by the harness")
    return clean


def is_protected(path: str, protected: list[str]) -> bool:
    for rule in protected:
        rule = rule.rstrip("/")
        if path == rule or path.startswith(rule + "/"):
            return True
    return False


def check_writable(path: str, protected: list[str]) -> str:
    clean = normalize_path(path)
    if clean == ".":
        raise PolicyError("cannot write to the repository root")
    if is_protected(clean, protected):
        raise PolicyError(f"{clean} is protected by the task and cannot be changed")
    return clean


_DIFF_HEADER = re.compile(r"^diff --git a/(.+?) b/(.+)$")


def patch_files(patch: str) -> list[str]:
    """List every path a git patch touches, from its headers. Parsing text never executes anything."""
    files: set[str] = set()
    for line in patch.splitlines():
        match = _DIFF_HEADER.match(line)
        if match:
            files.update(match.groups())
    return sorted(files)


def check_patch(patch: str, protected: list[str]) -> list[str]:
    """Return policy violations in a patch; an empty list means it may be verified."""
    if not patch.strip():
        return ["the patch is empty: no files were changed"]
    problems: list[str] = []
    for path in patch_files(patch):
        try:
            clean = normalize_path(path)
        except PolicyError as exc:
            problems.append(str(exc))
            continue
        if is_protected(clean, protected):
            problems.append(f"patch changes protected path {clean}")
    if "GIT binary patch" in patch:
        problems.append("binary changes are not accepted")
    return problems


@dataclass
class Budget:
    max_steps: int
    max_seconds: float
    started: float = field(default_factory=time.monotonic)
    steps: int = 0

    @property
    def deadline(self) -> float:
        return self.started + self.max_seconds

    def remaining_seconds(self) -> float:
        return self.deadline - time.monotonic()

    def take_step(self) -> str | None:
        """Count one action. Return a stop reason when a limit is reached."""
        if self.remaining_seconds() <= 0:
            return "time_limit"
        if self.steps >= self.max_steps:
            return "step_limit"
        self.steps += 1
        return None
