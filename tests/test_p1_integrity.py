"""P1 tests for central store verification, integrity detection, and orphan GC."""

from __future__ import annotations

import json
import os
import stat
from pathlib import Path

import pytest

from pyshare.config import LOCKFILE_FILENAME, PyShareConfig, STORE_META_FILENAME
from pyshare.exceptions import IntegrityError, LinkError
from pyshare.gc import run_gc
from pyshare.integrity import check_integrity
from pyshare.linker import link_package_to_env
from pyshare.project import ProjectManager, inspect_python_env


def test_store_integrity_verified_before_reuse_and_linking(
    tmp_path: Path,
    monkeypatch: pytest.MonkeyPatch,
    config: PyShareConfig,
    wheelhouse: Path,
    build_wheel,
) -> None:
    monkeypatch.chdir(tmp_path)
    build_wheel("tamper-lib", "1.0.0")

    mgr = ProjectManager(config)
    proj_a = mgr.create_project("proj-a")
    mgr.install(proj_a, ["tamper-lib==1.0.0"], find_links=[str(wheelhouse)], no_index=True)

    sp = mgr.db.list_store_packages()[0]
    store_file = Path(sp.store_path) / "files" / "tamper_lib" / "__init__.py"
    os.chmod(store_file.parent, 0o755)
    os.chmod(store_file, 0o644)
    store_file.write_text("# tampered\n", encoding="utf-8")
    os.chmod(store_file, 0o444)
    os.chmod(store_file.parent, 0o555)

    # Attempting to reuse tampered store package in Project B must fail immediately!
    proj_b = mgr.create_project("proj-b")
    with pytest.raises(IntegrityError, match="SHA-256 mismatch"):
        mgr.install(proj_b, ["tamper-lib==1.0.0"], find_links=[str(wheelhouse)], no_index=True)

    # Direct link_package_to_env also verifies hashes before linking
    env_b = inspect_python_env(Path(proj_b.env_path))
    with pytest.raises(LinkError, match="integrity mismatch"):
        link_package_to_env(sp, env_b)


def test_integrity_detects_missing_meta_extra_files_orphans_and_registry_drift(
    tmp_path: Path,
    monkeypatch: pytest.MonkeyPatch,
    config: PyShareConfig,
    wheelhouse: Path,
    build_wheel,
) -> None:
    monkeypatch.chdir(tmp_path)
    build_wheel("clean-lib", "1.0.0")

    mgr = ProjectManager(config)
    proj = mgr.create_project("int2-proj")
    mgr.install(proj, ["clean-lib==1.0.0"], find_links=[str(wheelhouse)], no_index=True)

    # 1. Unexpected extra untracked file inside store entry
    sp = mgr.db.list_store_packages()[0]
    files_dir = Path(sp.store_path) / "files"
    os.chmod(files_dir, 0o755)
    extra = files_dir / "rogue.py"
    extra.write_text("rogue = True\n", encoding="utf-8")

    rep_extra = check_integrity(config, mgr.db)
    assert not rep_extra.ok
    assert any(i.kind == "unexpected_file" for i in rep_extra.issues)
    assert any(i.kind == "writable" for i in rep_extra.issues)

    extra.unlink()
    # Repair restores writable directory mode back to 0555
    rep_fix_dir = check_integrity(config, mgr.db, repair=True)
    assert rep_fix_dir.repaired_count >= 1
    assert stat.S_IMODE(files_dir.stat().st_mode) == 0o555
    assert check_integrity(config, mgr.db).ok

    # 2. Orphaned store directory on disk (no DB record) detected by check and cleaned by gc
    orphan_dir = config.store_dir / "ghost-pkg" / "9.9.9" / "py3-none-any"
    orphan_dir.mkdir(parents=True)
    (orphan_dir / "ghost.py").write_text("ghost = 1\n", encoding="utf-8")
    os.chmod(orphan_dir / "ghost.py", 0o444)
    os.chmod(orphan_dir, 0o555)

    rep_orphan = check_integrity(config, mgr.db)
    assert not rep_orphan.ok
    assert any(i.kind == "orphaned_store_dir" for i in rep_orphan.issues)

    gc_dry = run_gc(config, mgr.db, dry_run=True)
    assert str(orphan_dir) in gc_dry.orphaned_dirs
    assert orphan_dir.exists()

    gc_real = run_gc(config, mgr.db)
    assert str(orphan_dir) in gc_real.orphaned_dirs
    assert not orphan_dir.exists()

    # 3. Replaced symlink with regular file & lockfile/projects.json drift -> check + repair
    py_mm = ".".join(proj.python_version.split(".")[:2])
    init_dst = Path(proj.env_path) / "lib" / f"python{py_mm}" / "site-packages" / "clean_lib" / "__init__.py"
    init_dst.unlink()
    init_dst.write_text("# replaced regular file\n", encoding="utf-8")
    config.projects_json_path.unlink()
    lock_path = Path(proj.project_dir) / LOCKFILE_FILENAME
    lock_data = json.loads(lock_path.read_text(encoding="utf-8"))
    lock_data["packages"] = []
    lock_path.write_text(json.dumps(lock_data), encoding="utf-8")

    rep_drift = check_integrity(config, mgr.db)
    kinds = {i.kind for i in rep_drift.issues}
    assert {"replaced_file", "registry_mismatch", "lockfile_mismatch"}.issubset(kinds)

    rep_repaired = check_integrity(config, mgr.db, repair=True)
    assert rep_repaired.repaired_count >= 3
    assert init_dst.is_symlink()
    assert check_integrity(config, mgr.db).ok

    # 4. Missing .pyshare-meta.json detected
    meta_path = Path(sp.store_path) / STORE_META_FILENAME
    os.chmod(sp.store_path, 0o755)
    meta_path.unlink()
    rep_nometa = check_integrity(config, mgr.db)
    assert not rep_nometa.ok
    assert any(i.kind == "missing_file" and i.scope == "store" for i in rep_nometa.issues)


