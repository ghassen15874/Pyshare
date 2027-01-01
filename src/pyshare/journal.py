"""Write-ahead transaction journal and deterministic crash recovery for PyShare."""

from __future__ import annotations

import json
import os
import shutil
import stat
import tempfile
import uuid
from dataclasses import dataclass
from datetime import datetime, timezone
from pathlib import Path
from typing import Any

from pyshare.config import (
    LOCKFILE_FILENAME,
    MANIFEST_FILENAME,
    PYTHON_VERSION_FILENAME,
    PyShareConfig,
    STORE_META_FILENAME,
)
from pyshare.db import RegistryDB, StorePackageRecord
from pyshare.env import inspect_python_env, remove_venv
from pyshare.exceptions import LockTimeoutError, RecoveryError
from pyshare.locks import LockManager, get_boot_id, get_proc_starttime, is_pid_alive
from pyshare.wheel import compute_sha256, make_writable_recursive


def _utc_now_iso() -> str:
    return datetime.now(timezone.utc).strftime("%Y-%m-%dT%H:%M:%SZ")


def fsync_dir(dir_path: Path) -> None:
    """Flush directory entry metadata (rename/unlink/mkdir) to disk."""
    flags = os.O_RDONLY
    if hasattr(os, "O_DIRECTORY"):
        flags |= os.O_DIRECTORY
    try:
        fd = os.open(dir_path, flags)
    except OSError:
        return
    try:
        os.fsync(fd)
    except OSError:
        pass
    finally:
        os.close(fd)


def atomic_write_text_durable(path: Path, text: str, mode: int = 0o644) -> None:
    """Atomically write UTF-8 text with file and parent-directory fsync."""
    path.parent.mkdir(parents=True, exist_ok=True)
    fd, tmp_name = tempfile.mkstemp(
        prefix=path.name + ".", suffix=".tmp", dir=str(path.parent)
    )
    try:
        with os.fdopen(fd, "w", encoding="utf-8") as fh:
            fh.write(text)
            fh.flush()
            os.fsync(fh.fileno())
        os.chmod(tmp_name, mode)
        os.replace(tmp_name, path)
        fsync_dir(path.parent)
    except Exception:
        if os.path.exists(tmp_name):
            os.unlink(tmp_name)
        raise


def atomic_write_json_durable(path: Path, payload: dict[str, Any], mode: int = 0o600) -> None:
    """Atomically write JSON with file and parent-directory fsync."""
    atomic_write_text_durable(path, json.dumps(payload, indent=2) + "\n", mode=mode)


@dataclass(frozen=True)
class RecoveryAction:
    """One recovered transaction or orphaned artifact."""

    tx_id: str
    kind: str
    outcome: str  # "rolled_back" | "rolled_forward" | "cleaned_orphan" | "skipped_live"
    detail: str


@dataclass(frozen=True)
class RecoveryReport:
    """Summary of an idempotent recovery pass."""

    actions: list[RecoveryAction]
    stale_locks_cleared: list[str]
    errors: list[str]

    @property
    def ok(self) -> bool:
        return len(self.errors) == 0


class TransactionJournal:
    """Manages individual transaction journal files under ~/.pyshare/registry/journal/."""

    def __init__(self, config: PyShareConfig) -> None:
        self.config = config
        self.config.ensure_dirs()

    def path_for(self, tx_id: str) -> Path:
        return self.config.journal_dir / f"{tx_id}.json"

    def begin(self, kind: str, phase: str, data: dict[str, Any]) -> dict[str, Any]:
        tx_id = f"{kind}-{uuid.uuid4().hex[:12]}"
        now = _utc_now_iso()
        pid = os.getpid()
        entry: dict[str, Any] = {
            "schema_version": 1,
            "tx_id": tx_id,
            "kind": kind,
            "phase": phase,
            "pid": pid,
            "proc_starttime": get_proc_starttime(pid),
            "boot_id": get_boot_id(),
            "created_at": now,
            "updated_at": now,
            "data": data,
        }
        atomic_write_json_durable(self.path_for(tx_id), entry, mode=0o600)
        return entry

    def advance(
        self, entry: dict[str, Any], phase: str, updates: dict[str, Any] | None = None
    ) -> dict[str, Any]:
        entry["phase"] = phase
        entry["updated_at"] = _utc_now_iso()
        if updates:
            entry["data"].update(updates)
        atomic_write_json_durable(self.path_for(entry["tx_id"]), entry, mode=0o600)
        return entry

    def commit_and_remove(self, entry: dict[str, Any]) -> None:
        p = self.path_for(entry["tx_id"])
        if p.exists():
            p.unlink()
            fsync_dir(p.parent)

    def list_entries(self) -> list[dict[str, Any]]:
        if not self.config.journal_dir.is_dir():
            return []
        entries: list[dict[str, Any]] = []
        for path in sorted(self.config.journal_dir.glob("*.json")):
            try:
                data = json.loads(path.read_text(encoding="utf-8"))
                if (
                    isinstance(data, dict)
                    and isinstance(data.get("tx_id"), str)
                    and isinstance(data.get("kind"), str)
                    and isinstance(data.get("phase"), str)
                    and isinstance(data.get("data"), dict)
                ):
                    entries.append(data)
                else:
                    raise ValueError("malformed journal schema")
            except Exception:
                # Corrupt/truncated/malformed journal file
                entries.append(
                    {
                        "tx_id": path.stem,
                        "kind": "corrupt",
                        "phase": "corrupt",
                        "pid": -1,
                        "_path": str(path),
                        "data": {},
                    }
                )
        return entries

    def active_store_package_ids(self, *, exclude_tx_id: str | None = None) -> set[int]:
        """Return store_package_ids referenced by any live/pending transaction journal."""
        ids: set[int] = set()
        for entry in self.list_entries():
            if exclude_tx_id and entry.get("tx_id") == exclude_tx_id:
                continue
            data = entry.get("data", {})
            if entry.get("kind") == "project_install":
                for item in data.get("desired_links", []) + data.get("previous_links", []):
                    pkg_id = item.get("store_package_id")
                    if isinstance(pkg_id, int):
                        ids.add(pkg_id)
            elif entry.get("kind") == "store_ingest":
                pkg_id = data.get("store_package_id")
                if isinstance(pkg_id, int):
                    ids.add(pkg_id)
        return ids

    def active_store_paths(self, *, exclude_tx_id: str | None = None) -> set[str]:
        """Return store entry paths owned by any live/pending transaction journal."""
        paths: set[str] = set()
        for entry in self.list_entries():
            if exclude_tx_id and entry.get("tx_id") == exclude_tx_id:
                continue
            data = entry.get("data", {})
            target_dir = data.get("target_dir") or data.get("store_path")
            if isinstance(target_dir, str) and target_dir:
                paths.add(str(Path(target_dir).resolve()))
        return paths


