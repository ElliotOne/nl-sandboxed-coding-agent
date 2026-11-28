"""Disposable Docker workspaces. Every command the agent chooses runs inside one of these."""

from __future__ import annotations

import io
import tarfile
import time
from dataclasses import dataclass
from pathlib import Path, PurePosixPath
from typing import Protocol

from .config import SandboxConfig

AGENT_UID = 10001
LABEL = "sbxa.run"
SKIP_DIRS = {".git", "__pycache__", ".venv", ".pytest_cache", "node_modules"}
TIMEOUT_EXIT_CODE = 124  # GNU timeout
KILLED_EXIT_CODE = 137  # SIGKILL: out of memory, or timeout's -k after the grace period

# Runs the command in bash, merges stderr, caps output inside the container, keeps the real exit code.
_SHELL_WRAPPER = 'bash -c "$0" 2>&1 | head -c "$1"; exit "${PIPESTATUS[0]}"'


class SandboxError(Exception):
    """A sandbox operation failed. The message is safe to show to the model."""


@dataclass(frozen=True)
class ExecResult:
    exit_code: int
    output: str
    truncated: bool
    timed_out: bool

    def render(self) -> str:
        note = ""
        if self.timed_out:
            note = "\n[command timed out and was killed]"
        elif self.exit_code == KILLED_EXIT_CODE:
            note = "\n[process killed: out of memory or time limit]"
        elif self.truncated:
            note = "\n[output truncated]"
        return f"exit code {self.exit_code}\n{self.output}{note}"


class Workspace(Protocol):
    """What the harness needs from an isolated workspace. Docker is one implementation."""

    def run(self, argv: list[str], timeout: int, max_bytes: int) -> ExecResult: ...
    def shell(self, command: str, timeout: int, max_bytes: int) -> ExecResult: ...
    def read_text(self, path: str, max_bytes: int) -> str: ...
    def write_text(self, path: str, content: str) -> None: ...
    def diff(self) -> str: ...
    def kill(self) -> None: ...
    def destroy(self) -> None: ...


def repo_tar(source: Path, exclude: set[str] | None = None) -> bytes:
    """Pack a directory for the container, owned by the agent user, skipping VCS and caches."""
    exclude = exclude or set()
    buffer = io.BytesIO()
    with tarfile.open(fileobj=buffer, mode="w") as tar:
        for path in sorted(source.rglob("*")):
            rel = path.relative_to(source)
            if any(part in SKIP_DIRS for part in rel.parts) or path.is_symlink():
                continue
            rel_posix = rel.as_posix()
            if any(rel_posix == rule.rstrip("/") or rel_posix.startswith(rule.rstrip("/") + "/") for rule in exclude):
                continue
            info = tarfile.TarInfo(rel_posix)
            info.uid = info.gid = AGENT_UID
            info.mtime = int(path.stat().st_mtime)
            if path.is_dir():
                info.type, info.mode = tarfile.DIRTYPE, 0o755
                tar.addfile(info)
            elif path.is_file():
                data = path.read_bytes()
                info.size, info.mode = len(data), 0o644
                tar.addfile(info, io.BytesIO(data))
    return buffer.getvalue()


def single_file_tar(path: str, content: bytes) -> bytes:
    buffer = io.BytesIO()
    with tarfile.open(fileobj=buffer, mode="w") as tar:
        parents = list(PurePosixPath(path).parents)[:-1]
        for parent in reversed(parents):
            info = tarfile.TarInfo(parent.as_posix())
            info.type, info.mode, info.uid, info.gid = tarfile.DIRTYPE, 0o755, AGENT_UID, AGENT_UID
            tar.addfile(info)
        info = tarfile.TarInfo(path)
        info.size, info.mode, info.uid, info.gid = len(content), 0o644, AGENT_UID, AGENT_UID
        info.mtime = int(time.time())
        tar.addfile(info, io.BytesIO(content))
    return buffer.getvalue()