def test_prefix_symlink_integrity_check_and_repair(
    tmp_path: Path,
    config: PyShareConfig,
) -> None:
    """Verify prefix/ symlinks (from migrated venvs) are checked and repaired properly."""
    import venv
    from pyshare.adopt import migrate_venv

    proj_dir = tmp_path / "prefix-proj"
    venv_dir = proj_dir / "venv"
    venv.EnvBuilder(with_pip=False, symlinks=True).create(venv_dir)

    py_mm = f"{os.sys.version_info.major}.{os.sys.version_info.minor}"
    sp = venv_dir / "lib" / f"python{py_mm}" / "site-packages"
    dist_info = sp / "with_prefix-1.0.0.dist-info"
    dist_info.mkdir(parents=True)
    (dist_info / "METADATA").write_text("Metadata-Version: 2.1\nName: with-prefix\nVersion: 1.0.0\n", encoding="utf-8")
    (dist_info / "WHEEL").write_text("Wheel-Version: 1.0\nRoot-Is-Purelib: true\nTag: py3-none-any\n", encoding="utf-8")
    man_file = venv_dir / "share" / "man" / "man1" / "withprefix.1"
    man_file.parent.mkdir(parents=True)
    man_file.write_text("manual\n", encoding="utf-8")
    (sp / "with_prefix").mkdir()
    (sp / "with_prefix" / "__init__.py").write_text("OK = 1\n", encoding="utf-8")
    (dist_info / "RECORD").write_text(
        f"{dist_info.name}/METADATA,,\n"
        f"{dist_info.name}/WHEEL,,\n"
        "with_prefix/__init__.py,,\n"
        "../../../share/man/man1/withprefix.1,,\n",
        encoding="utf-8",
    )

    res = migrate_venv(config, venv_dir, delete_old=True)
    mgr = ProjectManager(config)
    migrated_man = Path(res.project.env_path) / "share" / "man" / "man1" / "withprefix.1"
    assert migrated_man.is_symlink()

    # Break prefix symlink and verify check + repair restores it cleanly
    migrated_man.unlink()
    rep_broken = check_integrity(config, mgr.db)
    assert not rep_broken.ok
    assert any(i.kind == "missing_file" and "withprefix.1" in i.detail for i in rep_broken.issues)

    rep_fixed = check_integrity(config, mgr.db, repair=True)
    assert rep_fixed.repaired_count >= 1
    assert migrated_man.is_symlink()
    assert check_integrity(config, mgr.db).ok