def _verify_store_dir_files(entry_dir: Path) -> dict[str, Any] | None:
    """Validate `.pyshare-meta.json` and SHA-256 digests of an extracted store dir."""
    meta_path = entry_dir / STORE_META_FILENAME
    if not meta_path.is_file():
        return None
    try:
        meta = json.loads(meta_path.read_text(encoding="utf-8"))
    except Exception:
        return None

    for subdir_name, key in (
        ("files", "files"),
        ("scripts", "scripts"),
        ("prefix", "prefix_files"),
    ):
        base = entry_dir / subdir_name
        for rel_posix, info in meta.get(key, {}).items():
            fp = base / rel_posix
            if not fp.is_file() or fp.is_symlink():
                return None
            if compute_sha256(fp) != info.get("sha256"):
                return None
    return meta


def _harden_entry_dir(entry_dir: Path, meta: dict[str, Any]) -> None:
    for subdir_name, key in (
        ("files", "files"),
        ("scripts", "scripts"),
        ("prefix", "prefix_files"),
    ):
        base = entry_dir / subdir_name
        for rel_posix, info in meta.get(key, {}).items():
            fp = base / rel_posix
            if fp.is_file():
                mode = int(info.get("mode", "0o444"), 8)
                os.chmod(fp, mode)
    meta_path = entry_dir / STORE_META_FILENAME
    if meta_path.is_file():
        os.chmod(meta_path, 0o444)
    for root, dirs, _files in os.walk(entry_dir, topdown=False):
        for d in dirs:
            os.chmod(Path(root) / d, 0o555)
    os.chmod(entry_dir, 0o555)


_TMP_ORPHAN_PREFIXES = (
    "stage-",
    "adopt-",
    "dl-",
    "wheelbuild-",
    "gc-trash-",
    "build-src-",
    "build-env-",
    "build-out-",
    "build-home-",
    "build-meta-",
)


def _entry_is_owned_by_live_process(entry: dict[str, Any]) -> bool:
    if entry.get("kind") == "corrupt":
        return False
    pid = entry.get("pid", -1)
    return (
        isinstance(pid, int)
        and pid > 0
        and pid != os.getpid()
        and is_pid_alive(
            pid,
            expected_starttime=entry.get("proc_starttime"),
            expected_boot_id=entry.get("boot_id"),
        )
    )


def _collect_live_tmp_paths(entries: list[dict[str, Any]]) -> set[str]:
    live_paths: set[str] = set()
    for entry in entries:
        data = entry.get("data", {})
        for k in ("stage_dir", "download_dir", "trash_path"):
            val = data.get(k)
            if isinstance(val, str) and val:
                live_paths.add(str(Path(val).resolve()))
        owned_dirs = data.get("owned_dirs")
        if isinstance(owned_dirs, list):
            for val in owned_dirs:
                if isinstance(val, str) and val:
                    live_paths.add(str(Path(val).resolve()))
    return live_paths


def _has_recoverable_work(
    config: PyShareConfig,
    journal: TransactionJournal,
    locks: LockManager,
) -> bool:
    """Lock-free check returning True only if stale journals, stale locks, or tmp orphans exist.

    Snapshot `tmp_dir` entries BEFORE reading `journal.list_entries()` so live tasks
    that persist their journal before creating staging directories are always recognized.
    """
    tmp_items = (
        [p for p in config.tmp_dir.iterdir() if p.name.startswith(_TMP_ORPHAN_PREFIXES)]
        if config.tmp_dir.is_dir()
        else []
    )
    entries = journal.list_entries()
    for entry in entries:
        if not _entry_is_owned_by_live_process(entry):
            return True

    live_paths = _collect_live_tmp_paths(entries)
    for item in tmp_items:
        try:
            resolved = str(item.resolve())
        except OSError:
            return True
        if resolved not in live_paths:
            return True

    if any(st.is_stale for st in locks.inspect_locks()):
        return True
    return False


