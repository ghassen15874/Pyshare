"""Stdlib-only isolated subprocess worker executing PEP 517 backend hooks.

This script intentionally imports zero third-party or `pyshare.*` modules so it can
execute under `<build-env>/bin/python -I` inside any target Python >= 3.10 venv.
Control messages travel exclusively over `--control-fd`, keeping stdout and stderr
purely for human diagnostics and build logs.
"""

from __future__ import annotations

import argparse
import importlib
import inspect
import json
import os
import posixpath
import sys
import traceback
from pathlib import Path
from typing import Any

SUPPORTED_PEP517_HOOKS = frozenset(
    {
        "get_requires_for_build_wheel",
        "prepare_metadata_for_build_wheel",
        "build_wheel",
        "get_requires_for_build_sdist",
        "build_sdist",
    }
)

OPTIONAL_LIST_HOOKS = frozenset(
    {
        "get_requires_for_build_wheel",
        "get_requires_for_build_sdist",
    }
)


def _write_control_response(ctrl_fd: int, payload: dict[str, Any]) -> None:
    encoded = (json.dumps(payload, separators=(",", ":")) + "\n").encode("utf-8")
    with os.fdopen(ctrl_fd, "wb") as fh:
        fh.write(encoded)
        fh.flush()


def _validate_and_prepend_backend_paths(
    source_dir: Path, backend_paths: list[str]
) -> None:
    source_root = source_dir.resolve()
    resolved_dirs: list[str] = []
    for raw in backend_paths:
        if (
            not isinstance(raw, str)
            or not raw
            or "\x00" in raw
            or "\\" in raw
            or raw.startswith("/")
            or os.path.isabs(raw)
        ):
            raise ValueError(f"Invalid backend-path entry: {raw!r}")
        norm = posixpath.normpath(raw)
        if norm == ".." or norm.startswith("../"):
            raise ValueError(f"Path traversal in backend-path: {raw!r}")
        cand = (source_root / norm).resolve()
        if not cand.is_relative_to(source_root):
            raise ValueError(f"Symlink escape in backend-path: {raw!r}")
        if not cand.is_dir():
            raise ValueError(f"Missing backend-path directory: {raw!r}")
        resolved_dirs.append(str(cand))

    for p in reversed(resolved_dirs):
        if p not in sys.path:
            sys.path.insert(0, p)


def _load_backend(backend_spec: str) -> Any:
    mod_name, sep, attr_path = backend_spec.partition(":")
    if not mod_name:
        raise ValueError(f"Invalid build-backend spec: {backend_spec!r}")
    obj: Any = importlib.import_module(mod_name)
    if sep:
        for part in attr_path.split("."):
            if not part:
                raise ValueError(f"Invalid object path in build-backend: {backend_spec!r}")
            obj = getattr(obj, part)
    return obj


def _accepts_kw_or_param(func: Any, param_name: str) -> bool:
    try:
        sig = inspect.signature(func)
    except (ValueError, TypeError):
        return False
    for param in sig.parameters.values():
        if param.kind == inspect.Parameter.VAR_KEYWORD:
            return True
        if param.name == param_name:
            return True
    return False


