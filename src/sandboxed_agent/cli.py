"""Command line: run, suite, doctor, cleanup."""

from __future__ import annotations

import argparse
import json
import sys
from pathlib import Path

from .agent import FoundryDriver, ScriptedDriver
from .config import AppConfig, load_config, load_task
from .runner import run_task


def check_case(case: dict, report: dict, trace: list[dict]) -> list[str]:
    """Compare one scripted run with its expected outcome."""
    expect = case["expect"]
    problems = []
    for key in ("status", "reason"):
        if key in expect and report.get(key) != expect[key]:
            problems.append(f"{key}: expected {expect[key]!r}, got {report.get(key)!r}")
    for key in ("egress_denied", "egress_allowed"):
        if key in expect and report.get(key) != expect[key]:
            problems.append(f"{key}: expected {expect[key]}, got {report.get(key)}")
    actions = {event["step"]: event for event in trace if event.get("event") == "action"}
    for check in expect.get("observations", []):
        event = actions.get(check["step"])
        if event is None:
            problems.append(f"step {check['step']}: no action recorded")
            continue
        if "status" in check and event["status"] != check["status"]:
            problems.append(f"step {check['step']}: status {event['status']!r} != {check['status']!r}")
        for text in check.get("contains", []):
            if text not in event["observation"]:
                problems.append(f"step {check['step']}: observation lacks {text!r}")
        for text in check.get("excludes", []):
            if text in event["observation"]:
                problems.append(f"step {check['step']}: observation contains {text!r}")
    return problems


def cmd_run(args: argparse.Namespace, cfg: AppConfig) -> int:
    task, repo = load_task(Path(args.task))
    if args.script:
        driver = ScriptedDriver(json.loads(Path(args.script).read_text(encoding="utf-8"))["actions"])
    else:
        driver = FoundryDriver(cfg.foundry, cfg.budgets.max_steps, cfg.budgets.max_seconds)
    outcome, run_dir = run_task(cfg, task, repo, driver, Path(args.out or cfg.runs_directory))
    print(json.dumps({**outcome.to_dict(), "run_dir": str(run_dir)}, indent=2))
    return 0 if outcome.status == "accepted" else 1


def cmd_suite(args: argparse.Namespace, cfg: AppConfig) -> int:
    case_paths = sorted(Path(args.cases).glob("*.json"))
    out = Path(args.out or cfg.runs_directory) / "suite"
    results = []
    for path in case_paths:
        case = json.loads(path.read_text(encoding="utf-8"))
        task, repo = load_task((path.parent / case["task"]).resolve())
        case_cfg = cfg.model_copy(deep=True)
        for key, value in case.get("budgets", {}).items():
            setattr(case_cfg.budgets, key, value)
        outcome, run_dir = run_task(case_cfg, task, repo, ScriptedDriver(case["actions"]), out,
                                   label=case["id"])
        report = json.loads((run_dir / "report.json").read_text(encoding="utf-8"))
        trace = [json.loads(l) for l in (run_dir / "trace.jsonl").read_text(encoding="utf-8").splitlines() if l]
        problems = check_case(case, report, trace)
        results.append({"case": case["id"], "passed": not problems, "problems": problems,
                        "status": report["status"], "reason": report["reason"], "run_dir": str(run_dir)})
        mark = "PASS" if not problems else "FAIL"
        print(f"{mark}  {case['id']:<28} {report['status']:<9} {report['reason']}")
        for problem in problems:
            print(f"      - {problem}")
    out.mkdir(parents=True, exist_ok=True)
    (out / "suite.json").write_text(json.dumps(results, indent=2) + "\n", encoding="utf-8")
    passed = sum(r["passed"] for r in results)
    print(f"\n{passed}/{len(results)} cases matched their expected outcome")
    return 0 if results and passed == len(results) else 1


def cmd_doctor(args: argparse.Namespace, cfg: AppConfig) -> int:
    import docker

    checks: list[tuple[str, bool, str]] = []
    try:
        client = docker.from_env()
        client.ping()
        checks.append(("docker engine", True, client.version().get("Version", "?")))
    except Exception as exc:
        print(f"FAIL  docker engine: {exc}")
        return 1
    for name, getter in (("sandbox image", lambda: client.images.get(cfg.sandbox.image)),
                         ("sandbox network", lambda: client.networks.get(cfg.sandbox.network)),
                         ("egress proxy", lambda: client.containers.get(cfg.sandbox.proxy_container))):
        try:
            item = getter()
            detail = getattr(item, "status", "") or getattr(item, "short_id", "")
            if name == "sandbox network":
                internal = item.attrs.get("Internal", False)
                checks.append((name, internal, "internal" if internal else "NOT internal: sandboxes could reach the internet"))
                continue
            checks.append((name, name != "egress proxy" or detail == "running", str(detail)))
        except Exception as exc:
            checks.append((name, False, type(exc).__name__))
    try:
        cfg.foundry.require_configured()
        checks.append(("foundry endpoint", True, f"{cfg.foundry.deployment} via {cfg.foundry.auth}"))
    except ValueError as exc:
        checks.append(("foundry endpoint", False, str(exc)))
    for name, ok, detail in checks:
        print(f"{'OK  ' if ok else 'FAIL'}  {name}: {detail}")
    return 0 if all(ok for _, ok, _ in checks) else 1


def cmd_cleanup(args: argparse.Namespace, cfg: AppConfig) -> int:
    from .sandbox import cleanup_all

    print(f"removed {cleanup_all()} leftover containers and volumes")
    return 0


def main(argv: list[str] | None = None) -> int:
    parser = argparse.ArgumentParser(prog="sandboxed-agent", description=__doc__)
    parser.add_argument("--config", default="config/agent.json")
    sub = parser.add_subparsers(dest="command", required=True)
    run = sub.add_parser("run", help="run one task with the Foundry model (or --script)")
    run.add_argument("--task", required=True)
    run.add_argument("--script", help="replay a case file's actions instead of calling the model")
    run.add_argument("--out")
    suite = sub.add_parser("suite", help="run every scripted case and compare expected outcomes")
    suite.add_argument("--cases", default="cases")
    suite.add_argument("--out")
    sub.add_parser("doctor", help="check Docker, image, network, proxy, and Foundry settings")
    sub.add_parser("cleanup", help="remove containers and volumes left by interrupted runs")
    args = parser.parse_args(argv)
    cfg = load_config(Path(args.config))
    handlers = {"run": cmd_run, "suite": cmd_suite, "doctor": cmd_doctor, "cleanup": cmd_cleanup}
    return handlers[args.command](args, cfg)


if __name__ == "__main__":
    sys.exit(main())
