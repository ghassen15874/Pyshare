"""Shared pytest fixtures and synthetic wheel builders for PyShare tests."""

from __future__ import annotations

import hashlib
import os
import shutil
import sys
import sysconfig
import tempfile
import zipfile
from pathlib import Path
from typing import Callable

import pytest

from pyshare.config import PyShareConfig, get_config
from pyshare.env import (
    ProbedInterpreter,
    detect_virtualenv_cfg,
    probe_interpreter,
    resolve_virtualenv_base_candidates,
)

_MANAGED_TEST_TMP_RUN: Path | None = None
_CREATED_TMP_PARENT: bool = False


def resolve_base_interpreter(candidate: str | Path | None = None) -> Path:
    """Resolve and validate the non-virtualenv base Python executable behind candidate/sys.executable."""
    target = Path(candidate) if candidate is not None else Path(sys.executable)
    target_mm = (
        f"{sys.version_info.major}.{sys.version_info.minor}"
        if candidate is None
        else None
    )

    candidates: list[Path] = []
    cfg_path = detect_virtualenv_cfg(target)
    if cfg_path is not None:
        candidates.extend(
            resolve_virtualenv_base_candidates(cfg_path, exe_name=target.name)
        )

    if candidate is None:
        base_exe = getattr(sys, "_base_executable", None)
        if base_exe:
            candidates.append(Path(base_exe))
        for bp_raw in (sys.base_prefix, sysconfig.get_config_var("prefix")):
            if bp_raw:
                bp = Path(bp_raw)
                candidates.extend(
                    [
                        bp / "bin" / f"python{sys.version_info.major}.{sys.version_info.minor}",
                        bp / "bin" / "python3",
                    ]
                )

    candidates.append(target)

    seen: set[Path] = set()
    for cand in candidates:
        try:
            resolved = cand.expanduser().resolve()
        except OSError:
            continue
        if resolved in seen or not resolved.is_file() or not os.access(resolved, os.X_OK):
            continue
        seen.add(resolved)
        if detect_virtualenv_cfg(resolved) is not None:
            continue
        probed = probe_interpreter(resolved)
        if probed.is_virtualenv:
            continue
        if target_mm is not None and probed.major_minor != target_mm:
            continue
        return Path(probed.canonical_path)

    raise RuntimeError(f"Could not resolve a valid non-virtualenv base Python interpreter from '{target}'")


def native_cp_tag_for(probed: ProbedInterpreter) -> str:
    """Return a concrete CPython manylinux wheel tag compatible with probed interpreter."""
    cp = f"cp{probed.major_minor.replace('.', '')}"
    arch = probed.architecture or "x86_64"
    for tag in probed.supported_tags:
        if tag.startswith(f"{cp}-{cp}-manylinux_") and tag.endswith(f"_{arch}"):
            if "2_28" in tag or "2_17" in tag:
                return tag
    for tag in probed.supported_tags:
        if tag.startswith(f"{cp}-{cp}-manylinux_") and tag.endswith(f"_{arch}"):
            return tag
    return f"{cp}-{cp}-manylinux_2_28_{arch}"


def _host_base_candidates() -> list[Path]:
    home = Path.home()
    paths: list[Path] = [
        Path("/usr/bin/python3.14"),
        Path("/usr/bin/python3.13"),
        home / ".local" / "bin" / "python3.13",
    ]
    uv_root = home / ".local" / "share" / "uv" / "python"
    if uv_root.is_dir():
        for sub in sorted(uv_root.iterdir(), reverse=True):
            for name in ("python3.14", "python3.13", "python3.12"):
                p = sub / "bin" / name
                if p.is_file():
                    paths.append(p)
    return paths


def find_base_interpreter_for_minor(major_minor: str) -> Path | None:
    """Locate and validate a host non-virtualenv base interpreter with exact major.minor."""
    try:
        cur_base = resolve_base_interpreter()
        cur_probe = probe_interpreter(cur_base)
        if cur_probe.major_minor == major_minor:
            return Path(cur_probe.canonical_path)
    except Exception:
        pass

    for cand in _host_base_candidates():
        if not cand.is_file() or not os.access(cand, os.X_OK):
            continue
        if detect_virtualenv_cfg(cand) is not None:
            continue
        try:
            probed = probe_interpreter(cand)
        except Exception:
            continue
        if not probed.is_virtualenv and probed.major_minor == major_minor:
            return Path(probed.canonical_path)
    return None


def find_alternate_base_interpreter(exclude_major_minor: str) -> Path:
    """Find a validated non-virtualenv host interpreter with a different major.minor version."""
    for cand in _host_base_candidates():
        if not cand.is_file() or not os.access(cand, os.X_OK):
            continue
        if detect_virtualenv_cfg(cand) is not None:
            continue
        try:
            probed = probe_interpreter(cand)
        except Exception:
            continue
        if not probed.is_virtualenv and probed.major_minor != exclude_major_minor:
            return Path(probed.canonical_path)
    raise RuntimeError(
        f"Expected an alternate Python != {exclude_major_minor} on host for multi-version compatibility testing"
    )


def _rmtree_force(root: Path) -> None:
    """Recursively remove test temp trees, clearing read-only store permissions safely."""
    if not root.exists():
        return
    for cur_root, _dirs, files in os.walk(root, followlinks=False):
        try:
            os.chmod(cur_root, 0o700)
        except OSError:
            pass
        for fname in files:
            fp = Path(cur_root) / fname
            if not fp.is_symlink():
                try:
                    os.chmod(fp, 0o600)
                except OSError:
                    pass
    shutil.rmtree(root, ignore_errors=True)