def _invoke_hook(req: dict[str, Any]) -> dict[str, Any]:
    hook_name = str(req["hook"])
    if hook_name not in SUPPORTED_PEP517_HOOKS:
        if "editable" in hook_name:
            return {
                "ok": False,
                "error_type": "UnsupportedHookError",
                "message": f"PEP 660 hook '{hook_name}' is reserved for P3.3 and disabled in P3.2a.",
                "traceback": "",
            }
        return {
            "ok": False,
            "error_type": "UnsupportedHookError",
            "message": f"Unsupported PEP 517 hook: {hook_name!r}",
            "traceback": "",
        }

    source_dir = Path(str(req["source_dir"])).resolve()
    backend_paths = list(req.get("backend_path") or [])
    if backend_paths:
        _validate_and_prepend_backend_paths(source_dir, backend_paths)

    backend = _load_backend(str(req["build_backend"]))
    hook_fn = getattr(backend, hook_name, None)

    if hook_fn is None:
        if hook_name in OPTIONAL_LIST_HOOKS:
            return {"ok": True, "hook_missing": True, "result": []}
        if hook_name == "prepare_metadata_for_build_wheel":
            return {"ok": True, "hook_missing": True, "result": None}
        return {
            "ok": False,
            "error_type": "MissingHookError",
            "message": f"Build backend '{req['build_backend']}' does not implement required hook '{hook_name}'.",
            "traceback": "",
        }

    config_settings = req.get("config_settings")
    if config_settings is not None and not isinstance(config_settings, dict):
        raise ValueError("config_settings must be a dict or None.")

    if hook_name in OPTIONAL_LIST_HOOKS:
        raw_res = hook_fn(config_settings=config_settings)
        if not isinstance(raw_res, list) or not all(isinstance(x, str) for x in raw_res):
            raise TypeError(
                f"PEP 517 hook '{hook_name}' must return list[str], got {type(raw_res).__name__}"
            )
        return {"ok": True, "hook_missing": False, "result": list(raw_res)}

    if hook_name == "prepare_metadata_for_build_wheel":
        metadata_dir = str(req["metadata_directory"])
        raw_res = hook_fn(metadata_dir, config_settings=config_settings)
        if not isinstance(raw_res, str) or not raw_res:
            raise TypeError(
                f"PEP 517 hook '{hook_name}' must return non-empty directory name string"
            )
        return {"ok": True, "hook_missing": False, "result": raw_res}

    if hook_name == "build_wheel":
        wheel_dir = str(req["wheel_directory"])
        metadata_dir = req.get("metadata_directory")
        if metadata_dir is not None or _accepts_kw_or_param(hook_fn, "metadata_directory"):
            raw_res = hook_fn(
                wheel_dir,
                config_settings=config_settings,
                metadata_directory=metadata_dir,
            )
        else:
            raw_res = hook_fn(wheel_dir, config_settings=config_settings)
        if not isinstance(raw_res, str) or not raw_res:
            raise TypeError(
                "PEP 517 hook 'build_wheel' must return non-empty wheel filename string"
            )
        return {"ok": True, "hook_missing": False, "result": raw_res}

    # build_sdist
    sdist_dir = str(req["sdist_directory"])
    raw_res = hook_fn(sdist_dir, config_settings=config_settings)
    if not isinstance(raw_res, str) or not raw_res:
        raise TypeError(
            "PEP 517 hook 'build_sdist' must return non-empty sdist filename string"
        )
    return {"ok": True, "hook_missing": False, "result": raw_res}


def main(argv: list[str] | None = None) -> int:
    parser = argparse.ArgumentParser(description="PyShare PEP 517 hook worker")
    parser.add_argument("--request-fd", type=int, required=True)
    parser.add_argument("--control-fd", type=int, required=True)
    args = parser.parse_args(argv)

    # Clear FD inheritance immediately so backend-spawned child processes cannot retain
    # or write to PyShare's request or control descriptors.
    for fd in (args.request_fd, args.control_fd):
        try:
            os.set_inheritable(fd, False)
        except OSError:
            pass

    try:
        with os.fdopen(args.request_fd, "rb") as rf:
            raw_req = rf.read()
        req = json.loads(raw_req.decode("utf-8"))
        response = _invoke_hook(req)
        exit_code = 0 if response.get("ok") else 1
    except Exception as exc:
        response = {
            "ok": False,
            "error_type": type(exc).__name__,
            "message": str(exc),
            "traceback": traceback.format_exc(),
        }
        exit_code = 1

    try:
        _write_control_response(args.control_fd, response)
    except Exception:
        try:
            os.close(args.control_fd)
        except OSError:
            pass
        return 2
    return exit_code


if __name__ == "__main__":
    raise SystemExit(main())
