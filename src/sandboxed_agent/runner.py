"""One run: prepare the sandbox, let a driver work, verify, collect evidence, tear everything down."""

from __future__ import annotations

import platform
import secrets
import shutil
import threading
import time
from datetime import datetime, timezone
from pathlib import Path

from . import __version__
from .agent import Driver, task_prompt
from .config import AppConfig, Task
from .evidence import RunRecorder, sha256_bytes, tree_digest
from .harness import Harness, Outcome
from .policy import Budget
from .sandbox import SKIP_DIRS, DockerWorkspace, collect_proxy_log
from .verifier import verify_patch


def new_run_id(label: str) -> str:
    stamp = datetime.now(timezone.utc).strftime("%Y%m%dt%H%M%S")
    return f"{stamp}-{label}-{secrets.token_hex(2)}"


def sandbox_environment(cfg: AppConfig) -> dict[str, str]:
    proxy = cfg.sandbox.proxy_url
    # Only the proxy address goes in. No model keys, tokens, or host variables.
    return {"HTTP_PROXY": proxy, "HTTPS_PROXY": proxy, "http_proxy": proxy, "https_proxy": proxy}


def run_task(
    cfg: AppConfig, task: Task, repo: Path, driver: Driver, runs_root: Path, label: str | None = None
) -> tuple[Outcome, Path]:
    run_id = new_run_id(label or f"{task.id}-{driver.name}")
    recorder = RunRecorder(runs_root / run_id)
    pristine = recorder.dir / "pristine"
    shutil.copytree(repo, pristine, ignore=shutil.ignore_patterns(*SKIP_DIRS))
    recorder.write_json("manifest.json", {
        "run_id": run_id,
        "harness_version": __version__,
        "driver": driver.name,
        "task": task.model_dump(),
        "repo_digest": tree_digest(pristine),
        "config": cfg.model_dump(),  # contains no secrets: keys come from the environment or az login
        "python": platform.python_version(),
        "os": platform.platform(),
        "started_utc": datetime.now(timezone.utc).isoformat(),
    })

    started = time.time()
    workspace = DockerWorkspace.create(
        cfg.sandbox, run_id, "task", network=cfg.sandbox.network, environment=sandbox_environment(cfg)
    )
    budget = Budget(cfg.budgets.max_steps, cfg.budgets.max_seconds)
    # Hard stop: whatever the model or a command is doing, the container dies at the deadline.
    watchdog = threading.Timer(cfg.budgets.max_seconds + 15, workspace.kill)
    watchdog.daemon = True
    harness = Harness(
        cfg, task, workspace,
        verifier=lambda patch, attempt: verify_patch(cfg, task, pristine, patch, run_id, attempt),
        recorder=recorder,
        budget=budget,
    )
    driver_info: dict = {}
    try:
        workspace.load_repo(pristine)
        workspace.init_git()
        recorder.write_json("sandbox.json", {
            "container": workspace.container.name,
            "image": cfg.sandbox.image,
            "image_id": workspace.container.image.id,
            "isolation": cfg.sandbox.isolation,
            "network": cfg.sandbox.network,
            "ip": workspace.ip_address(),
        })
        agents_md = (pristine / "AGENTS.md").read_text(encoding="utf-8") if (pristine / "AGENTS.md").exists() else None
        file_list = "\n".join(sorted(p.relative_to(pristine).as_posix() for p in pristine.rglob("*") if p.is_file()))
        watchdog.start()
        driver_info = driver.run(harness, task_prompt(task, agents_md, file_list))
    except Exception as exc:  # recorded, never hidden
        harness.end("error", f"{type(exc).__name__}: {exc}")
    finally:
        watchdog.cancel()
        client_ip = None
        try:
            client_ip = workspace.ip_address()
        except Exception:
            pass
        workspace.destroy()  # closes any open tunnels so squid writes their log lines
        time.sleep(1.0)
        egress = collect_proxy_log(cfg.sandbox.proxy_container, started, time.time(), client_ip)
        recorder.write_text("egress.log", "\n".join(egress) + ("\n" if egress else ""))

    outcome = harness.outcome or harness.end("error", "no outcome")
    patch_path = recorder.dir / "patch.diff"
    recorder.write_json("report.json", {
        **outcome.to_dict(),
        "run_id": run_id,
        "elapsed_seconds": round(time.time() - started, 2),
        "egress_denied": sum("DENIED" in line for line in egress),
        "egress_allowed": sum("DENIED" not in line and "unavailable" not in line for line in egress),
        "patch_sha256": sha256_bytes(patch_path.read_bytes()) if patch_path.exists() else None,
        "driver": driver_info,
    })
    return outcome, recorder.dir