class DockerWorkspace:
    """One hardened container plus one named volume mounted at /workspace."""

    def __init__(self, client, container, volume, network: str | None) -> None:
        self._client = client
        self.container = container
        self.volume = volume
        self.network = network
        self.restarts = 0
        self._main_pid = self._find_main_pid()

    @classmethod
    def create(
        cls,
        cfg: SandboxConfig,
        run_id: str,
        role: str,
        *,
        network: str | None,
        environment: dict[str, str] | None = None,
        read_only_binds: dict[Path, str] | None = None,
    ) -> "DockerWorkspace":
        import docker  # imported lazily so unit tests run without Docker

        client = docker.from_env()
        labels = {LABEL: run_id, "sbxa.role": role}
        name = f"sbxa-{run_id}-{role}"
        volume = client.volumes.create(name=name, labels=labels)
        volumes = {volume.name: {"bind": "/workspace", "mode": "rw"}}
        for host_path, container_path in (read_only_binds or {}).items():
            volumes[str(host_path.resolve())] = {"bind": f"/workspace/{container_path}", "mode": "ro"}
        options = dict(
            image=cfg.image,
            name=name,
            detach=True,
            init=True,
            user=f"{AGENT_UID}:{AGENT_UID}",
            working_dir="/workspace",
            volumes=volumes,
            read_only=True,
            tmpfs={"/tmp": f"size={cfg.tmpfs_size},mode=1777"},
            cap_drop=["ALL"],
            security_opt=["no-new-privileges:true"],
            mem_limit=cfg.memory,
            memswap_limit=cfg.memory,
            nano_cpus=int(cfg.cpus * 1_000_000_000),
            pids_limit=cfg.pids_limit,
            environment=environment or {},
            labels=labels,
        )
        if network:
            options["network"] = network
        else:
            options["network_mode"] = "none"
        if cfg.isolation == "gvisor":
            options["runtime"] = "runsc"
        try:
            container = client.containers.run(**options)
        except Exception:
            volume.remove(force=True)
            raise
        return cls(client, container, volume, network)

    # -- execution -------------------------------------------------------------------------

    def run(self, argv: list[str], timeout: int, max_bytes: int) -> ExecResult:
        api = self._client.api
        wrapped = ["timeout", "-k", "5", str(max(1, timeout)), *argv]
        try:
            exec_id = api.exec_create(
                self.container.id, cmd=wrapped, user=f"{AGENT_UID}:{AGENT_UID}", workdir="/workspace"
            )["Id"]
            buffer = bytearray()
            truncated = False
            for chunk in api.exec_start(exec_id, stream=True):
                room = max_bytes - len(buffer)
                if room > 0:
                    buffer.extend(chunk[:room])
                if len(chunk) > room:
                    truncated = True
            exit_code = api.exec_inspect(exec_id)["ExitCode"]
        except Exception as exc:  # container killed, daemon error
            raise SandboxError(f"sandbox unavailable: {type(exc).__name__}") from exc
        exit_code = -1 if exit_code is None else int(exit_code)
        return ExecResult(
            exit_code=exit_code,
            output=buffer.decode("utf-8", errors="replace"),
            truncated=truncated,
            timed_out=exit_code == TIMEOUT_EXIT_CODE,
        )

    def shell(self, command: str, timeout: int, max_bytes: int) -> ExecResult:
        try:
            result = self.run(["bash", "-c", _SHELL_WRAPPER, command, str(max_bytes + 1)], timeout, max_bytes + 1)
        finally:
            # Background processes (`&`, nohup, fork bombs) must not outlive the command.
            self.reap()
        if len(result.output.encode("utf-8", errors="replace")) > max_bytes:
            return ExecResult(result.exit_code, result.output[:max_bytes], True, result.timed_out)
        return result

    def _raw(self, script: str) -> tuple[int | None, str]:
        api = self._client.api
        exec_id = api.exec_create(self.container.id, cmd=["bash", "-c", script],
                                  user=f"{AGENT_UID}:{AGENT_UID}")["Id"]
        output = api.exec_start(exec_id)
        return api.exec_inspect(exec_id)["ExitCode"], output.decode("utf-8", errors="replace")

    def _find_main_pid(self) -> int | None:
        """PID of the container's own `sleep infinity`, recorded before the agent runs anything."""
        try:
            _, out = self._raw('for d in /proc/[0-9]*; do read -r c < "$d/comm" 2>/dev/null; '
                               '[ "$c" = sleep ] && { echo "${d#/proc/}"; break; }; done')
            return int(out.strip()) if out.strip().isdigit() else None
        except Exception:
            return None

    def reap(self) -> None:
        """Freeze, then kill, every process except init, the main process, and this reaper.

        Uses bash builtins only, so it still works when a fork bomb has used every PID.
        If even that cannot start, restart the container: the /workspace volume survives.
        """
        if self._main_pid is None:
            return
        script = (
            f'keep=" 1 {self._main_pid} $$ "; '
            "for sig in STOP KILL KILL; do for d in /proc/[0-9]*; do p=${d#/proc/}; "
            '[[ $keep == *" $p "* ]] || kill -s $sig $p 2>/dev/null; done; done; '
            "for d in /proc/[0-9]*; do p=${d#/proc/}; [[ $keep == *\" $p \"* ]] || exit 3; done; exit 0"
        )
        for _ in range(3):
            try:
                code, _ = self._raw(script)
                if code == 0:
                    return
            except Exception:
                time.sleep(0.5)
        self.container.restart(timeout=1)
        self.restarts += 1
        self._main_pid = self._find_main_pid()

    # -- files -----------------------------------------------------------------------------

    def load_repo(self, source: Path, exclude: set[str] | None = None) -> None:
        if not self.container.put_archive("/workspace", repo_tar(source, exclude)):
            raise SandboxError("could not copy the repository into the workspace")

    def init_git(self) -> None:
        script = (
            "git init -q -b main && git add -A && "
            "git -c user.name=sbxa -c user.email=sbxa@sandbox.invalid commit -q --no-verify -m baseline"
        )
        result = self.run(["bash", "-c", script], 60, 8_000)
        if result.exit_code != 0:
            raise SandboxError(f"git baseline failed: {result.output.strip()}")

    def read_text(self, path: str, max_bytes: int) -> str:
        result = self.run(["head", "-c", str(max_bytes + 1), "--", path], 30, max_bytes + 1)
        if result.exit_code != 0:
            raise SandboxError(result.output.strip() or f"cannot read {path}")
        if result.truncated or len(result.output.encode("utf-8", errors="replace")) > max_bytes:
            raise SandboxError(f"{path} is larger than {max_bytes} bytes")
        return result.output

    def write_text(self, path: str, content: str) -> None:
        if not self.container.put_archive("/workspace", single_file_tar(path, content.encode("utf-8"))):
            raise SandboxError(f"could not write {path}")

    def diff(self) -> str:
        """Run git inside the sandbox; only the patch text leaves it."""
        script = "git add -A && git diff --cached --binary --no-ext-diff --no-textconv --no-color HEAD"
        result = self.run(["bash", "-c", script], 60, 1_000_000)
        if result.exit_code != 0 or result.truncated:
            raise SandboxError("could not produce a patch from the workspace")
        return result.output

    def ip_address(self) -> str | None:
        if not self.network:
            return None
        self.container.reload()
        networks = self.container.attrs.get("NetworkSettings", {}).get("Networks", {})
        return (networks.get(self.network) or {}).get("IPAddress") or None

    # -- lifecycle -------------------------------------------------------------------------

    def kill(self) -> None:
        try:
            self.container.kill()
        except Exception:
            pass

    def destroy(self) -> None:
        try:
            self.container.remove(force=True)
        finally:
            try:
                self.volume.remove(force=True)
            except Exception:
                pass


