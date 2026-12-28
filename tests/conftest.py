"""Shared pytest fixtures and synthetic wheel builders for PyShare tests."""

from __future__ import annotations

import hashlib
import os
import shutil
import tempfile
import zipfile
from pathlib import Path
from typing import Callable

import pytest

from pyshare.config import PyShareConfig, get_config

_MANAGED_TEST_TMP_RUN: Path | None = None
_CREATED_TMP_PARENT: bool = False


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
