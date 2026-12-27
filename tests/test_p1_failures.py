"""P1 tests for installation failures, rollback preservation, and mutability isolation."""

from __future__ import annotations

import errno
import json
import os
import sqlite3
import subprocess
import zipfile
from pathlib import Path

import pytest

from pyshare.config import LOCKFILE_FILENAME, MANIFEST_FILENAME, PyShareConfig
from pyshare.exceptions import (
    DependencyResolutionError,
    LinkError,
    UnsupportedWheelLayoutError,
    WheelError,
)
from pyshare.integrity import check_integrity
from pyshare.project import ProjectManager
from pyshare.wheel import compute_sha256


def test_failed_download_leaves_env_and_cache_clean(
    tmp_path: Path,
    monkeypatch: pytest.MonkeyPatch,
    config: PyShareConfig,
    wheelhouse: Path,
    build_wheel,
) -> None:
    monkeypatch.chdir(tmp_path)
    build_wheel("good-pkg", "1.0.0")

    mgr = ProjectManager(config)
    proj = mgr.create_project("dl-fail")
    mgr.install(proj, ["good-pkg==1.0.0"], find_links=[str(wheelhouse)], no_index=True)

    with pytest.raises(DependencyResolutionError):
        mgr.install(
            proj,
            ["nonexistent-pkg-xyz==9.9.9"],
            find_links=[str(wheelhouse)],
            no_index=True,
        )

    pkgs = mgr.db.get_project_packages(proj.id)
    assert [(p.store_package.name, p.store_package.version) for p in pkgs] == [
        ("good-pkg", "1.0.0")
    ]
    assert list(config.tmp_dir.iterdir()) == []
    assert check_integrity(config, mgr.db).ok


def test_corrupt_and_malicious_wheels_rejected(
    tmp_path: Path,
    config: PyShareConfig,
) -> None:
    mgr = ProjectManager(config)

    # 1. Truncated / non-zip wheel
    bad_zip = tmp_path / "broken-1.0.0-py3-none-any.whl"
    bad_zip.write_bytes(b"not a zip file")
    with pytest.raises(WheelError, match="Corrupt wheel"):
        mgr.store.ingest_wheel(bad_zip)

    # 2. Duplicate zip member entry
    dup_whl = tmp_path / "duppkg-1.0.0-py3-none-any.whl"
    with zipfile.ZipFile(dup_whl, "w") as zf:
        zf.writestr("duppkg/__init__.py", "A = 1\n")
        zf.writestr("duppkg/__init__.py", "A = 2\n")
        zf.writestr("duppkg-1.0.0.dist-info/METADATA", "Name: duppkg\nVersion: 1.0.0\n")
        zf.writestr("duppkg-1.0.0.dist-info/WHEEL", "Wheel-Version: 1.0\nTag: py3-none-any\n")
    with pytest.raises(WheelError, match="Duplicate entry"):
        mgr.store.ingest_wheel(dup_whl)

    # 3. Setuid permission bits in wheel entry
    suid_whl = tmp_path / "suidpkg-1.0.0-py3-none-any.whl"
    with zipfile.ZipFile(suid_whl, "w") as zf:
        zi = zipfile.ZipInfo("suidpkg/__init__.py")
        zi.external_attr = 0o104755 << 16
        zf.writestr(zi, "X = 1\n")
        zf.writestr("suidpkg-1.0.0.dist-info/METADATA", "Name: suidpkg\nVersion: 1.0.0\n")
        zf.writestr("suidpkg-1.0.0.dist-info/WHEEL", "Wheel-Version: 1.0\nTag: py3-none-any\n")
    with pytest.raises(WheelError, match="special permission"):
        mgr.store.ingest_wheel(suid_whl)

    # 4. FIFO special file type in wheel entry
    fifo_whl = tmp_path / "fifopkg-1.0.0-py3-none-any.whl"
    with zipfile.ZipFile(fifo_whl, "w") as zf:
        zi = zipfile.ZipInfo("fifopkg/pipe")
        zi.external_attr = 0o010644 << 16
        zf.writestr(zi, "")
        zf.writestr("fifopkg-1.0.0.dist-info/METADATA", "Name: fifopkg\nVersion: 1.0.0\n")
        zf.writestr("fifopkg-1.0.0.dist-info/WHEEL", "Wheel-Version: 1.0\nTag: py3-none-any\n")
    with pytest.raises(UnsupportedWheelLayoutError, match="entry type"):
        mgr.store.ingest_wheel(fifo_whl)

    assert list(mgr.db.list_store_packages()) == []
    assert list(config.tmp_dir.iterdir()) == []


def test_disk_full_during_manifest_write_rolls_back_db_and_env(
    tmp_path: Path,
    monkeypatch: pytest.MonkeyPatch,
    config: PyShareConfig,
    wheelhouse: Path,
    build_wheel,
) -> None:
    monkeypatch.chdir(tmp_path)
    build_wheel("base-pkg", "1.0.0")
    build_wheel("shared-pkg", "1.0.0")
    build_wheel("new-pkg", "1.0.0")

    mgr = ProjectManager(config)
    proj_other = mgr.create_project("other-proj")
    mgr.install(proj_other, ["shared-pkg==1.0.0"], find_links=[str(wheelhouse)], no_index=True)

    proj = mgr.create_project("diskfull-proj")
    mgr.install(
        proj,
        ["base-pkg==1.0.0", "shared-pkg==1.0.0"],
        find_links=[str(wheelhouse)],
        no_index=True,
    )

    import pyshare.project as project_mod

    orig_write = project_mod._atomic_write_json

    def fail_enospc(path: Path, payload: dict) -> None:
        if path.name == MANIFEST_FILENAME:
            raise OSError(errno.ENOSPC, "No space left on device")
        orig_write(path, payload)

    monkeypatch.setattr(project_mod, "_atomic_write_json", fail_enospc)

    with pytest.raises(OSError, match="No space left"):
        mgr.install(proj, ["new-pkg==1.0.0"], find_links=[str(wheelhouse)], no_index=True)

    # DB, env, manifest, and lockfile remain consistent at the pre-failure state
    installed = {p.store_package.name for p in mgr.db.get_project_packages(proj.id)}
    assert installed == {"base-pkg", "shared-pkg"}
    manifest = json.loads((Path(proj.project_dir) / MANIFEST_FILENAME).read_text(encoding="utf-8"))
    assert set(manifest["dependencies"]) == {"base-pkg==1.0.0", "shared-pkg==1.0.0"}
    assert check_integrity(config, mgr.db).ok
    # Other project's shared package was untouched
    assert {p.store_package.name for p in mgr.db.get_project_packages(proj_other.id)} == {"shared-pkg"}