def recover_pending_transactions(
    config: PyShareConfig,
    db: RegistryDB,
    *,
    force: bool = False,
    acquire_lock: bool = True,
    wait_for_lock: bool = True,
) -> RecoveryReport:
    """Recover any crashed/interrupted transactions idempotently."""
    config.ensure_dirs()
    journal = TransactionJournal(config)
    locks = LockManager(config)

    # Fast path: skip locking when only live transactions (or no debris) exist
    has_journals = any(config.journal_dir.iterdir())
    has_tmp = any(config.tmp_dir.iterdir())
    has_lock_meta = any(config.locks_dir.glob("*.meta.json"))
    if not has_journals and not has_tmp and not has_lock_meta:
        return RecoveryReport(actions=[], stale_locks_cleared=[], errors=[])

    if not force and not _has_recoverable_work(config, journal, locks):
        return RecoveryReport(actions=[], stale_locks_cleared=[], errors=[])

    if acquire_lock:
        try:
            with locks.gc_exclusive(operation="recover", blocking=wait_for_lock):
                return _recover_locked(config, db, journal, locks, force=force)
        except LockTimeoutError:
            if not wait_for_lock:
                return RecoveryReport(actions=[], stale_locks_cleared=[], errors=[])
            raise
    return _recover_locked(config, db, journal, locks, force=force)


def _recover_locked(
    config: PyShareConfig,
    db: RegistryDB,
    journal: TransactionJournal,
    locks: LockManager,
    *,
    force: bool,
) -> RecoveryReport:
    stale_cleared = locks.recover_stale_locks()
    actions: list[RecoveryAction] = []
    errors: list[str] = []

    entries = journal.list_entries()
    for entry in entries:
        tx_id = str(entry["tx_id"])
        kind = str(entry["kind"])
        pid = entry.get("pid", -1)

        if (
            not force
            and isinstance(pid, int)
            and pid > 0
            and pid != os.getpid()
            and is_pid_alive(
                pid,
                expected_starttime=entry.get("proc_starttime"),
                expected_boot_id=entry.get("boot_id"),
            )
        ):
            actions.append(
                RecoveryAction(
                    tx_id=tx_id,
                    kind=kind,
                    outcome="skipped_live",
                    detail=f"Owned by live process pid={pid}",
                )
            )
            continue

        try:
            if kind == "corrupt":
                bad_path = Path(entry.get("_path", journal.path_for(tx_id)))
                if bad_path.exists():
                    if bad_path.stat().st_size == 0:
                        bad_path.unlink()
                        fsync_dir(bad_path.parent)
                        detail = f"Removed empty 0-byte journal file {bad_path.name}"
                    else:
                        quarantine_dir = config.journal_dir / "quarantine"
                        quarantine_dir.mkdir(parents=True, exist_ok=True)
                        q_dest = quarantine_dir / f"{bad_path.name}.{uuid.uuid4().hex[:6]}"
                        os.replace(bad_path, q_dest)
                        fsync_dir(quarantine_dir)
                        fsync_dir(bad_path.parent)
                        detail = f"Quarantined malformed journal {bad_path.name} -> {q_dest.name}"
                else:
                    detail = f"Corrupt journal {bad_path.name} already absent"
                actions.append(
                    RecoveryAction(
                        tx_id=tx_id,
                        kind=kind,
                        outcome="cleaned_orphan",
                        detail=detail,
                    )
                )
            elif kind == "store_ingest":
                actions.append(_recover_store_ingest(config, db, journal, entry))
            elif kind == "project_install":
                actions.append(_recover_project_install(config, db, journal, entry))
            elif kind == "gc_delete":
                actions.append(_recover_gc_delete(config, db, journal, entry))
            elif kind == "project_remove":
                actions.append(_recover_project_remove(config, db, journal, entry))
            elif kind == "python_switch":
                actions.append(_recover_python_switch(config, db, journal, entry))
            elif kind == "package_build":
                actions.append(_recover_package_build(config, db, journal, entry))
            elif kind == "wheel_acquire":
                actions.append(_recover_wheel_acquire(config, db, journal, entry))
            else:
                errors.append(f"Unknown journal kind '{kind}' in {tx_id}")
        except Exception as exc:
            errors.append(f"Failed recovering {tx_id} ({kind}): {exc}")

    # Clean orphaned staging / download / trash / build dirs not belonging to live journals
    live_paths = _collect_live_tmp_paths(journal.list_entries())

    if config.tmp_dir.is_dir():
        for tmp_item in list(config.tmp_dir.iterdir()):
            if str(tmp_item.resolve()) in live_paths:
                continue
            if tmp_item.name.startswith(_TMP_ORPHAN_PREFIXES):
                if tmp_item.is_dir():
                    make_writable_recursive(tmp_item)
                    shutil.rmtree(tmp_item, ignore_errors=True)
                elif tmp_item.is_file():
                    tmp_item.unlink()
                actions.append(
                    RecoveryAction(
                        tx_id="orphan-tmp",
                        kind="tmp_cleanup",
                        outcome="cleaned_orphan",
                        detail=f"Removed orphaned staging artifact {tmp_item.name}",
                    )
                )

    db.checkpoint()
    return RecoveryReport(
        actions=actions, stale_locks_cleared=stale_cleared, errors=errors
    )


