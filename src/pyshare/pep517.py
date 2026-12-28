"""Host-side PEP 517 subprocess dispatcher with strict control/log separation."""

from __future__ import annotations

import json
import os
import signal
import subprocess
import threading
from dataclasses import dataclass
from pathlib import Path
from typing import Any

from pyshare.exceptions import BuildBackendError, BuildTimeoutError

SUPPORTED_HOOKS = frozenset(
    {
        "get_requires_for_build_wheel",
        "prepare_metadata_for_build_wheel",
        "build_wheel",
        "get_requires_for_build_sdist",
        "build_sdist",
    }
)

DEFAULT_HOOK_TIMEOUT_SECONDS = 300.0
_WORKER_SCRIPT = Path(__file__).resolve().with_name("_pep517_worker.py")

_SAFE_PASSTHROUGH_ENV_VARS = (
    "PATH",
    "LANG",
    "LC_ALL",
    "LC_CTYPE",
    "TERM",
    "CC",
    "CXX",
    "AR",
    "LD",
    "CFLAGS",
    "CXXFLAGS",
    "LDFLAGS",
    "PKG_CONFIG_PATH",
    "SOURCE_DATE_EPOCH",
    "MAKEFLAGS",
    "CMAKE_BUILD_PARALLEL_LEVEL",
    "CARGO_BUILD_JOBS",
)


@dataclass(frozen=True)
class Pep517HookResult:
    """Structured result returned by executing one PEP 517 backend hook."""

    hook: str
    result: Any
    hook_missing: bool
    stdout: str
    stderr: str
    returncode: int


def build_sanitized_subprocess_env(
    *,
    home_dir: Path,
    tmp_dir: Path,
    offline: bool = False,
    extra_env: dict[str, str] | None = None,
) -> dict[str, str]:
    """Construct an allowlisted subprocess environment free of user secrets and PYTHONPATH."""
    env: dict[str, str] = {}
    for key in _SAFE_PASSTHROUGH_ENV_VARS:
        val = os.environ.get(key)
        if val is not None:
            env[key] = val

    env.setdefault("PATH", "/usr/local/bin:/usr/bin:/bin")
    env["HOME"] = str(home_dir)
    env["TMPDIR"] = str(tmp_dir)
    env["TEMP"] = str(tmp_dir)
    env["TMP"] = str(tmp_dir)
    env["PYTHONNOUSERSITE"] = "1"
    env["PYTHONDONTWRITEBYTECODE"] = "1"
    env["PYTHONUTF8"] = "1"
    if offline:
        env["PIP_NO_INDEX"] = "1"

    if extra_env:
        for k, v in extra_env.items():
            if not k.startswith("PYTHON") or k in ("PYTHONNOUSERSITE", "PYTHONDONTWRITEBYTECODE", "PYTHONUTF8"):
                env[k] = v
    return env