def test_registry_failure_and_link_failure_rollback(
    tmp_path: Path,
    monkeypatch: pytest.MonkeyPatch,
    config: PyShareConfig,
    wheelhouse: Path,
    build_wheel,
) -> None:
    monkeypatch.chdir(tmp_path)
    build_wheel("keep-a", "1.0.0")
    build_wheel("add-b", "1.0.0")
    build_wheel("collide-c", "1.0.0", files={"keep_a/__init__.py": "CONFLICT = True\n"})

    mgr = ProjectManager(config)
    proj = mgr.create_project("rb-proj")
    mgr.install(proj, ["keep-a==1.0.0"], find_links=[str(wheelhouse)], no_index=True)

    # 1. Link creation failure on conflicting destination rolls back add-b and keeps keep-a
    with pytest.raises(LinkError, match="Destination conflict"):
        mgr.install(
            proj,
            ["add-b==1.0.0", "collide-c==1.0.0"],
            find_links=[str(wheelhouse)],
            no_index=True,
        )
    assert {p.store_package.name for p in mgr.db.get_project_packages(proj.id)} == {"keep-a"}
    assert check_integrity(config, mgr.db).ok

    # 2. Registry update failure rolls back newly linked env files
    def fail_db_replace(*_args, **_kwargs):
        raise sqlite3.OperationalError("simulated DB failure")

    monkeypatch.setattr(mgr.db, "replace_project_packages", fail_db_replace)
    with pytest.raises(sqlite3.OperationalError, match="simulated DB failure"):
        mgr.install(proj, ["add-b==1.0.0"], find_links=[str(wheelhouse)], no_index=True)

    monkeypatch.undo()
    assert {p.store_package.name for p in mgr.db.get_project_packages(proj.id)} == {"keep-a"}
    py_mm = ".".join(proj.python_version.split(".")[:2])
    site_pkg = Path(proj.env_path) / "lib" / f"python{py_mm}" / "site-packages"
    assert not (site_pkg / "add_b").exists()
    assert check_integrity(config, mgr.db).ok


def test_package_write_into_install_dir_cannot_corrupt_store(
    tmp_path: Path,
    monkeypatch: pytest.MonkeyPatch,
    config: PyShareConfig,
    wheelhouse: Path,
    build_wheel,
) -> None:
    """Packages trying to overwrite shipped files are blocked; new runtime files stay in venv."""
    monkeypatch.chdir(tmp_path)
    build_wheel(
        "stateful-pkg",
        "1.0.0",
        files={
            "stateful_pkg/__init__.py": "from pathlib import Path\nDATA = Path(__file__).with_name('state.json')\n",
            "stateful_pkg/state.json": '{"count": 0}\n',
        },
    )

    mgr = ProjectManager(config)
    pa = mgr.create_project("state-a")
    pb = mgr.create_project("state-b")
    mgr.install(pa, ["stateful-pkg==1.0.0"], find_links=[str(wheelhouse)], no_index=True)
    mgr.install(pb, ["stateful-pkg==1.0.0"], find_links=[str(wheelhouse)], no_index=True)

    sp = mgr.db.list_store_packages()[0]
    store_json = Path(sp.store_path) / "files" / "stateful_pkg" / "state.json"
    orig_sha = compute_sha256(store_json)

    if os.geteuid() != 0:
        # Attempt from Project A to overwrite shipped file through symlink must fail
        res = subprocess.run(
            [
                pa.python_executable,
                "-c",
                "import stateful_pkg\ntry:\n stateful_pkg.DATA.write_text('hacked')\n raise SystemExit(2)\nexcept PermissionError:\n print('blocked')",
            ],
            capture_output=True,
            text=True,
            check=True,
        )
        assert res.stdout.strip() == "blocked"
        assert compute_sha256(store_json) == orig_sha

    # Writing a brand-new runtime file in package dir stays inside Project A's venv only
    subprocess.run(
        [
            pa.python_executable,
            "-c",
            "from pathlib import Path; import stateful_pkg; Path(stateful_pkg.__file__).with_name('runtime_a.cache').write_text('a')",
        ],
        check=True,
    )
    py_mm_a = ".".join(pa.python_version.split(".")[:2])
    py_mm_b = ".".join(pb.python_version.split(".")[:2])
    assert (Path(pa.env_path) / "lib" / f"python{py_mm_a}" / "site-packages" / "stateful_pkg" / "runtime_a.cache").is_file()
    assert not (Path(pb.env_path) / "lib" / f"python{py_mm_b}" / "site-packages" / "stateful_pkg" / "runtime_a.cache").exists()
    assert not (Path(sp.store_path) / "files" / "stateful_pkg" / "runtime_a.cache").exists()
    assert check_integrity(config, mgr.db).ok