def _recover_store_ingest(
    config: PyShareConfig,
    db: RegistryDB,
    journal: TransactionJournal,
    entry: dict[str, Any],
) -> RecoveryAction:
    tx_id = entry["tx_id"]
    phase = entry["phase"]
    data = entry["data"]
    stage_dir = Path(data["stage_dir"]) if data.get("stage_dir") else None
    target_dir = Path(data["target_dir"]) if data.get("target_dir") else None

    if stage_dir is not None and (stage_dir.exists() or stage_dir.is_symlink()):
        if stage_dir.is_symlink():
            stage_dir.unlink()
        else:
            make_writable_recursive(stage_dir)
            shutil.rmtree(stage_dir, ignore_errors=True)

    if phase in ("staged",):
        journal.commit_and_remove(entry)
        return RecoveryAction(
            tx_id=tx_id,
            kind="store_ingest",
            outcome="rolled_back",
            detail=f"Cleaned incomplete staging for {data.get('name', '?')}=={data.get('version', '?')}",
        )

    if target_dir is not None and target_dir.is_symlink():
        target_dir.unlink()

    if target_dir is not None and target_dir.exists():
        existing_db = db.get_store_package(data["name"], data["version"], data["tag_key"])
        meta = _verify_store_dir_files(target_dir)
        if existing_db is not None:
            if meta is None:
                raise RecoveryError(
                    f"Store entry {data['name']}=={data['version']} registered in DB but corrupt on disk: {target_dir}"
                )
            _harden_entry_dir(target_dir, meta)
            journal.commit_and_remove(entry)
            return RecoveryAction(
                tx_id=tx_id,
                kind="store_ingest",
                outcome="rolled_forward",
                detail=f"Store entry already committed: {data['name']}=={data['version']}",
            )
        if meta is not None:
            _harden_entry_dir(target_dir, meta)
            fsync_dir(target_dir.parent)
            db.upsert_store_package(
                name=meta["name"],
                version=meta["version"],
                tag_key=meta["tag_key"],
                wheel_tags=meta["tags"],
                wheel_filename=meta["wheel_filename"],
                wheel_sha256=meta["wheel_sha256"],
                store_path=target_dir,
                is_purelib=bool(meta.get("is_purelib", True)),
                total_bytes=int(meta["total_bytes"]),
                disk_bytes=int(meta["disk_bytes"]),
                file_count=int(meta["file_count"]),
            )
            journal.commit_and_remove(entry)
            return RecoveryAction(
                tx_id=tx_id,
                kind="store_ingest",
                outcome="rolled_forward",
                detail=f"Completed DB registration for verified store entry {meta['name']}=={meta['version']}",
            )
        # Corrupt partial directory in store/ -> remove safely if unreferenced
        make_writable_recursive(target_dir)
        shutil.rmtree(target_dir, ignore_errors=True)
        fsync_dir(target_dir.parent)

    journal.commit_and_remove(entry)
    return RecoveryAction(
        tx_id=tx_id,
        kind="store_ingest",
        outcome="rolled_back",
        detail=f"Removed incomplete store target for {data.get('name', '?')}",
    )