def run_pep517_hook(
    *,
    python_executable: Path,
    source_dir: Path,
    build_backend: str,
    hook: str,
    backend_path: tuple[str, ...] | list[str] = (),
    config_settings: dict[str, Any] | None = None,
    wheel_directory: Path | None = None,
    metadata_directory: Path | None = None,
    sdist_directory: Path | None = None,
    home_dir: Path | None = None,
    tmp_dir: Path | None = None,
    timeout: float = DEFAULT_HOOK_TIMEOUT_SECONDS,
    offline: bool = False,
    isolated_interpreter: bool = True,
    extra_env: dict[str, str] | None = None,
) -> Pep517HookResult:
    """Execute a PEP 517 backend hook in an isolated subprocess with separate JSON control FD."""
    if hook not in SUPPORTED_HOOKS:
        if "editable" in hook:
            raise BuildBackendError(
                f"PEP 660 hook '{hook}' is reserved for P3.3 and disabled in P3.2a.",
                hook=hook,
                error_type="UnsupportedHookError",
            )
        raise BuildBackendError(
            f"Unsupported PEP 517 hook: {hook!r}",
            hook=hook,
            error_type="UnsupportedHookError",
        )

    src_resolved = source_dir.resolve()
    if not src_resolved.is_dir():
        raise BuildBackendError(f"Source directory does not exist: {source_dir}", hook=hook)

    request_payload: dict[str, Any] = {
        "hook": hook,
        "source_dir": str(src_resolved),
        "build_backend": build_backend,
        "backend_path": list(backend_path),
        "config_settings": config_settings,
    }
    if wheel_directory is not None:
        request_payload["wheel_directory"] = str(wheel_directory)
    if metadata_directory is not None:
        request_payload["metadata_directory"] = str(metadata_directory)
    if sdist_directory is not None:
        request_payload["sdist_directory"] = str(sdist_directory)

    req_bytes = json.dumps(request_payload, separators=(",", ":")).encode("utf-8")

    eff_tmp = tmp_dir or src_resolved
    eff_home = home_dir or eff_tmp
    sub_env = build_sanitized_subprocess_env(
        home_dir=eff_home,
        tmp_dir=eff_tmp,
        offline=offline,
        extra_env=extra_env,
    )

    cmd = [str(python_executable)]
    if isolated_interpreter:
        cmd.append("-I")
    req_r, req_w = os.pipe()
    ctrl_r, ctrl_w = os.pipe()
    os.set_inheritable(req_r, True)
    os.set_inheritable(ctrl_w, True)

    cmd.extend(
        [
            str(_WORKER_SCRIPT),
            "--request-fd",
            str(req_r),
            "--control-fd",
            str(ctrl_w),
        ]
    )

    ctrl_chunks: list[bytes] = []

    def _drain_ctrl() -> None:
        try:
            with os.fdopen(ctrl_r, "rb") as cf:
                while True:
                    chunk = cf.read(65536)
                    if not chunk:
                        break
                    ctrl_chunks.append(chunk)
        except OSError:
            pass

    proc: subprocess.Popen[str] | None = None
    ctrl_thread = threading.Thread(target=_drain_ctrl, daemon=True)
    ctrl_thread_started = False
    req_w_closed = False
    stdout_text = ""
    stderr_text = ""
    write_error: OSError | None = None

    def _safe_close(fd: int) -> None:
        try:
            os.close(fd)
        except OSError:
            pass

    try:
        try:
            proc = subprocess.Popen(
                cmd,
                cwd=str(src_resolved),
                env=sub_env,
                stdin=subprocess.DEVNULL,
                stdout=subprocess.PIPE,
                stderr=subprocess.PIPE,
                text=True,
                encoding="utf-8",
                errors="replace",
                pass_fds=(req_r, ctrl_w),
                start_new_session=True,
            )
        except OSError as exc:
            for fd in (req_r, req_w, ctrl_r, ctrl_w):
                _safe_close(fd)
            raise BuildBackendError(
                f"Failed starting PEP 517 worker with '{python_executable}': {exc}",
                hook=hook,
            ) from exc

        # Close child-owned endpoints in parent before starting control reader
        _safe_close(req_r)
        _safe_close(ctrl_w)

        ctrl_thread.start()
        ctrl_thread_started = True

        try:
            view = memoryview(req_bytes)
            written_total = 0
            while written_total < len(view):
                n = os.write(req_w, view[written_total:])
                written_total += n
        except BrokenPipeError as exc:
            write_error = exc
        except OSError as exc:
            write_error = exc
        finally:
            _safe_close(req_w)
            req_w_closed = True

        try:
            stdout_text, stderr_text = proc.communicate(timeout=timeout)
        except subprocess.TimeoutExpired as exc:
            try:
                os.killpg(proc.pid, signal.SIGKILL)
            except ProcessLookupError:
                pass
            except OSError:
                proc.kill()
            out_after, err_after = proc.communicate()
            ctrl_thread.join(timeout=2.0)
            raise BuildTimeoutError(
                f"PEP 517 hook '{hook}' timed out after {timeout}s for backend '{build_backend}'.",
                hook=hook,
                timeout_seconds=timeout,
                stdout=(
                    out_after
                    or (
                        exc.stdout.decode("utf-8", errors="replace")
                        if isinstance(exc.stdout, bytes)
                        else (exc.stdout or "")
                    )
                ),
                stderr=(
                    err_after
                    or (
                        exc.stderr.decode("utf-8", errors="replace")
                        if isinstance(exc.stderr, bytes)
                        else (exc.stderr or "")
                    )
                ),
            ) from exc

        ctrl_thread.join(timeout=5.0)
    finally:
        if not req_w_closed:
            _safe_close(req_w)
        if not ctrl_thread_started:
            _safe_close(ctrl_r)
        if proc is not None and proc.poll() is None:
            try:
                os.killpg(proc.pid, signal.SIGKILL)
            except OSError:
                try:
                    proc.kill()
                except OSError:
                    pass
            try:
                proc.wait(timeout=2.0)
            except Exception:
                pass
        if ctrl_thread_started and ctrl_thread.is_alive():
            ctrl_thread.join(timeout=1.0)

    raw_ctrl = b"".join(ctrl_chunks).decode("utf-8", errors="replace").strip()

    if not raw_ctrl:
        early_hint = (
            f" (request pipe write failed: {type(write_error).__name__})"
            if write_error is not None
            else ""
        )
        raise BuildBackendError(
            f"PEP 517 backend '{build_backend}' exited with code {proc.returncode} "
            f"without returning control response for hook '{hook}'{early_hint}.",
            hook=hook,
            error_type=type(write_error).__name__ if write_error is not None else "WorkerExitError",
            returncode=proc.returncode,
            stdout=stdout_text,
            stderr=stderr_text,
        )

    try:
        ctrl_payload = json.loads(raw_ctrl)
    except json.JSONDecodeError as exc:
        raise BuildBackendError(
            f"Malformed control channel response from PEP 517 worker for '{hook}': {exc}",
            hook=hook,
            returncode=proc.returncode,
            stdout=stdout_text,
            stderr=stderr_text,
        ) from exc

    if not ctrl_payload.get("ok") or proc.returncode != 0:
        err_type = str(ctrl_payload.get("error_type") or "BackendError")
        msg = str(
            ctrl_payload.get("message")
            or f"PEP 517 hook '{hook}' failed with exit code {proc.returncode}"
        )
        raise BuildBackendError(
            f"{err_type}: {msg}",
            hook=hook,
            error_type=err_type,
            returncode=proc.returncode,
            stdout=stdout_text,
            stderr=stderr_text,
            backend_traceback=str(ctrl_payload.get("traceback") or ""),
        )

    return Pep517HookResult(
        hook=hook,
        result=ctrl_payload.get("result"),
        hook_missing=bool(ctrl_payload.get("hook_missing", False)),
        stdout=stdout_text,
        stderr=stderr_text,
        returncode=proc.returncode,
    )
