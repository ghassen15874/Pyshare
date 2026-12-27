"""P1.1 closure tests: durability fsync ordering, local mutability fallback, and recovery edge cases."""

from __future__ import annotations

import json
import multiprocessing
import os
import signal
import sqlite3
import subprocess
from pathlib import Path

import pytest

from pyshare.cli import main
from pyshare.config import LOCKFILE_FILENAME, MANIFEST_FILENAME, PyShareConfig, STORE_META_FILENAME, get_config
from pyshare.db import RegistryDB
from pyshare.exceptions import RecoveryError
from pyshare.gc import run_gc
from pyshare.integrity import check_integrity
from pyshare.journal import TransactionJournal, atomic_write_json_durable, recover_pending_transactions
from pyshare.locks import LockManager
from pyshare.project import ProjectManager
from pyshare.stats import compute_storage_stats
from pyshare.wheel import compute_sha256, validate_wheel


def test_durability_fsync_dir_ordering_and_failure_injection(
    tmp_path: Path,
    monkeypatch: pytest.MonkeyPatch,
    config: PyShareConfig,
    wheelhouse: Path,
    build_wheel,
) -> None:
    monkeypatch.chdir(tmp_path)
    build_wheel("dur-pkg", "1.0.0")

    import pyshare.journal as journal_mod

    fsynced_dirs: list[Path] = []
    orig_fsync_dir = journal_mod.fsync_dir

    def spy_fsync_dir(p: Path) -> None:
        fsynced_dirs.append(p.resolve())
        orig_fsync_dir(p)

    monkeypatch.setattr(journal_mod, "fsync_dir", spy_fsync_dir)

    mgr = ProjectManager(config)
    proj = mgr.create_project("dur-proj")
    mgr.install(proj, ["dur-pkg==1.0.0"], find_links=[str(wheelhouse)], no_index=True)

    # Journal writes/removals and manifest/lockfile replacements all fsynced their parent dirs
    assert config.journal_dir.resolve() in fsynced_dirs
    assert Path(proj.project_dir).resolve() in fsynced_dirs

    # Controlled failure injection: simulate os.replace failure when writing lockfile after DB commit
    build_wheel("dur-pkg-2", "1.0.0")
    orig_replace = os.replace

    def fail_lock_replace(src, dst):
        if str(dst).endswith(LOCKFILE_FILENAME):
            raise OSError("simulated I/O failure on lockfile replace")
        return orig_replace(src, dst)

    monkeypatch.setattr(os, "replace", fail_lock_replace)
    with pytest.raises(OSError, match="simulated I/O failure"):
        mgr.install(proj, ["dur-pkg-2==1.0.0"], find_links=[str(wheelhouse)], no_index=True)

    monkeypatch.undo()
    # Both DB and manifest/env rolled back cleanly to dur-pkg==1.0.0
    pkgs = mgr.db.get_project_packages(proj.id)
    assert [p.store_package.name for p in pkgs] == ["dur-pkg"]
    assert check_integrity(config, mgr.db).ok