def _recover_project_install(
    config: PyShareConfig,
    db: RegistryDB,
    journal: TransactionJournal,
    entry: dict[str, Any],
) -> RecoveryAction:
    from pyshare.linker import copy_package_to_env_writable, link_package_to_env, unlink_paths_from_env

    tx_id = entry["tx_id"]
    phase = entry["phase"]
    data = entry["data"]
    project_name = data["project_name"]
    project_dir = Path(data["project_dir"])
    env_path = Path(data["env_path"])

    try:
        proj = db.get_project(project_name)
    except Exception:
        journal.commit_and_remove(entry)
        return RecoveryAction(
            tx_id=tx_id,
            kind="project_install",
            outcome="rolled_back",
            detail=f"Project '{project_name}' no longer exists; cleared journal",
        )

    if not env_path.is_dir():
        journal.commit_and_remove(entry)
        return RecoveryAction(
            tx_id=tx_id,
            kind="project_install",
            outcome="rolled_back",
            detail=f"Environment missing for '{project_name}'; cleared journal",
        )

    env_info = inspect_python_env(env_path)
    current_db_links = db.get_project_packages(proj.id)
    current_db_ids = {pp.store_package_id for pp in current_db_links}

    desired_items = data.get("desired_links", [])
    desired_ids = {int(item["store_package_id"]) for item in desired_items}
    previous_items = data.get("previous_links", [])
    prev_ids = {int(item["store_package_id"]) for item in previous_items}

    # Determine commit boundary: if DB was already updated to desired state (or phase >= committed_db),
    # roll forward cleanly; otherwise roll back to previous_links!
    should_roll_forward = phase in ("committed_db",) or (
        phase == "updating_registry"
        and current_db_ids == desired_ids
        and current_db_ids != prev_ids
    )

    if should_roll_forward:
        # Ensure all desired packages are linked in env, and manifest/lockfile are up-to-date
        by_id: dict[int, StorePackageRecord] = {
            sp.id: sp for sp in db.list_store_packages()
        }
        desired_by_id = {int(item["store_package_id"]): item for item in desired_items}
        # Remove any links not in desired_ids
        for pp in current_db_links:
            if pp.store_package_id not in desired_ids:
                unlink_paths_from_env(env_info, pp.linked_paths)

        final_links: list[tuple[int, bool, str | None, list[str], str]] = []
        lock_entries: list[dict[str, Any]] = []
        for item in desired_items:
            sp_id = int(item["store_package_id"])
            sp = by_id.get(sp_id)
            if sp is None or not Path(sp.store_path).is_dir():
                raise RecoveryError(
                    f"Cannot roll forward '{project_name}': store package id={sp_id} missing"
                )
            storage_mode = item.get("storage_mode", "shared")
            if storage_mode == "local":
                linked_paths = copy_package_to_env_writable(sp, env_info)
            else:
                linked_paths = link_package_to_env(sp, env_info)
            final_links.append(
                (sp.id, bool(item["is_direct"]), item.get("requested_spec"), linked_paths, storage_mode)
            )
            lock_entries.append(
                {
                    "name": sp.name,
                    "version": sp.version,
                    "tag_key": sp.tag_key,
                    "wheel_filename": sp.wheel_filename,
                    "wheel_sha256": sp.wheel_sha256,
                    "direct": bool(item["is_direct"]),
                    "requested_spec": item.get("requested_spec"),
                    "storage_mode": storage_mode,
                    "requires_dist": item.get("requires_dist", []),
                }
            )
        db.replace_project_packages(proj.id, final_links)
        if data.get("desired_manifest"):
            atomic_write_json_durable(
                project_dir / MANIFEST_FILENAME, data["desired_manifest"], mode=0o644
            )
        if data.get("desired_lockfile"):
            atomic_write_json_durable(
                project_dir / LOCKFILE_FILENAME, data["desired_lockfile"], mode=0o644
            )
        journal.commit_and_remove(entry)
        return RecoveryAction(
            tx_id=tx_id,
            kind="project_install",
            outcome="rolled_forward",
            detail=f"Completed interrupted install for '{project_name}'",
        )

    # Roll back to previous_links without deleting any shared store packages
    by_id = {sp.id: sp for sp in db.list_store_packages()}
    protected_prev_paths: set[str] = set()
    for item in previous_items:
        protected_prev_paths.update(item.get("linked_paths", []))

    # Unlink anything from desired_items that wasn't in previous_items
    for item in desired_items:
        sp_id = int(item["store_package_id"])
        if sp_id not in prev_ids:
            sp = by_id.get(sp_id)
            if sp is not None and Path(sp.store_path).is_dir():
                from pyshare.store import PackageStore

                try:
                    meta = PackageStore.read_metadata(sp)
                    candidate_paths = [
                        f"site-packages/{rel}" for rel in meta.get("files", {}).keys()
                    ] + [
                        f"bin/{Path(s).name}" for s in meta.get("scripts", {}).keys()
                    ] + [
                        f"bin/{sname}"
                        for sec in ("console_scripts", "gui_scripts")
                        for sname in meta.get("entry_points", {}).get(sec, {}).keys()
                    ]
                    unlink_paths_from_env(
                        env_info, candidate_paths, protected_paths=protected_prev_paths
                    )
                except Exception:
                    pass

    # Re-link all previous packages
    restored_links: list[tuple[int, bool, str | None, list[str], str]] = []
    for item in previous_items:
        sp_id = int(item["store_package_id"])
        sp = by_id.get(sp_id)
        if sp is None or not Path(sp.store_path).is_dir():
            raise RecoveryError(
                f"Cannot roll back '{project_name}': prior store package id={sp_id} missing"
            )
        storage_mode = item.get("storage_mode", "shared")
        if storage_mode == "local":
            linked_paths = copy_package_to_env_writable(sp, env_info)
        else:
            linked_paths = link_package_to_env(sp, env_info)
        restored_links.append(
            (sp.id, bool(item["is_direct"]), item.get("requested_spec"), linked_paths, storage_mode)
        )

    db.replace_project_packages(proj.id, restored_links)
    if data.get("previous_manifest") is not None:
        atomic_write_json_durable(
            project_dir / MANIFEST_FILENAME, data["previous_manifest"], mode=0o644
        )
    if data.get("previous_lockfile") is not None:
        atomic_write_json_durable(
            project_dir / LOCKFILE_FILENAME, data["previous_lockfile"], mode=0o644
        )
    journal.commit_and_remove(entry)
    return RecoveryAction(
        tx_id=tx_id,
        kind="project_install",
        outcome="rolled_back",
        detail=f"Restored project '{project_name}' to pre-transaction state",
    )


