"""P1 tests for crash recovery across transaction boundaries and idempotency."""

from __future__ import annotations

import json
import os
import shutil
import subprocess
from pathlib import Path

import pytest

from pyshare.cli import main
from pyshare.config import LOCKFILE_FILENAME, MANIFEST_FILENAME, PyShareConfig, STORE_META_FILENAME
from pyshare.journal import TransactionJournal, recover_pending_transactions
from pyshare.linker import link_package_to_env, unlink_paths_from_env
from pyshare.project import ProjectManager, inspect_python_env
from pyshare.wheel import extract_wheel_to_store, make_writable_recursive


def test_recover_store_ingest_staged_and_committed_fs(
    config: PyShareConfig,
    build_wheel,
) -> None:
    mgr = ProjectManager(config)
    journal = TransactionJournal(config)

    # 1. Interrupted at "staged"
    whl1 = build_wheel("crash-staged", "1.0.0")
    stage_dir = config.tmp_dir / "stage-crash-staged-1.0.0-abc12345"
    (stage_dir / "files").mkdir(parents=True, exist_ok=True)
    (stage_dir / "files" / "dummy.py").write_text("x=1\n", encoding="utf-8")
    target1 = mgr.store.entry_path("crash-staged", "1.0.0", "py3-none-any")
    journal.begin(
        "store_ingest",
        "staged",
        {
            "name": "crash-staged",
            "version": "1.0.0",
            "tag_key": "py3-none-any",
            "stage_dir": str(stage_dir),
            "target_dir": str(target1),
        },
    )
    # Mark PID dead so recovery processes it
    tx_file = next(config.journal_dir.glob("store_ingest-*.json"))
    tx_data = json.loads(tx_file.read_text(encoding="utf-8"))
    tx_data["pid"] = 9999998
    tx_file.write_text(json.dumps(tx_data), encoding="utf-8")

    rep1 = recover_pending_transactions(config, mgr.db)
    assert rep1.ok
    assert any(a.kind == "store_ingest" and a.outcome == "rolled_back" for a in rep1.actions)
    assert not stage_dir.exists()
    assert mgr.db.get_store_package("crash-staged", "1.0.0", "py3-none-any") is None

    # 2. Interrupted at "committed_fs" (valid store dir on disk, DB upsert hadn't happened yet)
    whl2 = build_wheel("crash-fs", "2.0.0")
    target2 = mgr.store.entry_path("crash-fs", "2.0.0", "py3-none-any")
    extract_wheel_to_store(whl2, target2, config.tmp_dir)
    tx2 = journal.begin(
        "store_ingest",
        "committed_fs",
        {
            "name": "crash-fs",
            "version": "2.0.0",
            "tag_key": "py3-none-any",
            "stage_dir": "",
            "target_dir": str(target2),
        },
    )
    p2 = journal.path_for(tx2["tx_id"])
    d2 = json.loads(p2.read_text(encoding="utf-8"))
    d2["pid"] = 9999997
    p2.write_text(json.dumps(d2), encoding="utf-8")

    rep2 = recover_pending_transactions(config, mgr.db)
    assert rep2.ok
    assert any(a.kind == "store_ingest" and a.outcome == "rolled_forward" for a in rep2.actions)
    assert mgr.db.get_store_package("crash-fs", "2.0.0", "py3-none-any") is not None