def pytest_configure(config: pytest.Config) -> None:
    """Isolate test temporary storage under $HOME/.pyshare/tmp instead of /tmp."""
    global _MANAGED_TEST_TMP_RUN, _CREATED_TMP_PARENT
    explicit_basetemp = getattr(config.option, "basetemp", None)
    tmp_root = Path(
        os.environ.get("PYSHARE_TEST_TMPDIR") or (Path.home() / ".pyshare" / "tmp")
    ).expanduser()
    existed_before = tmp_root.exists()
    tmp_root.mkdir(parents=True, exist_ok=True)
    _CREATED_TMP_PARENT = not existed_before

    run_dir = Path(
        tempfile.mkdtemp(prefix=f"pytest-run-{os.getpid()}-", dir=str(tmp_root))
    )
    _MANAGED_TEST_TMP_RUN = run_dir

    os.environ["TMPDIR"] = str(run_dir)
    tempfile.tempdir = str(run_dir)
    if not explicit_basetemp:
        config.option.basetemp = str(run_dir / "basetemp")


def pytest_sessionfinish(session: pytest.Session, exitstatus: int) -> None:
    """Clean up per-run temporary test directories after successful test runs."""
    global _MANAGED_TEST_TMP_RUN, _CREATED_TMP_PARENT
    if _MANAGED_TEST_TMP_RUN is not None and exitstatus == 0:
        parent = _MANAGED_TEST_TMP_RUN.parent
        _rmtree_force(_MANAGED_TEST_TMP_RUN)
        if _CREATED_TMP_PARENT and parent.exists():
            try:
                if not any(parent.iterdir()):
                    parent.rmdir()
            except OSError:
                pass
    _MANAGED_TEST_TMP_RUN = None


@pytest.fixture()
def pyshare_home(tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> Path:
    home = tmp_path / "pyshare_home"
    monkeypatch.setenv("PYSHARE_HOME", str(home))
    return home


@pytest.fixture()
def config(pyshare_home: Path) -> PyShareConfig:
    cfg = get_config(pyshare_home)
    cfg.ensure_dirs()
    return cfg


@pytest.fixture()
def wheelhouse(tmp_path: Path) -> Path:
    wh = tmp_path / "wheelhouse"
    wh.mkdir(parents=True, exist_ok=True)
    return wh


def _sha256_b64_nopad(data: bytes) -> str:
    import base64

    digest = hashlib.sha256(data).digest()
    return base64.urlsafe_b64encode(digest).rstrip(b"=").decode("ascii")


@pytest.fixture()
def build_wheel(wheelhouse: Path) -> Callable[..., Path]:
    """Create a synthetic PEP 427 wheel inside wheelhouse."""

    def _build(
        name: str,
        version: str,
        *,
        tag: str = "py3-none-any",
        requires_dist: list[str] | None = None,
        files: dict[str, bytes | str] | None = None,
        extra_entries: dict[str, bytes | str] | None = None,
        entry_points: str | None = None,
        wheel_version: str = "1.0",
        root_is_purelib: bool = True,
        include_wheel_file: bool = True,
        dest_dir: Path | None = None,
    ) -> Path:
        dist_name = name.replace("-", "_")
        pkg_mod = dist_name
        whl_name = f"{dist_name}-{version}-{tag}.whl"
        out_dir = dest_dir or wheelhouse
        out_dir.mkdir(parents=True, exist_ok=True)
        whl_path = out_dir / whl_name

        dist_info = f"{dist_name}-{version}.dist-info"
        meta_lines = [
            "Metadata-Version: 2.1",
            f"Name: {name}",
            f"Version: {version}",
        ]
        for req in requires_dist or []:
            meta_lines.append(f"Requires-Dist: {req}")
        metadata_bytes = ("\n".join(meta_lines) + "\n").encode("utf-8")

        wheel_lines = [
            f"Wheel-Version: {wheel_version}",
            "Generator: pyshare-test-builder",
            f"Root-Is-Purelib: {'true' if root_is_purelib else 'false'}",
            f"Tag: {tag}",
        ]
        wheel_bytes = ("\n".join(wheel_lines) + "\n").encode("utf-8")

        entries: dict[str, bytes] = {}
        if files is None:
            entries[f"{pkg_mod}/__init__.py"] = (
                f'__version__ = "{version}"\nNAME = "{name}"\n'
            ).encode("utf-8")
        else:
            for rel, content in files.items():
                entries[rel] = (
                    content.encode("utf-8") if isinstance(content, str) else content
                )

        for rel, content in (extra_entries or {}).items():
            entries[rel] = (
                content.encode("utf-8") if isinstance(content, str) else content
            )

        entries[f"{dist_info}/METADATA"] = metadata_bytes
        if include_wheel_file:
            entries[f"{dist_info}/WHEEL"] = wheel_bytes
        if entry_points is not None:
            entries[f"{dist_info}/entry_points.txt"] = entry_points.encode("utf-8")

        record_lines = []
        for path, payload in entries.items():
            record_lines.append(
                f"{path},sha256={_sha256_b64_nopad(payload)},{len(payload)}"
            )
        record_lines.append(f"{dist_info}/RECORD,,")
        entries[f"{dist_info}/RECORD"] = ("\n".join(record_lines) + "\n").encode(
            "utf-8"
        )

        with zipfile.ZipFile(whl_path, "w") as zf:
            for path, payload in entries.items():
                zi = zipfile.ZipInfo(path)
                if path.endswith(".sh") or "/scripts/" in path:
                    zi.external_attr = 0o100755 << 16
                else:
                    zi.external_attr = 0o100644 << 16
                zf.writestr(zi, payload)

        return whl_path

    return _build