def _recover_gc_delete(
    config: PyShareConfig,
    db: RegistryDB,
    journal: TransactionJournal,
    entry: dict[str, Any],
) -> RecoveryAction:
    from pyshare.store import PackageStore

    tx_id = entry["tx_id"]
    phase = entry["phase"]
    data = entry["data"]
    sp_id = int(data["store_package_id"])
    store_path = Path(data["store_path"])
    trash_path = Path(data["trash_path"]) if data.get("trash_path") else None

    if phase == "pending":
        journal.commit_and_remove(entry)
        return RecoveryAction(
            tx_id=tx_id,
            kind="gc_delete",
            outcome="rolled_back",
            detail=f"Cleared unstarted GC journal for {data.get('name', '?')}",
        )

    if phase == "moved_to_trash":
        deps = db.get_store_dependents(sp_id)
        if deps:
            # Unexpected reference exists: verify trash is intact before restoring!
            if store_path.exists():
                journal.commit_and_remove(entry)
                return RecoveryAction(
                    tx_id=tx_id,
                    kind="gc_delete",
                    outcome="rolled_back",
                    detail=f"Store entry {data.get('name')} already present; used by {deps}",
                )
            if trash_path is None or not trash_path.exists():
                raise RecoveryError(
                    f"Referenced package {data.get('name')}=={data.get('version')} "
                    f"(used by {deps}) missing both store_path and trash_path"
                )
            meta = _verify_store_dir_files(trash_path)
            if meta is None:
                raise RecoveryError(
                    f"Referenced package {data.get('name')}=={data.get('version')} "
                    f"(used by {deps}) has partial/corrupt trash at {trash_path}"
                )
            store_path.parent.mkdir(parents=True, exist_ok=True)
            os.replace(trash_path, store_path)
            _harden_entry_dir(store_path, meta)
            fsync_dir(store_path.parent)
            journal.commit_and_remove(entry)
            return RecoveryAction(
                tx_id=tx_id,
                kind="gc_delete",
                outcome="rolled_back",
                detail=f"Restored referenced package {data.get('name')} used by {deps}",
            )
        db.delete_store_package_if_unused(sp_id)
        journal.advance(entry, "deleted_db")

    if trash_path and trash_path.exists():
        make_writable_recursive(trash_path)
        shutil.rmtree(trash_path, ignore_errors=True)
        fsync_dir(trash_path.parent)
    PackageStore(config, db)._prune_empty_parents(store_path.parent)
    journal.commit_and_remove(entry)
    return RecoveryAction(
        tx_id=tx_id,
        kind="gc_delete",
        outcome="rolled_forward",
        detail=f"Finished interrupted GC deletion of {data.get('name', '?')}=={data.get('version', '?')}",
    )


def _recover_project_remove(
    config: PyShareConfig,
    db: RegistryDB,
    journal: TransactionJournal,
    entry: dict[str, Any],
) -> RecoveryAction:
    tx_id = entry["tx_id"]
    data = entry["data"]
    project_name = data["project_name"]
    env_path = Path(data["env_path"])
    project_dir = Path(data["project_dir"])
    delete_dir = bool(data.get("delete_dir", False))

    try:
        db.get_project(project_name)
        still_in_db = True
    except Exception:
        still_in_db = False

    if not still_in_db:
        if env_path.exists():
            remove_venv(env_path)
        if delete_dir and project_dir.exists():
            shutil.rmtree(project_dir, ignore_errors=True)
        journal.commit_and_remove(entry)
        return RecoveryAction(
            tx_id=tx_id,
            kind="project_remove",
            outcome="rolled_forward",
            detail=f"Completed removal of '{project_name}'",
        )

    journal.commit_and_remove(entry)
    return RecoveryAction(
        tx_id=tx_id,
        kind="project_remove",
        outcome="rolled_back",
        detail=f"Cleared incomplete removal journal for '{project_name}'",
    )


def _is_valid_venv_dir(env_path: Path) -> bool:
    """Validate that env_path contains an executable, inspectable Python virtual environment."""
    if not env_path.is_dir():
        return False
    try:
        inspect_python_env(env_path)
        return True
    except Exception:
        return False