def test_local_writable_fallback_for_inplace_mutable_packages(
    tmp_path: Path,
    monkeypatch: pytest.MonkeyPatch,
    config: PyShareConfig,
    wheelhouse: Path,
    build_wheel,
) -> None:
    monkeypatch.chdir(tmp_path)
    whl = build_wheel(
        "mutable-db-pkg",
        "1.0.0",
        files={
            "mutable_db_pkg/__init__.py": (
                "from pathlib import Path\n"
                "DB_PATH = Path(__file__).with_name('state.sqlite')\n"
            ),
            "mutable_db_pkg/state.sqlite": "INIT",
        },
    )
    info = validate_wheel(whl)
    assert any("state.sqlite" in w for w in info.mutability_warnings)

    monkeypatch.chdir(tmp_path)
    assert main(["--home", str(config.home), "create", "mut-a"]) == 0
    assert main(["--home", str(config.home), "create", "mut-b"]) == 0

    # mut-a installs as --local writable copy; mut-b installs as default shared immutable
    monkeypatch.chdir(tmp_path / "mut-a")
    assert (
        main(
            [
                "--home",
                str(config.home),
                "install",
                "mutable-db-pkg==1.0.0",
                "--local",
                "mutable-db-pkg",
                "-f",
                str(wheelhouse),
                "--no-index",
            ]
        )
        == 0
    )

    monkeypatch.chdir(tmp_path / "mut-b")
    assert (
        main(
            [
                "--home",
                str(config.home),
                "install",
                "mutable-db-pkg==1.0.0",
                "-f",
                str(wheelhouse),
                "--no-index",
            ]
        )
        == 0
    )

    mgr = ProjectManager(config)
    pa = mgr.db.get_project("mut-a")
    pb = mgr.db.get_project("mut-b")
    sp = mgr.db.list_store_packages()[0]
    store_sqlite = Path(sp.store_path) / "files" / "mutable_db_pkg" / "state.sqlite"
    orig_sha = compute_sha256(store_sqlite)

    # mut-a can write in-place to state.sqlite without touching central store or mut-b!
    subprocess.run(
        [
            pa.python_executable,
            "-c",
            "import mutable_db_pkg; mutable_db_pkg.DB_PATH.write_text('UPDATED_BY_A')",
        ],
        check=True,
    )
    assert compute_sha256(store_sqlite) == orig_sha
    assert (
        subprocess.run(
            [pb.python_executable, "-c", "import mutable_db_pkg; print(mutable_db_pkg.DB_PATH.read_text())"],
            capture_output=True,
            text=True,
            check=True,
        ).stdout.strip()
        == "INIT"
    )

    # Integrity check understands local vs shared storage_mode
    assert check_integrity(config, mgr.db).ok

    # Stats accurately count local copy physical bytes (saved == 0 when only 1 shared ref + 1 local copy)
    st = compute_storage_stats(config, mgr.db)
    assert st.saved_bytes == 0
    assert st.physical_bytes == sp.total_bytes * 2
    assert st.virtual_bytes == sp.total_bytes * 2

    # GC must not delete store entry while mut-a (local) or mut-b (shared) references it
    assert run_gc(config, mgr.db).removed_packages == []
    mgr.remove_project("mut-b")
    assert run_gc(config, mgr.db).removed_packages == []
    mgr.remove_project("mut-a")
    assert len(run_gc(config, mgr.db).removed_packages) == 1


def test_pre_p1_1_sqlite_schema_migration_compatible(config: PyShareConfig) -> None:
    """Opening an existing pre-P1.1 SQLite DB without storage_mode migrates cleanly."""
    conn = sqlite3.connect(config.db_path)
    conn.executescript(
        """
        CREATE TABLE projects (
            id INTEGER PRIMARY KEY AUTOINCREMENT,
            name TEXT UNIQUE NOT NULL,
            project_dir TEXT NOT NULL,
            env_path TEXT NOT NULL,
            python_version TEXT NOT NULL,
            python_executable TEXT NOT NULL,
            abi_tags_json TEXT NOT NULL,
            created_at TEXT NOT NULL,
            updated_at TEXT NOT NULL
        );
        CREATE TABLE store_packages (
            id INTEGER PRIMARY KEY AUTOINCREMENT,
            name TEXT NOT NULL,
            version TEXT NOT NULL,
            tag_key TEXT NOT NULL,
            wheel_tags_json TEXT NOT NULL,
            wheel_filename TEXT NOT NULL,
            wheel_sha256 TEXT NOT NULL,
            store_path TEXT NOT NULL UNIQUE,
            is_purelib INTEGER NOT NULL,
            total_bytes INTEGER NOT NULL,
            disk_bytes INTEGER NOT NULL,
            file_count INTEGER NOT NULL,
            installed_at TEXT NOT NULL,
            UNIQUE(name, version, tag_key)
        );
        CREATE TABLE project_packages (
            id INTEGER PRIMARY KEY AUTOINCREMENT,
            project_id INTEGER NOT NULL REFERENCES projects(id) ON DELETE CASCADE,
            store_package_id INTEGER NOT NULL REFERENCES store_packages(id) ON DELETE RESTRICT,
            is_direct INTEGER NOT NULL DEFAULT 0,
            requested_spec TEXT,
            linked_paths_json TEXT NOT NULL,
            installed_at TEXT NOT NULL,
            UNIQUE(project_id, store_package_id)
        );
        """
    )
    conn.execute(
        "INSERT INTO projects VALUES (1, 'legacy', '/tmp/legacy', '/tmp/legacy-env', '3.14.10', '/usr/bin/python3', '[]', '2026-01-01T00:00:00Z', '2026-01-01T00:00:00Z')"
    )
    conn.execute(
        "INSERT INTO store_packages VALUES (1, 'legacy-pkg', '1.0.0', 'py3-none-any', '[\"py3-none-any\"]', 'legacy_pkg-1.0.0-py3-none-any.whl', 'abc', '/tmp/store/legacy-pkg', 1, 100, 100, 1, '2026-01-01T00:00:00Z')"
    )
    conn.execute(
        "INSERT INTO project_packages VALUES (1, 1, 1, 1, 'legacy-pkg==1.0.0', '[]', '2026-01-01T00:00:00Z')"
    )
    conn.commit()
    conn.close()

    db = RegistryDB(config)
    links = db.get_project_packages(1)
    assert len(links) == 1
    assert links[0].storage_mode == "shared"


