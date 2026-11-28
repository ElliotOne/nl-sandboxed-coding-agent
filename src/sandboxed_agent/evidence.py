"""Run evidence written by the host: manifest, trace, patches, verifier reports, egress log."""

from __future__ import annotations

import hashlib
import json
import time
from pathlib import Path
from typing import Any


def sha256_bytes(data: bytes) -> str:
    return hashlib.sha256(data).hexdigest()


def tree_digest(root: Path) -> str:
    digest = hashlib.sha256()
    for path in sorted(p for p in root.rglob("*") if p.is_file()):
        digest.update(path.relative_to(root).as_posix().encode())
        digest.update(sha256_bytes(path.read_bytes()).encode())
    return digest.hexdigest()


class RunRecorder:
    def __init__(self, run_dir: Path) -> None:
        if run_dir.exists():
            raise FileExistsError(f"run directory already exists: {run_dir}")
        run_dir.mkdir(parents=True)
        self.dir = run_dir
        self._trace = run_dir / "trace.jsonl"

    def write_json(self, name: str, data: Any) -> Path:
        path = self.dir / name
        path.write_text(json.dumps(data, indent=2, default=str) + "\n", encoding="utf-8")
        return path

    def write_text(self, name: str, text: str) -> Path:
        path = self.dir / name
        path.write_text(text, encoding="utf-8")
        return path

    def trace(self, event: dict[str, Any]) -> None:
        event = {"ts": round(time.time(), 3), **event}
        with self._trace.open("a", encoding="utf-8") as handle:
            handle.write(json.dumps(event, default=str) + "\n")

    def read_trace(self) -> list[dict[str, Any]]:
        if not self._trace.exists():
            return []
        return [json.loads(line) for line in self._trace.read_text(encoding="utf-8").splitlines() if line]