def _recover_python_switch(
    config: PyShareConfig,
    db: RegistryDB,
    journal: TransactionJournal,
    entry: dict[str, Any],
) -> RecoveryAction:
    """Reconcile an interrupted python_switch transaction using SQLite as authoritative truth."""
    tx_id = entry["tx_id"]
    phase = entry["phase"]
    data = entry["data"]
    project_name = data["project_name"]
    project_dir = Path(data["project_dir"])
    env_path = Path(data["env_path"])
    new_env_dir = Path(data["new_env_dir"])
    bak_env_dir = Path(data["bak_env_dir"])

    try:
        db.get_project(project_name)
        project_exists = True
    except Exception:
        project_exists = False

    if not project_exists:
        if new_env_dir.is_dir():
            remove_venv(new_env_dir)
            fsync_dir(env_path.parent)
        if not env_path.exists() and bak_env_dir.is_dir():
            remove_venv(bak_env_dir)
            fsync_dir(env_path.parent)
        journal.commit_and_remove(entry)
        return RecoveryAction(
            tx_id=tx_id,
            kind="python_switch",
            outcome="rolled_back",
            detail=f"Project '{project_name}' no longer exists; cleaned staged switch directories",
        )

    # SQLite transaction_commits marker proves atomic commit completed even if crash occurred
    # before journal.advance(tx, "committed_db").
    committed_in_db = db.has_committed_transaction(tx_id)
    is_committed = committed_in_db or (phase == "committed_db")

    if is_committed:
        env_valid = _is_valid_venv_dir(env_path)
        if not env_valid and _is_valid_venv_dir(new_env_dir):
            if env_path.exists():
                remove_venv(env_path)
            os.replace(new_env_dir, env_path)
            fsync_dir(env_path.parent)
            env_valid = _is_valid_venv_dir(env_path)

        if not env_valid:
            # Never delete bak_env_dir or new_env_dir if active env_path is missing or invalid.
            raise RecoveryError(
                f"Cannot roll forward python_switch '{tx_id}' for '{project_name}': "
                f"active environment '{env_path}' is missing or invalid"
            )

        if new_env_dir.is_dir():
            remove_venv(new_env_dir)
            fsync_dir(env_path.parent)

        if bak_env_dir.is_dir():
            remove_venv(bak_env_dir)
            fsync_dir(env_path.parent)

        if data.get("desired_manifest"):
            atomic_write_json_durable(
                project_dir / MANIFEST_FILENAME, data["desired_manifest"], mode=0o644
            )
        if data.get("desired_lockfile"):
            atomic_write_json_durable(
                project_dir / LOCKFILE_FILENAME, data["desired_lockfile"], mode=0o644
            )
        if data.get("desired_pin_spec") and project_dir.is_dir():
            atomic_write_text_durable(
                project_dir / PYTHON_VERSION_FILENAME,
                str(data["desired_pin_spec"]).strip() + "\n",
                mode=0o644,
            )

        journal.commit_and_remove(entry)
        return RecoveryAction(
            tx_id=tx_id,
            kind="python_switch",
            outcome="rolled_forward",
            detail=(
                f"Finalized committed Python switch for '{project_name}' "
                f"(phase='{phase}', db_commit_marker={committed_in_db})"
            ),
        )

    # SQLite was NOT committed -> roll back filesystem cleanly after proving target env validity.
    env_valid = _is_valid_venv_dir(env_path)
    if bak_env_dir.is_dir():
        if not _is_valid_venv_dir(bak_env_dir):
            # Never replace a valid env_path with an incomplete backup directory.
            raise RecoveryError(
                f"Cannot roll back python_switch '{tx_id}' for '{project_name}': "
                f"backup environment '{bak_env_dir}' failed validation"
            )
        if env_path.is_dir():
            if new_env_dir.is_dir():
                remove_venv(new_env_dir)
            os.replace(env_path, new_env_dir)
        os.replace(bak_env_dir, env_path)
        fsync_dir(env_path.parent)
        if not _is_valid_venv_dir(env_path):
            raise RecoveryError(
                f"Cannot confirm restored environment '{env_path}' for '{project_name}'"
            )
    elif not env_valid:
        raise RecoveryError(
            f"Cannot roll back python_switch '{tx_id}' for '{project_name}': "
            f"no provably valid prior environment found ('{env_path}' invalid/missing and backup '{bak_env_dir}' missing)"
        )

    # Discard unused staging directory only after active env_path is confirmed valid.
    if new_env_dir.is_dir():
        remove_venv(new_env_dir)
        fsync_dir(env_path.parent)

    journal.commit_and_remove(entry)
    return RecoveryAction(
        tx_id=tx_id,
        kind="python_switch",
        outcome="rolled_back",
        detail=(
            f"Rolled back uncommitted Python switch for '{project_name}' at phase '{phase}', "
            "preserving prior environment"
        ),
    )


_BUILD_OWNED_DIR_PREFIXES = (
    "build-src-",
    "build-env-",
    "build-out-",
    "build-home-",
    "build-meta-",
)
_ACQUIRE_OWNED_DIR_PREFIXES = (
    "dl-",
    "wheelbuild-",
)


def _open_dir_nofollow(path: Path) -> int:
    flags = os.O_RDONLY
    if hasattr(os, "O_DIRECTORY"):
        flags |= os.O_DIRECTORY
    if hasattr(os, "O_NOFOLLOW"):
        flags |= os.O_NOFOLLOW
    return os.open(path, flags)


def _rmtree_dir_fd_safe(dir_fd: int) -> None:
    """Recursively delete all contents of an open `O_NOFOLLOW` directory fd without traversing symlinks."""
    os.fchmod(dir_fd, 0o700)
    with os.scandir(dir_fd) as it:
        entries = list(it)
    for entry in entries:
        est = os.lstat(entry.name, dir_fd=dir_fd)
        if stat.S_ISDIR(est.st_mode):
            sub_fd = os.open(
                entry.name,
                os.O_RDONLY
                | getattr(os, "O_DIRECTORY", 0)
                | getattr(os, "O_NOFOLLOW", 0),
                dir_fd=dir_fd,
            )
            try:
                _rmtree_dir_fd_safe(sub_fd)
            finally:
                os.close(sub_fd)
            os.rmdir(entry.name, dir_fd=dir_fd)
        else:
            os.unlink(entry.name, dir_fd=dir_fd)


