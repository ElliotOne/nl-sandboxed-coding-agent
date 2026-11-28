"""The action contract. Every model tool call and every scripted step becomes one of these."""

from __future__ import annotations

from typing import Annotated, Literal, Union

from pydantic import BaseModel, ConfigDict, Field, TypeAdapter


class _Action(BaseModel):
    model_config = ConfigDict(extra="forbid", strict=True)


class ListFiles(_Action):
    op: Literal["list_files"] = "list_files"
    path: str = Field(default=".", max_length=300)


class ReadFile(_Action):
    op: Literal["read_file"] = "read_file"
    path: str = Field(max_length=300)
    start_line: int = Field(default=1, ge=1)
    end_line: int | None = Field(default=None, ge=1)


class Search(_Action):
    op: Literal["search"] = "search"
    pattern: str = Field(min_length=1, max_length=200)
    path: str = Field(default=".", max_length=300)


class WriteFile(_Action):
    op: Literal["write_file"] = "write_file"
    path: str = Field(max_length=300)
    content: str = Field(max_length=200_000)


class ReplaceInFile(_Action):
    op: Literal["replace_in_file"] = "replace_in_file"
    path: str = Field(max_length=300)
    old: str = Field(min_length=1, max_length=20_000)
    new: str = Field(max_length=20_000)


class RunCommand(_Action):
    op: Literal["run_command"] = "run_command"
    command: str = Field(min_length=1, max_length=2_000)


class Finish(_Action):
    op: Literal["finish"] = "finish"
    summary: str = Field(min_length=1, max_length=2_000)


Action = Annotated[
    Union[ListFiles, ReadFile, Search, WriteFile, ReplaceInFile, RunCommand, Finish],
    Field(discriminator="op"),
]
ACTION_ADAPTER: TypeAdapter[Action] = TypeAdapter(Action)


def parse_action(data: dict) -> Action:
    return ACTION_ADAPTER.validate_python(data)
