"""Process-safe, deadlock-free locking and stale lock recovery for PyShare."""

from __future__ import annotations

import errno
import fcntl
import hashlib
import json
import os
import socket
import threading
import time
from contextlib import contextmanager
from dataclasses import dataclass
from datetime import datetime, timezone
from pathlib import Path
from typing import Iterator

from pyshare.config import PyShareConfig
from pyshare.exceptions import LockTimeoutError


DEFAULT_LOCK_TIMEOUT = 30.0
_LOCK_LEVELS = {
    "gc": 1,
    "project": 2,
    "store": 3,
    "registry": 4,
}


def _default_timeout() -> float:
    raw = os.environ.get("PYSHARE_LOCK_TIMEOUT")
    if raw:
        try:
            return max(0.05, float(raw))
        except ValueError:
            pass
    return DEFAULT_LOCK_TIMEOUT


def get_boot_id() -> str | None:
    """Return Linux kernel boot_id if available."""
    boot_path = Path("/proc/sys/kernel/random/boot_id")
    if boot_path.is_file():
        try:
            return boot_path.read_text(encoding="utf-8").strip()
        except OSError:
            return None
    return None


def get_proc_starttime(pid: int) -> str | None:
    """Return /proc/<pid>/stat field 22 (process start time) to detect PID reuse."""
    stat_path = Path(f"/proc/{pid}/stat")
    if not stat_path.is_file():
        return None
    try:
        text = stat_path.read_text(encoding="utf-8", errors="replace")
        rparen = text.rfind(")")
        if rparen == -1:
            return None
        rest = text[rparen + 2 :].split()
        # Field 3 is state (rest[0]), field 22 is starttime (rest[19])
        if len(rest) > 19 and rest[0] != "Z":
            return rest[19]
    except OSError:
        return None
    return None


def is_pid_alive(
    pid: int,
    *,
    expected_starttime: str | None = None,
    expected_boot_id: str | None = None,
) -> bool:
    """Return True if a local OS process with `pid` is the same live instance."""
    if pid <= 0:
        return False
    if expected_boot_id is not None:
        cur_boot = get_boot_id()
        if cur_boot is not None and cur_boot != expected_boot_id:
            return False
    try:
        os.kill(pid, 0)
    except ProcessLookupError:
        return False
    except PermissionError:
        return True
    except OSError:
        return False

    # Guard against zombie processes and PID reuse via /proc/<pid>/stat
    stat_path = Path(f"/proc/{pid}/stat")
    if stat_path.is_file():
        try:
            text = stat_path.read_text(encoding="utf-8", errors="replace")
            rparen = text.rfind(")")
            if rparen != -1:
                rest = text[rparen + 2 :].split()
                if rest and rest[0] == "Z":
                    return False
                if (
                    expected_starttime is not None
                    and len(rest) > 19
                    and rest[19] != expected_starttime
                ):
                    return False
        except FileNotFoundError:
            return False
        except OSError:
            pass
    elif expected_starttime is not None and Path("/proc").is_dir():
        return False
    return True


@dataclass(frozen=True)
class LockStatus:
    """Diagnostic snapshot of a PyShare lock file."""

    lock_name: str
    lock_path: Path
    pid: int | None
    mode: str | None
    operation: str | None
    acquired_at: str | None
    is_held: bool
    is_stale: bool


_thread_local = threading.local()


def _held_stack() -> list[tuple[int, str, str]]:
    stack = getattr(_thread_local, "held_locks", None)
    if stack is None:
        stack = []
        _thread_local.held_locks = stack
    return stack


def _lock_level(lock_name: str) -> int:
    prefix = lock_name.split(":", 1)[0]
    return _LOCK_LEVELS.get(prefix, 99)


def _safe_lock_filename(lock_name: str) -> str:
    safe = "".join(c if (c.isalnum() or c in "._-") else "_" for c in lock_name)
    if len(safe) > 80:
        digest = hashlib.sha256(lock_name.encode("utf-8")).hexdigest()[:12]
        safe = f"{safe[:64]}-{digest}"
    return f"{safe}.lock"


