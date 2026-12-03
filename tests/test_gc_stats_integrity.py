"""Tests for garbage collector, storage analyzer, and integrity checker."""

from __future__ import annotations

import os
from pathlib import Path

import pytest

from pyshare.config import PyShareConfig
from pyshare.gc import run_gc
from pyshare.integrity import check_integrity
from pyshare.project import ProjectManager
from pyshare.stats import compute_storage_stats


def test_storage_stats_and_safe_gc(
    tmp_path: Path,
    monkeypatch: pytest.MonkeyPatch,
    config: PyShareConfig,
    wheelhouse: Path,
    build_wheel,
) -> None:
    monkeypatch.chdir(tmp_path)
    big_payload = "DATA = " + repr("x" * 4096) + "\n"
    build_wheel("shared-lib", "1.0.0", files={"shared_lib/__init__.py": big_payload})
    build_wheel("only-a", "1.0.0", files={"only_a/__init__.py": big_payload})

    mgr = ProjectManager(config)
    pa = mgr.create_project("stats-a")
    pb = mgr.create_project("stats-b")
    mgr.install(pa, ["shared-lib==1.0.0", "only-a==1.0.0"], find_links=[str(wheelhouse)], no_index=True)
    mgr.install(pb, ["shared-lib==1.0.0"], find_links=[str(wheelhouse)], no_index=True)

    st = compute_storage_stats(config, mgr.db)
    assert st.project_count == 2
    assert st.store_package_count == 2
    assert st.shared_package_count == 1
    assert st.unused_package_count == 0
    assert st.saved_bytes > 0
    assert st.virtual_bytes > st.physical_bytes

    # GC refuses to remove any in-use packages
    gc_none = run_gc(config, mgr.db)
    assert len(gc_none.removed_packages) == 0

    # Removing stats-a makes only-a unused, while shared-lib remains in use by stats-b
    mgr.remove_project("stats-a")
    gc_partial = run_gc(config, mgr.db)
    assert [p.name for p in gc_partial.removed_packages] == ["only-a"]
    assert len(mgr.db.list_store_packages()) == 1

    # Removing stats-b allows GC to remove shared-lib cleanly
    mgr.remove_project("stats-b")
    gc_dry = run_gc(config, mgr.db, dry_run=True)
    assert [p.name for p in gc_dry.removed_packages] == ["shared-lib"]
    assert len(mgr.db.list_store_packages()) == 1  # dry-run did not delete

    gc_full = run_gc(config, mgr.db)
    assert [p.name for p in gc_full.removed_packages] == ["shared-lib"]
    assert len(mgr.db.list_store_packages()) == 0


def test_integrity_checker_detects_broken_links_and_tampering(
    tmp_path: Path,
    monkeypatch: pytest.MonkeyPatch,
    config: PyShareConfig,
    wheelhouse: Path,
    build_wheel,
) -> None:
    monkeypatch.chdir(tmp_path)
    build_wheel("int-lib", "1.0.0")

    mgr = ProjectManager(config)
    proj = mgr.create_project("int-proj")
    mgr.install(proj, ["int-lib==1.0.0"], find_links=[str(wheelhouse)], no_index=True)

    assert check_integrity(config, mgr.db).ok

    # 1. Break a project symlink and verify check detects it, then --repair fixes it
    py_mm = ".".join(proj.python_version.split(".")[:2])
    site_pkg = Path(proj.env_path) / "lib" / f"python{py_mm}" / "site-packages"
    target_link = site_pkg / "int_lib" / "__init__.py"
    target_link.unlink()

    report_broken = check_integrity(config, mgr.db)
    assert not report_broken.ok
    assert any(i.kind == "missing_file" and i.scope == "project" for i in report_broken.issues)

    report_fixed = check_integrity(config, mgr.db, repair=True)
    assert report_fixed.repaired_count == 1
    assert check_integrity(config, mgr.db).ok

    # 2. Tamper with a central store file and verify hash_mismatch detection
    sp = mgr.db.list_store_packages()[0]
    store_dir = Path(sp.store_path) / "files" / "int_lib"
    store_file = store_dir / "__init__.py"
    os.chmod(store_dir, 0o755)
    os.chmod(store_file, 0o644)
    store_file.write_text("# corrupted!\n", encoding="utf-8")

    report_tampered = check_integrity(config, mgr.db)
    assert not report_tampered.ok
    assert any(i.kind == "hash_mismatch" and i.scope == "store" for i in report_tampered.issues)
