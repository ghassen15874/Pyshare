"""Tests for scanning and migrating existing virtual environments into PyShare."""

from __future__ import annotations

import subprocess
import sys
import venv
from pathlib import Path

import pytest

from pyshare.adopt import migrate_venv, scan_venvs
from pyshare.cli import main
from pyshare.config import PyShareConfig
from pyshare.integrity import check_integrity
from pyshare.stats import compute_storage_stats


def _populate_fake_installed_pkg(
    venv_dir: Path,
    *,
    pkg_name: str,
    version: str,
    files: dict[str, str],
    tag: str = "py3-none-any",
    entry_points: str | None = None,
) -> None:
    py_mm = f"{sys.version_info.major}.{sys.version_info.minor}"
    sp = venv_dir / "lib" / f"python{py_mm}" / "site-packages"
    sp.mkdir(parents=True, exist_ok=True)

    dist_name = pkg_name.replace("-", "_")
    dist_info = sp / f"{dist_name}-{version}.dist-info"
    dist_info.mkdir(parents=True, exist_ok=True)
    (dist_info / "METADATA").write_text(
        f"Metadata-Version: 2.1\nName: {pkg_name}\nVersion: {version}\n",
        encoding="utf-8",
    )
    (dist_info / "WHEEL").write_text(
        f"Wheel-Version: 1.0\nGenerator: test\nRoot-Is-Purelib: true\nTag: {tag}\n",
        encoding="utf-8",
    )
    record_lines: list[str] = [
        f"{dist_info.name}/METADATA,,",
        f"{dist_info.name}/WHEEL,,",
    ]
    if entry_points is not None:
        (dist_info / "entry_points.txt").write_text(entry_points, encoding="utf-8")
        record_lines.append(f"{dist_info.name}/entry_points.txt,,")

    for rel, content in files.items():
        target = sp / rel
        target.parent.mkdir(parents=True, exist_ok=True)
        target.write_text(content, encoding="utf-8")
        record_lines.append(f"{rel},,")

    # Add a __pycache__ file that should NOT be copied into the central store
    mod_top = next(iter(files)).split("/")[0]
    cache_dir = sp / mod_top / "__pycache__"
    cache_dir.mkdir(parents=True, exist_ok=True)
    (cache_dir / "__init__.cpython-314.pyc").write_bytes(b"pyc-bytes")
    record_lines.append(f"{mod_top}/__pycache__/__init__.cpython-314.pyc,,")

    (dist_info / "RECORD").write_text("\n".join(record_lines) + "\n", encoding="utf-8")


def test_scan_and_migrate_deduplicates_and_deletes_old_venvs(
    tmp_path: Path,
    monkeypatch: pytest.MonkeyPatch,
    config: PyShareConfig,
) -> None:
    workspace = tmp_path / "work"
    proj_a = workspace / "group1" / "api"
    proj_b = workspace / "group2" / "api"  # Same leaf name to test disambiguation!
    tool_venv = workspace / ".hf-cli" / "venv"

    for p in (proj_a / "venv", proj_b / ".venv", tool_venv):
        venv.EnvBuilder(with_pip=False, symlinks=True).create(p)

    _populate_fake_installed_pkg(
        proj_a / "venv",
        pkg_name="shared-req",
        version="2.32.4",
        files={"shared_req/__init__.py": "VER = '2.32.4'\n"},
    )
    _populate_fake_installed_pkg(
        proj_a / "venv",
        pkg_name="app-a",
        version="1.0.0",
        files={"app_a/__init__.py": "def run(): return 'a'\n"},
        entry_points="[console_scripts]\nappa = app_a:run\n",
    )
    _populate_fake_installed_pkg(
        proj_b / ".venv",
        pkg_name="shared-req",
        version="2.32.4",
        files={"shared_req/__init__.py": "VER = '2.32.4'\n"},
    )

    discovered = scan_venvs(workspace, config=config)
    assert [v.venv_path for v in discovered] == [
        proj_a / "venv",
        proj_b / ".venv",
    ]

    res_a = migrate_venv(config, proj_a / "venv", delete_old=True)
    assert res_a.deleted_old is True
    assert not (proj_a / "venv").exists()
    assert res_a.stored_count == 2
    assert res_a.reused_count == 0

    res_b = migrate_venv(config, proj_b / ".venv", delete_old=True)
    assert res_b.deleted_old is True
    assert not (proj_b / ".venv").exists()
    assert res_b.project.name != res_a.project.name
    assert res_b.stored_count == 0
    assert res_b.reused_count == 1

    # Verify new PyShare environments import cleanly
    out_a = subprocess.run(
        [res_a.project.python_executable, "-c", "import shared_req, app_a; print(shared_req.VER, app_a.run())"],
        capture_output=True,
        text=True,
        check=True,
    )
    assert out_a.stdout.strip() == "2.32.4 a"

    # Verify storage savings & integrity
    from pyshare.db import RegistryDB

    db = RegistryDB(config)
    st = compute_storage_stats(config, db)
    assert st.shared_package_count == 1
    assert st.saved_bytes > 0
    assert check_integrity(config, db).ok


def test_cli_scan_and_migrate_scan(
    tmp_path: Path,
    monkeypatch: pytest.MonkeyPatch,
    pyshare_home: Path,
) -> None:
    proj = tmp_path / "cli-mig"
    venv.EnvBuilder(with_pip=False, symlinks=True).create(proj / "venv")
    _populate_fake_installed_pkg(
        proj / "venv",
        pkg_name="solo-lib",
        version="0.5.0",
        files={"solo_lib/__init__.py": "OK = 1\n"},
    )

    assert main(["scan", str(tmp_path)]) == 0
    assert main(["migrate", str(tmp_path), "--scan", "--delete-old"]) == 0
    assert not (proj / "venv").exists()
    assert (proj / "pyshare.json").is_file()
    assert (proj / "pyshare.lock").is_file()