class LockManager:
    """Coordinates multi-process and multi-thread access via fcntl.flock."""

    def __init__(self, config: PyShareConfig, timeout: float | None = None) -> None:
        self.config = config
        self.config.ensure_dirs()
        self.timeout = _default_timeout() if timeout is None else timeout

    def _lock_path(self, lock_name: str) -> Path:
        return self.config.locks_dir / _safe_lock_filename(lock_name)

    def _meta_path(self, lock_name: str) -> Path:
        return self.config.locks_dir / f"{_safe_lock_filename(lock_name)}.meta.json"

    @contextmanager
    def acquire(
        self,
        lock_name: str,
        *,
        exclusive: bool = True,
        operation: str = "",
        timeout: float | None = None,
        blocking: bool = True,
    ) -> Iterator[Path]:
        """Acquire a process-safe flock, enforcing strict lock ordering and reentrancy."""
        stack = _held_stack()
        req_level = _lock_level(lock_name)
        req_mode = "EX" if exclusive else "SH"

        # Allow safe re-entrant acquisition of the exact same lock (same or weaker mode)
        for idx, (lvl, name, mode) in enumerate(stack):
            if name == lock_name:
                if mode == "EX" or req_mode == "SH":
                    yield self._lock_path(lock_name)
                    return
                raise LockTimeoutError(
                    f"Cannot upgrade held shared lock '{lock_name}' to exclusive in same thread"
                )

        if stack:
            max_lvl, max_name, _ = stack[-1]
            if req_level < max_lvl or (req_level == max_lvl and lock_name < max_name):
                raise LockTimeoutError(
                    f"Lock order violation: requested '{lock_name}' (level {req_level}) "
                    f"while holding '{max_name}' (level {max_lvl})"
                )

        lock_path = self._lock_path(lock_name)
        meta_path = self._meta_path(lock_name)
        effective_timeout = self.timeout if timeout is None else timeout
        deadline = time.monotonic() + effective_timeout

        fd = os.open(lock_path, os.O_CREAT | os.O_RDWR, 0o600)
        acquired = False
        try:
            op_flag = fcntl.LOCK_EX if exclusive else fcntl.LOCK_SH
            delay = 0.005
            while True:
                try:
                    fcntl.flock(fd, op_flag | fcntl.LOCK_NB)
                    acquired = True
                    break
                except OSError as exc:
                    if exc.errno not in (errno.EACCES, errno.EAGAIN, errno.EWOULDBLOCK):
                        raise
                    if not blocking or time.monotonic() >= deadline:
                        holder = self._read_meta(meta_path)
                        holder_desc = (
                            f" (held by pid={holder.get('pid')} op={holder.get('operation')!r})"
                            if holder
                            else ""
                        )
                        raise LockTimeoutError(
                            f"{'Lock busy' if not blocking else f'Timed out after {effective_timeout:.2f}s waiting'} for "
                            f"{req_mode} lock '{lock_name}'{holder_desc}"
                        ) from exc
                    time.sleep(delay)
                    delay = min(0.05, delay * 1.5)

            if exclusive:
                self._write_meta(meta_path, lock_name, req_mode, operation)

            stack.append((req_level, lock_name, req_mode))
            try:
                yield lock_path
            finally:
                stack.pop()
                if exclusive:
                    self._clear_meta(meta_path)
        finally:
            if acquired:
                try:
                    fcntl.flock(fd, fcntl.LOCK_UN)
                except OSError:
                    pass
            os.close(fd)

    @contextmanager
    def gc_shared(self, operation: str = "install", timeout: float | None = None) -> Iterator[Path]:
        with self.acquire("gc", exclusive=False, operation=operation, timeout=timeout) as p:
            yield p

    @contextmanager
    def gc_exclusive(
        self,
        operation: str = "gc",
        timeout: float | None = None,
        blocking: bool = True,
    ) -> Iterator[Path]:
        with self.acquire(
            "gc",
            exclusive=True,
            operation=operation,
            timeout=timeout,
            blocking=blocking,
        ) as p:
            yield p

    @contextmanager
    def project_lock(
        self,
        project_name: str,
        *,
        exclusive: bool = True,
        operation: str = "",
        timeout: float | None = None,
    ) -> Iterator[Path]:
        with self.acquire(
            f"project:{project_name}",
            exclusive=exclusive,
            operation=operation,
            timeout=timeout,
        ) as p:
            yield p

    @contextmanager
    def store_entry_lock(
        self,
        name: str,
        version: str,
        tag_key: str,
        *,
        operation: str = "ingest",
        timeout: float | None = None,
    ) -> Iterator[Path]:
        with self.acquire(
            f"store:{name}--{version}--{tag_key}",
            exclusive=True,
            operation=operation,
            timeout=timeout,
        ) as p:
            yield p

    @contextmanager
    def registry_lock(
        self, *, operation: str = "registry", timeout: float | None = None
    ) -> Iterator[Path]:
        with self.acquire(
            "registry", exclusive=True, operation=operation, timeout=timeout
        ) as p:
            yield p

    @staticmethod
    def _read_meta(meta_path: Path) -> dict | None:
        try:
            if meta_path.is_file():
                return json.loads(meta_path.read_text(encoding="utf-8"))
        except Exception:
            return None
        return None

    @staticmethod
    def _write_meta(meta_path: Path, lock_name: str, mode: str, operation: str) -> None:
        pid = os.getpid()
        payload = {
            "lock_name": lock_name,
            "pid": pid,
            "proc_starttime": get_proc_starttime(pid),
            "boot_id": get_boot_id(),
            "hostname": socket.gethostname(),
            "mode": mode,
            "operation": operation,
            "acquired_at": datetime.now(timezone.utc).strftime("%Y-%m-%dT%H:%M:%SZ"),
        }
        tmp_path = meta_path.with_name(f".{meta_path.name}.{pid}.tmp")
        try:
            tmp_path.write_text(json.dumps(payload), encoding="utf-8")
            os.chmod(tmp_path, 0o600)
            os.replace(tmp_path, meta_path)
        except OSError:
            if tmp_path.exists():
                try:
                    tmp_path.unlink()
                except OSError:
                    pass

    @staticmethod
    def _clear_meta(meta_path: Path) -> None:
        try:
            if meta_path.exists():
                meta_path.unlink()
        except OSError:
            pass

    def inspect_locks(self) -> list[LockStatus]:
        """Inspect all lock files and identify any stale lock metadata."""
        self.config.ensure_dirs()
        statuses: list[LockStatus] = []
        for meta_path in sorted(self.config.locks_dir.glob("*.lock.meta.json")):
            lock_path = Path(str(meta_path)[: -len(".meta.json")])
            meta = self._read_meta(meta_path) or {}
            pid = meta.get("pid")
            is_held = self._probe_held(lock_path)
            is_stale = (
                not is_held
                and isinstance(pid, int)
                and not is_pid_alive(
                    pid,
                    expected_starttime=meta.get("proc_starttime"),
                    expected_boot_id=meta.get("boot_id"),
                )
            )
            statuses.append(
                LockStatus(
                    lock_name=meta.get("lock_name", lock_path.stem),
                    lock_path=lock_path,
                    pid=pid if isinstance(pid, int) else None,
                    mode=meta.get("mode"),
                    operation=meta.get("operation"),
                    acquired_at=meta.get("acquired_at"),
                    is_held=is_held,
                    is_stale=is_stale,
                )
            )
        return statuses

    def recover_stale_locks(self) -> list[str]:
        """Clean up stale lock metadata left by crashed processes (not live locks)."""
        recovered: list[str] = []
        for status in self.inspect_locks():
            if not status.is_held:
                # Re-check non-blocking exclusive flock before removing stale metadata
                fd = os.open(status.lock_path, os.O_CREAT | os.O_RDWR, 0o600)
                try:
                    fcntl.flock(fd, fcntl.LOCK_EX | fcntl.LOCK_NB)
                except OSError:
                    continue
                else:
                    try:
                        meta_path = Path(f"{status.lock_path}.meta.json")
                        if meta_path.exists():
                            meta_path.unlink()
                        recovered.append(status.lock_name)
                    finally:
                        fcntl.flock(fd, fcntl.LOCK_UN)
                finally:
                    os.close(fd)
        return recovered

    @staticmethod
    def _probe_held(lock_path: Path) -> bool:
        if not lock_path.exists():
            return False
        fd = os.open(lock_path, os.O_RDWR)
        try:
            fcntl.flock(fd, fcntl.LOCK_EX | fcntl.LOCK_NB)
        except OSError as exc:
            if exc.errno in (errno.EACCES, errno.EAGAIN, errno.EWOULDBLOCK):
                return True
            return False
        else:
            fcntl.flock(fd, fcntl.LOCK_UN)
            return False
        finally:
            os.close(fd)
