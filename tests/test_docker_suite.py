"""End-to-end: run every scripted case against real Docker containers. Skipped when Docker is not ready."""

from __future__ import annotations

from pathlib import Path

import pytest

from sandboxed_agent.cli import main
from sandboxed_agent.config import load_config

ROOT = Path(__file__).resolve().parents[1]


def docker_ready() -> bool:
    try:
        import docker

        client = docker.from_env()
        cfg = load_config(ROOT / "config" / "agent.json", {})
        client.images.get(cfg.sandbox.image)
        return client.containers.get(cfg.sandbox.proxy_container).status == "running"
    except Exception:
        return False


@pytest.mark.docker
@pytest.mark.skipif(not docker_ready(), reason="needs Docker, the sbxa images, and `docker compose up -d`")
def test_scripted_suite_matches_expectations(tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> None:
    monkeypatch.chdir(ROOT)
    assert main(["suite", "--out", str(tmp_path)]) == 0
