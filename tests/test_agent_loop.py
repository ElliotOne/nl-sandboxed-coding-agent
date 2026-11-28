"""Drive the real Agent Framework tool loop with a fake model, so the glue is tested without Foundry."""

from __future__ import annotations

from pathlib import Path

import pytest
from agent_framework import BaseChatClient, ChatResponse, Content, FunctionInvocationLayer, Message

import sandboxed_agent.agent as agent_module
from sandboxed_agent.agent import FoundryDriver
from sandboxed_agent.config import FoundryConfig

from test_harness import make_harness


class ScriptedModel(FunctionInvocationLayer, BaseChatClient):
    """Returns one tool call per request from a fixed list, then plain text."""

    def __init__(self, calls: list[tuple[str, dict]], **kwargs) -> None:
        super().__init__(**kwargs)
        self.calls = list(calls)
        self.requests = 0

    async def _get(self) -> ChatResponse:
        self.requests += 1
        if not self.calls:
            return ChatResponse(messages=[Message(role="assistant", contents=[Content.from_text("I am done.")])])
        name, args = self.calls.pop(0)
        call = Content.from_function_call(f"call-{self.requests}", name, arguments=args)
        return ChatResponse(messages=[Message(role="assistant", contents=[call])])

    def _inner_get_response(self, *, messages, stream, options, **kwargs):
        return self._get()


def run_with_model(tmp_path: Path, monkeypatch: pytest.MonkeyPatch, calls, verdicts=None, **budgets):
    harness, workspace = make_harness(tmp_path, verdicts, **budgets)
    model = ScriptedModel(calls, function_invocation_configuration={"max_iterations": 50})
    monkeypatch.setattr(agent_module, "build_chat_client", lambda cfg, limit=40: model)
    info = FoundryDriver(FoundryConfig(), harness.budget.max_steps, 60).run(harness, "fix the ticket")
    return harness, workspace, model, info


def test_loop_ends_when_finish_is_accepted(tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> None:
    calls = [
        ("read_file", {"path": "src/a.py"}),
        ("replace_in_file", {"path": "src/a.py", "old": "x = 1", "new": "x = 2"}),
        ("finish", {"summary": "changed x"}),
        ("run_command", {"command": "echo after finish"}),  # must never run
    ]
    harness, workspace, model, _ = run_with_model(tmp_path, monkeypatch, calls)
    assert harness.outcome.status == "accepted"
    assert workspace.files["src/a.py"] == "x = 2\n"
    assert workspace.commands == []
    assert [e["action"]["op"] for e in harness.recorder.read_trace() if e["event"] == "action"] == [
        "read_file", "replace_in_file", "finish"]


def test_blocked_action_is_returned_to_the_model_and_loop_continues(tmp_path, monkeypatch) -> None:
    calls = [("write_file", {"path": "tests/t.py", "content": "x"}), ("finish", {"summary": "s"})]
    harness, _, _, _ = run_with_model(tmp_path, monkeypatch, calls)
    statuses = [e["status"] for e in harness.recorder.read_trace() if e["event"] == "action"]
    assert statuses == ["blocked", "ok"] and harness.outcome.status == "accepted"


def test_model_that_stops_without_finish_is_recorded(tmp_path, monkeypatch) -> None:
    harness, _, _, _ = run_with_model(tmp_path, monkeypatch, [("list_files", {"path": "."})])
    assert harness.outcome.reason == "model_ended_without_finish"


def test_step_budget_ends_the_framework_loop(tmp_path, monkeypatch) -> None:
    calls = [("list_files", {"path": "."})] * 20
    harness, _, model, _ = run_with_model(tmp_path, monkeypatch, calls, max_steps=3)
    assert harness.outcome.reason == "step_limit"
    assert model.requests <= 5  # the loop stopped instead of draining all 20 calls