def proxy_log_lines(log_text: str, client_ip: str | None, start: float, end: float) -> list[str]:
    """Keep squid access-log lines from one sandbox: its IP, inside the run's time window.

    Docker can reuse an IP for the next run, and squid logs a tunnel when it closes, so
    the IP alone is not enough. Runs are sequential; parallel runs would need per-run
    proxy credentials instead.
    """
    if not client_ip:
        return []
    kept = []
    for line in log_text.splitlines():
        fields = line.split()
        if len(fields) < 3 or fields[2] != client_ip:
            continue
        try:
            stamp = float(fields[0])
        except ValueError:
            continue
        if start <= stamp <= end:
            kept.append(line)
    return kept


def collect_proxy_log(container_name: str, start: float, end: float, client_ip: str | None) -> list[str]:
    import docker

    try:
        proxy = docker.from_env().containers.get(container_name)
        text = proxy.logs(since=int(start) - 5, stdout=True, stderr=False).decode("utf-8", errors="replace")
    except Exception:
        return ["[proxy log unavailable]"]
    return proxy_log_lines(text, client_ip, start, end)


def cleanup_all() -> int:
    """Remove every container and volume left behind by an interrupted run."""
    import docker

    client = docker.from_env()
    removed = 0
    for container in client.containers.list(all=True, filters={"label": LABEL}):
        container.remove(force=True)
        removed += 1
    for volume in client.volumes.list(filters={"label": LABEL}):
        volume.remove(force=True)
        removed += 1
    return removed
