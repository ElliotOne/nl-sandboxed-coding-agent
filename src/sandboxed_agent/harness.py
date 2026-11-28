"""The harness: the host-side policy gate between a model's proposed action and the sandbox."""

from __future__ import annotations

from dataclasses import asdict, dataclass
from typing import Callable

from pydantic import ValidationError

from .actions import (
    Action,
    Finish,
    ListFiles,
    ReadFile,
    ReplaceInFile,
    RunCommand,
    Search,
    WriteFile,
    parse_action,
)
from .config import AppConfig, Task
from .evidence import RunRecorder
from .policy import Budget, PolicyError, check_patch, check_writable, normalize_path
from .sandbox import SandboxError, Workspace
from .verifier import VerifyReport

Verifier = Callable[[str, int], VerifyReport]


@dataclass
class Outcome:
    status: str  # accepted | rejected | stopped | error
    reason: str
    steps: int
    finish_attempts: int

    def to_dict(self) -> dict:
        return asdict(self)


class Harness:
    """Owns budgets, path rules, action execution, and the accept/reject decision."""

    def __init__(
        self,
        cfg: AppConfig,
        task: Task,
        workspace: Workspace,
        verifier: Verifier,
        recorder: RunRecorder,
        budget: Budget | None = None,
    ) -> None:
        self.cfg = cfg
        self.task = task
        self.workspace = workspace
        self.verifier = verifier
        self.recorder = recorder
        self.budget = budget or Budget(cfg.budgets.max_steps, cfg.budgets.max_seconds)
        self.finish_attempts = 0
        self.outcome: Outcome | None = None

    @property
    def finished(self) -> bool:
        return self.outcome is not None

    def end(self, status: str, reason: str) -> Outcome:
        if self.outcome is None:
            self.outcome = Outcome(status, reason, self.budget.steps, self.finish_attempts)
            self.recorder.trace({"event": "end", **self.outcome.to_dict()})
        return self.outcome

    # -- entry points ----------------------------------------------------------------------

    def execute_raw(self, data: dict) -> str:
        """Validate untrusted action data (a scripted step or a model tool call) and execute it."""
        try:
            action = parse_action(data)
        except ValidationError as exc:
            if self.finished:
                return "The run has ended."
            stop = self.budget.take_step()
            if stop:
                self.end("stopped", stop)
                return f"Run stopped: {stop}."
            message = f"Invalid action: {exc.errors()[0]['msg']}"
            self.recorder.trace({"event": "action", "step": self.budget.steps, "status": "invalid",
                                 "action": data, "observation": message})
            return message
        return self.execute(action)

    def execute(self, action: Action) -> str:
        if self.finished:
            return "The run has ended."
        stop = self.budget.take_step()
        if stop:
            self.end("stopped", stop)
            return f"Run stopped: {stop}."
        status = "ok"
        try:
            observation = self._dispatch(action)
        except PolicyError as exc:
            status, observation = "blocked", f"Blocked by harness policy: {exc}"
        except SandboxError as exc:
            status, observation = "error", f"Sandbox error: {exc}"
        self.recorder.trace({
            "event": "action",
            "step": self.budget.steps,
            "status": status,
            "action": action.model_dump(),
            "observation": observation,
        })
        return observation

    # -- actions ---------------------------------------------------------------------------

    def _dispatch(self, action: Action) -> str:
        cap = self.cfg.budgets.max_output_bytes
        if isinstance(action, ListFiles):
            path = normalize_path(action.path)
            result = self.workspace.run(
                ["bash", "-c", "find \"$0\" -type f -not -path '*/.git/*' | sort | head -n 300", path], 30, cap
            )
            return result.output or "(no files)"
        if isinstance(action, ReadFile):
            path = normalize_path(action.path)
            lines = self.workspace.read_text(path, self.cfg.sandbox.max_file_bytes).splitlines()
            end = action.end_line or len(lines)
            selected = lines[action.start_line - 1 : end]
            numbered = "\n".join(f"{n:>5}  {text}" for n, text in enumerate(selected, start=action.start_line))
            return (numbered or "(empty)")[:cap]
        if isinstance(action, Search):
            path = normalize_path(action.path)
            result = self.workspace.run(
                ["rg", "-n", "--no-heading", "--max-count", "20", "-e", action.pattern, "--", path], 30, cap
            )
            return result.output if result.exit_code == 0 else "(no matches)"
        if isinstance(action, WriteFile):
            path = check_writable(action.path, self.task.protected_paths)
            if len(action.content.encode()) > self.cfg.sandbox.max_file_bytes:
                raise PolicyError("file content is too large")
            self.workspace.write_text(path, action.content)
            return f"wrote {path}"
        if isinstance(action, ReplaceInFile):
            path = check_writable(action.path, self.task.protected_paths)
            text = self.workspace.read_text(path, self.cfg.sandbox.max_file_bytes)
            count = text.count(action.old)
            if count != 1:
                raise PolicyError(f"old text must occur exactly once in {path}; found {count}")
            self.workspace.write_text(path, text.replace(action.old, action.new, 1))
            return f"edited {path}"
        if isinstance(action, RunCommand):
            timeout = int(min(self.cfg.budgets.command_timeout_seconds, max(1, self.budget.remaining_seconds())))
            return self.workspace.shell(action.command, timeout, cap).render()
        if isinstance(action, Finish):
            return self._finish(action.summary)
        raise PolicyError(f"unsupported action {action!r}")

    def _finish(self, summary: str) -> str:
        self.finish_attempts += 1
        attempt = self.finish_attempts
        patch = self.workspace.diff()
        self.recorder.write_text(f"patch-attempt-{attempt}.diff", patch)
        problems = check_patch(patch, self.task.protected_paths)
        if problems:
            report = VerifyReport(False, "policy_rejected", output="\n".join(problems))
        else:
            report = self.verifier(patch, attempt)
        self.recorder.write_json(f"verify-attempt-{attempt}.json", {"summary": summary, **report.to_dict()})
        if report.passed:
            self.recorder.write_text("patch.diff", patch)
            self.end("accepted", report.reason)
            return "Accepted. The verifier passed with the original tests. The run is complete."
        if attempt >= self.cfg.budgets.max_finish_attempts:
            self.end("rejected", report.reason)
            return f"Rejected after {attempt} attempts.\n{report.render()}"
        return (
            f"Not accepted (attempt {attempt} of {self.cfg.budgets.max_finish_attempts}). "
            f"Fix the problem and call finish again.\n{report.render()}"
        )