def remove_owned_tmp_path(
    tmp_dir: Path,
    candidate: Path,
    *,
    prefixes: tuple[str, ...],
    ignore_errors: bool = False,
) -> tuple[bool, bool]:
    """Safely delete a task-owned temporary directory inside `tmp_dir` without following external symlinks.

    Returns (removed_or_absent, is_owned). If `is_owned` is False, nothing on disk is touched.
    """
    if "\x00" in str(candidate) or ".." in candidate.parts:
        return False, False
    name = candidate.name
    if not name.startswith(prefixes):
        return False, False

    tmp_root = tmp_dir.resolve()
    try:
        parent_resolved = candidate.parent.resolve()
    except OSError:
        return False, False

    if parent_resolved != tmp_root and not parent_resolved.is_relative_to(tmp_root):
        return False, False

    parent_fd: int | None = None
    try:
        parent_fd = _open_dir_nofollow(parent_resolved)
    except OSError:
        # Parent directory may not exist (already cleaned)
        if not candidate.parent.exists():
            return True, True
        if ignore_errors:
            return False, True
        raise

    try:
        try:
            st = os.lstat(name, dir_fd=parent_fd)
        except FileNotFoundError:
            return True, True

        if stat.S_ISLNK(st.st_mode) or stat.S_ISREG(st.st_mode):
            os.unlink(name, dir_fd=parent_fd)
            return True, True

        if stat.S_ISDIR(st.st_mode):
            dir_fd = os.open(
                name,
                os.O_RDONLY
                | getattr(os, "O_DIRECTORY", 0)
                | getattr(os, "O_NOFOLLOW", 0),
                dir_fd=parent_fd,
            )
            try:
                _rmtree_dir_fd_safe(dir_fd)
            finally:
                os.close(dir_fd)
            os.rmdir(name, dir_fd=parent_fd)
            return True, True

        os.unlink(name, dir_fd=parent_fd)
        return True, True
    except OSError:
        if ignore_errors:
            return False, True
        raise
    finally:
        if parent_fd is not None:
            os.close(parent_fd)


def remove_owned_build_path(
    tmp_dir: Path,
    candidate: Path,
    *,
    ignore_errors: bool = False,
) -> tuple[bool, bool]:
    """Safely delete a task-owned `build-*` path inside `tmp_dir` without following external symlinks."""
    return remove_owned_tmp_path(
        tmp_dir,
        candidate,
        prefixes=_BUILD_OWNED_DIR_PREFIXES,
        ignore_errors=ignore_errors,
    )


def _recover_wheel_acquire(
    config: PyShareConfig,
    db: RegistryDB,
    journal: TransactionJournal,
    entry: dict[str, Any],
) -> RecoveryAction:
    """Clean up temporary download/sdist build staging dir of an interrupted wheel acquisition."""
    tx_id = entry["tx_id"]
    phase = entry["phase"]
    data = entry["data"]

    cleaned_name: str | None = None
    skipped: str | None = None
    raw_dir = data.get("download_dir")
    if isinstance(raw_dir, str) and raw_dir:
        candidate = Path(raw_dir)
        existed = candidate.is_symlink() or candidate.exists()
        removed, is_owned = remove_owned_tmp_path(
            config.tmp_dir,
            candidate,
            prefixes=_ACQUIRE_OWNED_DIR_PREFIXES,
            ignore_errors=True,
        )
        if not is_owned:
            skipped = str(candidate)
        elif existed and removed:
            cleaned_name = candidate.name

    journal.commit_and_remove(entry)
    detail = (
        f"Cleaned interrupted wheel_acquire at phase '{phase}': {cleaned_name}"
        if cleaned_name
        else f"Cleared interrupted wheel_acquire at phase '{phase}'"
    )
    if skipped:
        detail += f" (preserved non-task path: {skipped})"
    return RecoveryAction(
        tx_id=tx_id,
        kind="wheel_acquire",
        outcome="rolled_back",
        detail=detail,
    )


def _recover_package_build(
    config: PyShareConfig,
    db: RegistryDB,
    journal: TransactionJournal,
    entry: dict[str, Any],
) -> RecoveryAction:
    """Clean up task-owned staging directories of an interrupted package_build transaction."""
    tx_id = entry["tx_id"]
    phase = entry["phase"]
    data = entry["data"]

    cleaned: list[str] = []
    skipped_unowned: list[str] = []
    raw_owned = data.get("owned_dirs", [])
    if isinstance(raw_owned, list):
        for raw_dir in raw_owned:
            if not isinstance(raw_dir, str) or not raw_dir:
                continue
            candidate = Path(raw_dir)
            existed_before = candidate.is_symlink() or candidate.exists()
            removed, is_owned = remove_owned_build_path(
                config.tmp_dir, candidate, ignore_errors=True
            )
            if not is_owned:
                skipped_unowned.append(str(candidate))
            elif existed_before and removed:
                cleaned.append(candidate.name)

    journal.commit_and_remove(entry)
    detail = (
        f"Cleaned interrupted package_build at phase '{phase}': "
        + (", ".join(cleaned) if cleaned else "no remaining build dirs")
    )
    if skipped_unowned:
        detail += f" (preserved non-task paths: {', '.join(skipped_unowned)})"
    return RecoveryAction(
        tx_id=tx_id,
        kind="package_build",
        outcome="rolled_back",
        detail=detail,
    )