def test_recover_project_install_rollback_and_rollforward_idempotent(
    tmp_path: Path,
    monkeypatch: pytest.MonkeyPatch,
    config: PyShareConfig,
    wheelhouse: Path,
    build_wheel,
) -> None:
    monkeypatch.chdir(tmp_path)
    build_wheel("old-lib", "1.0.0")
    build_wheel("shared-keep", "1.0.0")
    build_wheel("new-lib", "2.0.0")

    mgr = ProjectManager(config)
    proj_other = mgr.create_project("peer-proj")
    mgr.install(proj_other, ["shared-keep==1.0.0"], find_links=[str(wheelhouse)], no_index=True)

    proj = mgr.create_project("crash-proj")
    # User's own project file must NEVER be deleted by recovery
    user_file = Path(proj.project_dir) / "my_app.py"
    user_file.write_text("print('keep me')\n", encoding="utf-8")

    mgr.install(
        proj,
        ["old-lib==1.0.0", "shared-keep==1.0.0"],
        find_links=[str(wheelhouse)],
        no_index=True,
    )
    new_sp = mgr.store.ingest_wheel(wheelhouse / "new_lib-2.0.0-py3-none-any.whl")
    prev_links = mgr.db.get_project_packages(proj.id)
    prev_manifest = json.loads((Path(proj.project_dir) / MANIFEST_FILENAME).read_text(encoding="utf-8"))
    prev_lock = json.loads((Path(proj.project_dir) / LOCKFILE_FILENAME).read_text(encoding="utf-8"))
    env_info = inspect_python_env(Path(proj.env_path))

    # --- Case A: Crash mid-linking ("linking_env") ---
    # Simulate partial state: old-lib unlinked, new-lib linked, DB still has old state
    old_rec = [r for r in prev_links if r.store_package.name == "old-lib"][0]
    unlink_paths_from_env(env_info, old_rec.linked_paths)
    link_package_to_env(new_sp, env_info)

    journal = TransactionJournal(config)
    tx = journal.begin(
        "project_install",
        "linking_env",
        {
            "project_id": proj.id,
            "project_name": proj.name,
            "project_dir": proj.project_dir,
            "env_path": proj.env_path,
            "previous_links": [
                {
                    "store_package_id": r.store_package_id,
                    "store_path": r.store_package.store_path,
                    "is_direct": r.is_direct,
                    "requested_spec": r.requested_spec,
                    "linked_paths": r.linked_paths,
                }
                for r in prev_links
            ],
            "desired_links": [
                {
                    "store_package_id": r.store_package_id,
                    "store_path": r.store_package.store_path,
                    "is_direct": r.is_direct,
                    "requested_spec": r.requested_spec,
                    "requires_dist": [],
                }
                for r in prev_links
                if r.store_package.name == "shared-keep"
            ]
            + [
                {
                    "store_package_id": new_sp.id,
                    "store_path": new_sp.store_path,
                    "is_direct": True,
                    "requested_spec": "new-lib==2.0.0",
                    "requires_dist": [],
                }
            ],
            "previous_manifest": prev_manifest,
            "previous_lockfile": prev_lock,
            "desired_manifest": {
                "schema_version": 1,
                "name": proj.name,
                "python_version": proj.python_version,
                "dependencies": ["shared-keep==1.0.0", "new-lib==2.0.0"],
            },
            "desired_lockfile": prev_lock,
        },
    )
    jp = journal.path_for(tx["tx_id"])
    jd = json.loads(jp.read_text(encoding="utf-8"))
    jd["pid"] = 9999996
    jp.write_text(json.dumps(jd), encoding="utf-8")

    # Run recovery repeatedly (idempotency check)
    rep_a1 = recover_pending_transactions(config, mgr.db)
    rep_a2 = recover_pending_transactions(config, mgr.db)
    assert rep_a1.ok and rep_a2.ok
    assert any(a.outcome == "rolled_back" for a in rep_a1.actions)
    assert rep_a2.actions == []
    assert user_file.is_file()

    # old-lib and shared-keep import cleanly; new-lib was rolled back
    subprocess.run(
        [proj.python_executable, "-c", "import old_lib, shared_keep"],
        check=True,
    )
    assert not (env_info.site_packages / "new_lib").exists()

    # --- Case B: Crash after SQLite commit ("committed_db") before manifest/lockfile update ---
    shared_rec = [r for r in prev_links if r.store_package.name == "shared-keep"][0]
    mgr.db.replace_project_packages(
        proj.id,
        [
            (shared_rec.store_package_id, True, "shared-keep==1.0.0", shared_rec.linked_paths),
            (new_sp.id, True, "new-lib==2.0.0", []),
        ],
    )
    tx_b = journal.begin(
        "project_install",
        "committed_db",
        {
            "project_id": proj.id,
            "project_name": proj.name,
            "project_dir": proj.project_dir,
            "env_path": proj.env_path,
            "previous_links": [],
            "desired_links": [
                {
                    "store_package_id": shared_rec.store_package_id,
                    "store_path": shared_rec.store_package.store_path,
                    "is_direct": True,
                    "requested_spec": "shared-keep==1.0.0",
                    "requires_dist": [],
                },
                {
                    "store_package_id": new_sp.id,
                    "store_path": new_sp.store_path,
                    "is_direct": True,
                    "requested_spec": "new-lib==2.0.0",
                    "requires_dist": [],
                },
            ],
            "previous_manifest": prev_manifest,
            "previous_lockfile": prev_lock,
            "desired_manifest": {
                "schema_version": 1,
                "name": proj.name,
                "python_version": proj.python_version,
                "dependencies": ["shared-keep==1.0.0", "new-lib==2.0.0"],
            },
            "desired_lockfile": {
                "schema_version": 1,
                "project": proj.name,
                "python_version": proj.python_version,
                "generated_at": "2026-12-27T00:00:00Z",
                "packages": [
                    {
                        "name": shared_rec.store_package.name,
                        "version": shared_rec.store_package.version,
                        "tag_key": shared_rec.store_package.tag_key,
                        "wheel_filename": shared_rec.store_package.wheel_filename,
                        "wheel_sha256": shared_rec.store_package.wheel_sha256,
                        "direct": True,
                        "requested_spec": "shared-keep==1.0.0",
                        "requires_dist": [],
                    },
                    {
                        "name": new_sp.name,
                        "version": new_sp.version,
                        "tag_key": new_sp.tag_key,
                        "wheel_filename": new_sp.wheel_filename,
                        "wheel_sha256": new_sp.wheel_sha256,
                        "direct": True,
                        "requested_spec": "new-lib==2.0.0",
                        "requires_dist": [],
                    },
                ],
            },
        },
    )
    jp_b = journal.path_for(tx_b["tx_id"])
    jd_b = json.loads(jp_b.read_text(encoding="utf-8"))
    jd_b["pid"] = 9999995
    jp_b.write_text(json.dumps(jd_b), encoding="utf-8")

    assert main(["--home", str(config.home), "recover"]) == 0
    subprocess.run(
        [proj.python_executable, "-c", "import new_lib, shared_keep"],
        check=True,
    )
    updated_manifest = json.loads((Path(proj.project_dir) / MANIFEST_FILENAME).read_text(encoding="utf-8"))
    assert updated_manifest["dependencies"] == ["shared-keep==1.0.0", "new-lib==2.0.0"]
    assert user_file.is_file()