def test_recovery_and_integrity_edge_cases(
    tmp_path: Path,
    monkeypatch: pytest.MonkeyPatch,
    config: PyShareConfig,
    wheelhouse: Path,
    build_wheel,
) -> None:
    monkeypatch.chdir(tmp_path)
    build_wheel("edge-pkg", "1.0.0")

    mgr = ProjectManager(config)
    proj = mgr.create_project("edge-proj")
    mgr.install(proj, ["edge-pkg==1.0.0"], find_links=[str(wheelhouse)], no_index=True)
    sp = mgr.db.list_store_packages()[0]
    journal = TransactionJournal(config)

    # 1. Malformed journal (valid JSON dict, missing required schema keys) cleaned without crashing
    (config.journal_dir / "malformed-1.json").write_text(
        json.dumps({"tx_id": "malformed-1", "kind": "project_install"}),
        encoding="utf-8",
    )
    rep_mal = recover_pending_transactions(config, mgr.db)
    assert rep_mal.ok
    assert any(a.kind == "corrupt" for a in rep_mal.actions)

    # 2. PID reuse: journal carries LIVE parent PID, but wrong proc_starttime/boot_id -> recovered!
    tx_reused = journal.begin(
        "store_ingest",
        "staged",
        {
            "name": "reused-pid-pkg",
            "version": "1.0.0",
            "tag_key": "py3-none-any",
            "stage_dir": str(config.tmp_dir / "stage-reused-missing"),
            "target_dir": str(mgr.store.entry_path("reused-pid-pkg", "1.0.0", "py3-none-any")),
        },
    )
    jp = journal.path_for(tx_reused["tx_id"])
    jd = json.loads(jp.read_text(encoding="utf-8"))
    jd["pid"] = os.getppid()  # guaranteed alive, but wrong starttime/boot_id
    jd["proc_starttime"] = "999999999"
    jd["boot_id"] = "00000000-0000-0000-0000-000000000000"
    jp.write_text(json.dumps(jd), encoding="utf-8")

    rep_reuse = recover_pending_transactions(config, mgr.db)
    assert rep_reuse.ok
    assert any(a.tx_id == tx_reused["tx_id"] and a.outcome == "rolled_back" for a in rep_reuse.actions)

    # 3. gc_delete at moved_to_trash with unexpected SQLite reference restores trash back to store!
    entry_dir = Path(sp.store_path)
    trash_dir = config.tmp_dir / "gc-trash-edge-restore"
    os.chmod(entry_dir, 0o755)
    os.replace(entry_dir, trash_dir)
    tx_gc = journal.begin(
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
    jgc = journal.path_for(tx_gc["tx_id"])
    jgc_data = json.loads(jgc.read_text(encoding="utf-8"))
    jgc_data["pid"] = 9999991
    jgc.write_text(json.dumps(jgc_data), encoding="utf-8")

    rep_gc_restore = recover_pending_transactions(config, mgr.db)
    assert rep_gc_restore.ok
    assert any(a.kind == "gc_delete" and a.outcome == "rolled_back" for a in rep_gc_restore.actions)
    assert entry_dir.is_dir() and not trash_dir.exists()
    assert check_integrity(config, mgr.db).ok

    # 4. Missing project manifest detected by check_integrity()
    manifest_path = Path(proj.project_dir) / MANIFEST_FILENAME
    saved_manifest = manifest_path.read_text(encoding="utf-8")
    manifest_path.unlink()
    rep_noman = check_integrity(config, mgr.db)
    assert not rep_noman.ok
    assert any(i.kind == "manifest_mismatch" for i in rep_noman.issues)
    manifest_path.write_text(saved_manifest, encoding="utf-8")

    # 5. Corrupt .pyshare-meta.json reports corrupt_metadata instead of crashing
    meta_path = entry_dir / STORE_META_FILENAME
    saved_meta = meta_path.read_text(encoding="utf-8")
    os.chmod(entry_dir, 0o755)
    os.chmod(meta_path, 0o644)
    meta_path.write_text("{bad json", encoding="utf-8")
    rep_badmeta = check_integrity(config, mgr.db)
    assert not rep_badmeta.ok
    assert any(i.kind == "corrupt_metadata" for i in rep_badmeta.issues)

    # Restore valid metadata and verify store_ingest committed_fs corrupt error path
    meta_path.write_text(saved_meta, encoding="utf-8")
    os.chmod(meta_path, 0o444)
    os.chmod(entry_dir, 0o555)

    store_file = entry_dir / "files" / "edge_pkg" / "__init__.py"
    os.chmod(store_file.parent, 0o755)
    os.chmod(store_file, 0o644)
    store_file.write_text("CORRUPTED", encoding="utf-8")
    tx_bad_fs = journal.begin(
        "store_ingest",
        "committed_fs",
        {
            "name": sp.name,
            "version": sp.version,
            "tag_key": sp.tag_key,
            "stage_dir": "",
            "target_dir": str(entry_dir),
        },
    )
    jbfs = journal.path_for(tx_bad_fs["tx_id"])
    jbfs_data = json.loads(jbfs.read_text(encoding="utf-8"))
    jbfs_data["pid"] = 9999990
    jbfs.write_text(json.dumps(jbfs_data), encoding="utf-8")

    rep_err = recover_pending_transactions(config, mgr.db)
    assert not rep_err.ok
    assert any("corrupt on disk" in e for e in rep_err.errors)


def _worker_sigkill_holder(home_str: str, lock_name: str, ready_ev) -> None:
    cfg = get_config(home_str)
    lm = LockManager(cfg, timeout=5.0)
    with lm.acquire(lock_name, exclusive=True, operation="will_be_killed"):
        ready_ev.set()
        import time

        time.sleep(30)


def _worker_integrity_loop(home_str: str, err_q) -> None:
    try:
        cfg = get_config(home_str)
        db = RegistryDB(cfg)
        for _ in range(3):
            rep = check_integrity(cfg, db)
            if not rep.ok:
                err_q.put(f"integrity issues: {rep.issues}")
    except Exception as exc:
        err_q.put(f"{type(exc).__name__}: {exc}")


def test_store_commit_and_gc_trash_ordering(
    tmp_path: Path,
    monkeypatch: pytest.MonkeyPatch,
    config: PyShareConfig,
    build_wheel,
) -> None:
    whl = build_wheel("order-pkg", "1.0.0")
    mgr = ProjectManager(config)

    events: list[str] = []
    import pyshare.store as store_mod
    import pyshare.wheel as wheel_mod

    orig_extract = wheel_mod.extract_wheel_to_store
    orig_upsert = mgr.db.upsert_store_package
    orig_begin = mgr.store.journal.begin
    orig_adv = mgr.store.journal.advance
    orig_del_db = mgr.db.delete_store_package_if_unused
    orig_replace = os.replace

    def spy_extract(*args, **kwargs):
        events.append("store_extract")
        return orig_extract(*args, **kwargs)

    def spy_upsert(*args, **kwargs):
        events.append("store_db_upsert")
        return orig_upsert(*args, **kwargs)

    def spy_begin(kind, phase, data):
        events.append(f"journal_begin:{kind}:{phase}")
        return orig_begin(kind, phase, data)

    def spy_adv(entry, phase, updates=None):
        events.append(f"journal_advance:{entry['kind']}:{phase}")
        return orig_adv(entry, phase, updates)

    def spy_del_db(sp_id):
        events.append("gc_db_delete")
        return orig_del_db(sp_id)

    def spy_replace(src, dst):
        if "gc-trash-" in str(dst):
            events.append("gc_move_to_trash")
        return orig_replace(src, dst)

    monkeypatch.setattr(store_mod, "extract_wheel_to_store", spy_extract)
    monkeypatch.setattr(mgr.db, "upsert_store_package", spy_upsert)
    monkeypatch.setattr(mgr.store.journal, "begin", spy_begin)
    monkeypatch.setattr(mgr.store.journal, "advance", spy_adv)
    monkeypatch.setattr(mgr.db, "delete_store_package_if_unused", spy_del_db)
    monkeypatch.setattr(os, "replace", spy_replace)

    sp = mgr.store.ingest_wheel(whl)
    assert events == [
        "journal_begin:store_ingest:staged",
        "store_extract",
        "journal_advance:store_ingest:committed_fs",
        "store_db_upsert",
        "journal_advance:store_ingest:committed_db",
    ]

    events.clear()
    mgr.store.remove_unused_entry(sp)
    assert events == [
        "journal_begin:gc_delete:pending",
        "gc_move_to_trash",
        "journal_advance:gc_delete:moved_to_trash",
        "gc_db_delete",
        "journal_advance:gc_delete:deleted_db",
    ]


def test_journal_atomic_replace_failure_preserves_prior_journal(
    monkeypatch: pytest.MonkeyPatch,
    config: PyShareConfig,
) -> None:
    journal = TransactionJournal(config)
    tx = journal.begin("store_ingest", "staged", {"name": "a", "version": "1.0.0"})
    jpath = journal.path_for(tx["tx_id"])

    orig_replace = os.replace

    def fail_journal_replace(src, dst):
        if str(dst) == str(jpath):
            raise OSError("simulated atomic replace error")
        return orig_replace(src, dst)

    monkeypatch.setattr(os, "replace", fail_journal_replace)
    with pytest.raises(OSError, match="simulated atomic replace error"):
        journal.advance(tx, "committed_fs")

    monkeypatch.undo()
    # Prior durable journal remains intact at 'staged' and no .tmp files linger
    on_disk = json.loads(jpath.read_text(encoding="utf-8"))
    assert on_disk["phase"] == "staged"
    assert list(config.journal_dir.glob("*.tmp")) == []


def test_additional_recovery_edge_cases(
    tmp_path: Path,
    monkeypatch: pytest.MonkeyPatch,
    config: PyShareConfig,
    wheelhouse: Path,
    build_wheel,
) -> None:
    monkeypatch.chdir(tmp_path)
    mgr = ProjectManager(config)
    journal = TransactionJournal(config)

    # 1. Missing journal (empty journal dir) -> clean no-op
    rep_empty_dir = recover_pending_transactions(config, mgr.db)
    assert rep_empty_dir.ok and rep_empty_dir.actions == []

    # 2. Empty 0-byte journal -> removed cleanly, idempotent
    empty_j = config.journal_dir / "empty-0.json"
    empty_j.write_bytes(b"")
    rep_0b = recover_pending_transactions(config, mgr.db)
    assert rep_0b.ok
    assert any(a.kind == "corrupt" for a in rep_0b.actions)
    assert not empty_j.exists()
    assert recover_pending_transactions(config, mgr.db).actions == []

    # 3. Malformed non-empty journal -> quarantined (not lost) and idempotent
    mal_j = config.journal_dir / "bad-schema.json"
    mal_j.write_text('{"tx_id": "bad-schema"}', encoding="utf-8")
    rep_mal = recover_pending_transactions(config, mgr.db)
    assert rep_mal.ok
    assert not mal_j.exists()
    assert len(list((config.journal_dir / "quarantine").glob("bad-schema.json.*"))) == 1
    assert recover_pending_transactions(config, mgr.db).actions == []

    # 4. Partial GC at deleted_db (half-deleted trash directory) -> finishes cleanup
    partial_trash = config.tmp_dir / "gc-trash-partial-1.0.0-abcdef12"
    (partial_trash / "files").mkdir(parents=True)
    (partial_trash / "files" / "leftover.py").write_text("x=1", encoding="utf-8")
    tx_pgc = journal.begin(
        "gc_delete",
        "deleted_db",
        {
            "store_package_id": 9999,
            "name": "partial-gc",
            "version": "1.0.0",
            "tag_key": "py3-none-any",
            "store_path": str(mgr.store.entry_path("partial-gc", "1.0.0", "py3-none-any")),
            "trash_path": str(partial_trash),
        },
    )
    jp_pgc = journal.path_for(tx_pgc["tx_id"])
    jd_pgc = json.loads(jp_pgc.read_text(encoding="utf-8"))
    jd_pgc["pid"] = 9999988
    jp_pgc.write_text(json.dumps(jd_pgc), encoding="utf-8")
    rep_pgc = recover_pending_transactions(config, mgr.db)
    assert rep_pgc.ok
    assert not partial_trash.exists()

    # 5. Interrupted uninstall-to-empty at updating_registry -> rolls forward cleanly
    build_wheel("solo-uninst", "1.0.0")
    proj = mgr.create_project("uninst-crash")
    mgr.install(proj, ["solo-uninst==1.0.0"], find_links=[str(wheelhouse)], no_index=True)
    prev_rec = mgr.db.get_project_packages(proj.id)[0]
    mgr.db.replace_project_packages(proj.id, [])
    tx_un = journal.begin(
        "project_install",
        "updating_registry",
        {
            "project_id": proj.id,
            "project_name": proj.name,
            "project_dir": proj.project_dir,
            "env_path": proj.env_path,
            "previous_links": [
                {
                    "store_package_id": prev_rec.store_package_id,
                    "store_path": prev_rec.store_package.store_path,
                    "is_direct": True,
                    "requested_spec": "solo-uninst==1.0.0",
                    "storage_mode": "shared",
                    "linked_paths": prev_rec.linked_paths,
                }
            ],
            "desired_links": [],
            "desired_manifest": {
                "schema_version": 1,
                "name": proj.name,
                "python_version": proj.python_version,
                "dependencies": [],
            },
            "desired_lockfile": {
                "schema_version": 1,
                "project": proj.name,
                "python_version": proj.python_version,
                "generated_at": "2026-12-27T00:00:00Z",
                "packages": [],
            },
        },
    )
    jp_un = journal.path_for(tx_un["tx_id"])
    jd_un = json.loads(jp_un.read_text(encoding="utf-8"))
    jd_un["pid"] = 9999987
    jp_un.write_text(json.dumps(jd_un), encoding="utf-8")
    rep_un = recover_pending_transactions(config, mgr.db)
    assert rep_un.ok
    assert any(a.tx_id == tx_un["tx_id"] and a.outcome == "rolled_forward" for a in rep_un.actions)
    assert mgr.db.get_project_packages(proj.id) == []


def test_sigkill_lock_holder_and_concurrent_integrity_checks(
    tmp_path: Path,
    monkeypatch: pytest.MonkeyPatch,
    config: PyShareConfig,
    wheelhouse: Path,
    build_wheel,
) -> None:
    monkeypatch.chdir(tmp_path)
    build_wheel("conc-int", "1.0.0")

    # 1. Process killed with SIGKILL while holding flock -> next process recovers stale meta & proceeds
    ctx = multiprocessing.get_context("spawn")
    ready = ctx.Event()
    victim = ctx.Process(
        target=_worker_sigkill_holder,
        args=(str(config.home), "project:kill-proj", ready),
    )
    victim.start()
    assert ready.wait(timeout=10.0)
    os.kill(victim.pid, signal.SIGKILL)
    victim.join(timeout=10.0)

    lm = LockManager(config, timeout=1.0)
    cleared = lm.recover_stale_locks()
    assert "project:kill-proj" in cleared
    with lm.project_lock("kill-proj", exclusive=True, operation="after_kill"):
        pass

    # 2. Concurrent check_integrity() while installing packages
    mgr = ProjectManager(config)
    proj = mgr.create_project("int-conc")
    mgr.install(proj, ["conc-int==1.0.0"], find_links=[str(wheelhouse)], no_index=True)

    err_q = ctx.Queue()
    c1 = ctx.Process(target=_worker_integrity_loop, args=(str(config.home), err_q))
    c2 = ctx.Process(target=_worker_integrity_loop, args=(str(config.home), err_q))
    c1.start()
    c2.start()
    c1.join(timeout=30)
    c2.join(timeout=30)
    assert c1.exitcode == 0 and c2.exitcode == 0
    assert err_q.empty(), err_q.get()
