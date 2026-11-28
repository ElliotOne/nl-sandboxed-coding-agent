"""Explicit runtime configuration: config/agent.json plus SBXA_ environment overrides."""

from __future__ import annotations

import json
import os
from pathlib import Path
from typing import Literal

from pydantic import BaseModel, ConfigDict, Field, field_validator

ENV_PREFIX = "SBXA_"


class Strict(BaseModel):
    model_config = ConfigDict(extra="forbid")


class FoundryConfig(Strict):
    endpoint: str = "https://YOUR-RESOURCE.openai.azure.com/"
    deployment: str = "gpt-5.1-codex-mini"
    auth: Literal["entra", "key"] = "entra"
    api_key_env: str = "SBXA_FOUNDRY_API_KEY"

    @field_validator("endpoint")
    @classmethod
    def _resource_root(cls, value: str) -> str:
        """Accept a resource root, an /openai/v1 base URL, or a full /responses URL; keep the root."""
        from urllib.parse import urlparse

        parsed = urlparse(value.strip())
        if parsed.scheme == "https" and parsed.netloc:
            return f"https://{parsed.netloc}/"
        return value

    @field_validator("api_key_env")
    @classmethod
    def _env_name(cls, value: str) -> str:
        import re

        if not re.fullmatch(r"[A-Z_][A-Z0-9_]{0,63}", value):
            raise ValueError("api_key_env is the NAME of an environment variable, e.g. SBXA_FOUNDRY_API_KEY; "
                             "never put the key itself in the config")
        return value

    def require_configured(self) -> None:
        if "YOUR-RESOURCE" in self.endpoint or not self.endpoint.startswith("https://"):
            raise ValueError("foundry.endpoint must be your Foundry/Azure OpenAI HTTPS endpoint")


class BudgetConfig(Strict):
    max_steps: int = Field(default=30, ge=1, le=200)
    max_seconds: int = Field(default=600, ge=10)
    command_timeout_seconds: int = Field(default=120, ge=1)
    max_output_bytes: int = Field(default=16_000, ge=1_000)
    max_finish_attempts: int = Field(default=2, ge=1, le=5)


class SandboxConfig(Strict):
    image: str = "sbxa-sandbox:1"
    isolation: Literal["container", "gvisor"] = "container"
    network: str = "sbxa-internal"
    proxy_url: str = "http://proxy:3128"
    proxy_container: str = "sbxa-proxy"
    memory: str = "1g"
    cpus: float = Field(default=1.0, gt=0)
    pids_limit: int = Field(default=256, ge=16)
    tmpfs_size: str = "256m"
    max_file_bytes: int = Field(default=200_000, ge=1_000)


class VerifierConfig(Strict):
    timeout_seconds: int = Field(default=300, ge=10)


class AppConfig(Strict):
    foundry: FoundryConfig = FoundryConfig()
    budgets: BudgetConfig = BudgetConfig()
    sandbox: SandboxConfig = SandboxConfig()
    verifier: VerifierConfig = VerifierConfig()
    runs_directory: str = "runs"


class Task(Strict):
    """One coding ticket against one repository."""

    id: str = Field(pattern=r"^[a-z0-9][a-z0-9-]{0,62}$")
    repo: str
    ticket: str = Field(min_length=10)
    test_command: list[str] = Field(min_length=1)
    expected_tests: int = Field(ge=1)
    protected_paths: list[str] = []

    @field_validator("protected_paths")
    @classmethod
    def _relative(cls, values: list[str]) -> list[str]:
        for value in values:
            if value.startswith(("/", "\\")) or ".." in value.split("/"):
                raise ValueError(f"protected path must be repo-relative: {value}")
        return values


def _coerce(raw: str, current: object) -> object:
    if isinstance(current, bool):
        return raw.strip().lower() in {"1", "true", "yes"}
    if isinstance(current, int):
        return int(raw)
    if isinstance(current, float):
        return float(raw)
    return raw


def apply_env_overrides(data: dict, environ: dict[str, str]) -> dict:
    """SBXA_<SECTION>__<KEY>=value overrides one config value, e.g. SBXA_BUDGETS__MAX_STEPS=20."""
    for name, raw in environ.items():
        if not name.startswith(ENV_PREFIX) or "__" not in name:
            continue
        section, key = name[len(ENV_PREFIX):].lower().split("__", 1)
        if section in data and isinstance(data[section], dict) and key in data[section]:
            data[section][key] = _coerce(raw, data[section][key])
    return data


def load_config(path: Path, environ: dict[str, str] | None = None) -> AppConfig:
    base = AppConfig().model_dump()
    file_data = json.loads(path.read_text(encoding="utf-8")) if path.exists() else {}
    for section, values in file_data.items():
        if isinstance(values, dict) and isinstance(base.get(section), dict):
            base[section].update(values)
        else:
            base[section] = values
    return AppConfig.model_validate(apply_env_overrides(base, dict(os.environ if environ is None else environ)))


def load_task(path: Path) -> tuple[Task, Path]:
    task = Task.model_validate_json(path.read_text(encoding="utf-8"))
    repo = (path.parent / task.repo).resolve()
    if not repo.is_dir():
        raise ValueError(f"task repo not found: {repo}")
    return task, repo