def test_recover_gc_delete_interrupted_phases(
    config: PyShareConfig,
    build_wheel,
) -> None:
    mgr = ProjectManager(config)
    journal = TransactionJournal(config)

    # 1. Interrupted GC deletion after moved_to_trash while unreferenced
    whl = build_wheel("gc-crash", "1.0.0")
    sp = mgr.store.ingest_wheel(whl)
    entry_dir = Path(sp.store_path)
    trash_dir = config.tmp_dir / "gc-trash-gc-crash-1.0.0-deadbeef"
    os.chmod(entry_dir, 0o755)
    os.replace(entry_dir, trash_dir)

    tx = journal.begin(
        "gc_delete",
        "moved_to_trash",
        {
            "store_package_id": sp.id,
            "name": sp.name,
            "version": sp.version,
            "tag_key": sp.tag_key,
            "store_path": str(entry_dir),
            "trash_path": str(trash_dir),
        },
    )
    jp = journal.path_for(tx["tx_id"])
    jd = json.loads(jp.read_text(encoding="utf-8"))
    jd["pid"] = 9999994
    jp.write_text(json.dumps(jd), encoding="utf-8")

    rep = recover_pending_transactions(config, mgr.db)
    assert rep.ok
    assert any(a.kind == "gc_delete" and a.outcome == "rolled_forward" for a in rep.actions)
    assert not trash_dir.exists()
    assert mgr.db.get_store_package("gc-crash", "1.0.0", "py3-none-any") is None

    # 2. Corrupt journal file is safely cleaned up without harming store
    (config.journal_dir / "corrupt-123.json").write_text("{truncated", encoding="utf-8")
    rep2 = recover_pending_transactions(config, mgr.db)
    assert rep2.ok
    assert any(a.kind == "corrupt" for a in rep2.actions)


def test_recover_project_remove_finishes_leftover_venv(
    tmp_path: Path,
    monkeypatch: pytest.MonkeyPatch,
    config: PyShareConfig,
) -> None:
    monkeypatch.chdir(tmp_path)
    mgr = ProjectManager(config)
    proj = mgr.create_project("rem-crash")
    env_path = Path(proj.env_path)
    assert env_path.is_dir()

    # Simulate DB row deleted, process crashed before remove_venv completed
    mgr.db.delete_project("rem-crash")
    journal = TransactionJournal(config)
    tx = journal.begin(
        "project_remove",
        "deleted_db",
        {
            "project_name": "rem-crash",
            "env_path": str(env_path),
            "project_dir": proj.project_dir,
            "delete_dir": False,
        },
    )
    jp = journal.path_for(tx["tx_id"])
    jd = json.loads(jp.read_text(encoding="utf-8"))
    jd["pid"] = 9999993
    jp.write_text(json.dumps(jd), encoding="utf-8")

    rep = recover_pending_transactions(config, mgr.db)
    assert rep.ok
    assert any(a.kind == "project_remove" and a.outcome == "rolled_forward" for a in rep.actions)
    assert not env_path.exists()
    # Project dir itself is preserved because delete_dir=False
    assert Path(proj.project_dir).is_dir()
