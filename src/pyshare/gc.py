"""Safe garbage collection for unused central store packages and cache."""

from __future__ import annotations

import shutil
from dataclasses import dataclass
from pathlib import Path

from pyshare.config import PyShareConfig
from pyshare.db import RegistryDB, StorePackageRecord
from pyshare.journal import (
    TransactionJournal,
    _collect_live_tmp_paths,
    recover_pending_transactions,
)
from pyshare.locks import LockManager
from pyshare.store import PackageStore
from pyshare.wheel import make_writable_recursive


@dataclass(frozen=True)
class GCReport:
    """Summary of garbage collection findings and deletions."""

    dry_run: bool
    removed_packages: list[StorePackageRecord]
    reclaimed_store_bytes: int
    reclaimed_cache_bytes: int
    removed_cache_files: int
    orphaned_dirs: tuple[str, ...] = ()
    errors: tuple[str, ...] = ()

    @property
    def total_reclaimed_bytes(self) -> int:
        return self.reclaimed_store_bytes + self.reclaimed_cache_bytes


def _find_orphaned_store_dirs(
    config: PyShareConfig,
    known_paths: set[str],
    active_paths: set[str],
) -> list[Path]:
    """Find leaf store directories (<pkg>/<ver>/<tag>) not registered in SQLite or active tx."""
    store_root = config.store_dir
    if not store_root.is_dir():
        return []

    orphans: list[Path] = []
    for pkg_dir in sorted(store_root.iterdir()):
        if not pkg_dir.is_dir() or pkg_dir.is_symlink():
            continue
        for ver_dir in sorted(pkg_dir.iterdir()):
            if not ver_dir.is_dir() or ver_dir.is_symlink():
                continue
            for tag_dir in sorted(ver_dir.iterdir()):
                if tag_dir.is_symlink():
                    continue
                resolved = str(tag_dir.resolve())
                if resolved not in known_paths and resolved not in active_paths:
                    orphans.append(tag_dir)
    return orphans


def _dir_bytes(path: Path) -> int:
    if not path.exists():
        return 0
    return sum(
        f.stat().st_size
        for f in path.rglob("*")
        if f.is_file() and not f.is_symlink()
    )


def run_gc(
    config: PyShareConfig,
    db: RegistryDB,
    *,
    dry_run: bool = False,
    include_cache: bool = False,
) -> GCReport:
    """Safely remove unreferenced store entries, orphaned store dirs, and cache."""
    locks = LockManager(config)
    with locks.gc_exclusive(operation="gc"):
        if not dry_run:
            recover_pending_transactions(config, db, acquire_lock=False)

        store = PackageStore(config, db)
        journal = TransactionJournal(config)
        active_pkg_ids = journal.active_store_package_ids()
        active_paths = journal.active_store_paths()

        unused = db.list_unused_store_packages()
        removed_packages: list[StorePackageRecord] = []
        reclaimed_store_bytes = 0

        for pkg in unused:
            if pkg.id in active_pkg_ids:
                continue
            if str(Path(pkg.store_path).resolve()) in active_paths:
                continue
            dependents = db.get_store_dependents(pkg.id)
            if dependents:
                continue
            reclaimed_store_bytes += pkg.total_bytes
            if not dry_run:
                store.remove_unused_entry(pkg)
            removed_packages.append(pkg)

        known_paths = {
            str(Path(sp.store_path).resolve()) for sp in db.list_store_packages()
        }
        orphans = _find_orphaned_store_dirs(config, known_paths, active_paths)
        orphaned_strs: list[str] = []
        for orphan_dir in orphans:
            store._assert_inside_store(orphan_dir)
            reclaimed_store_bytes += _dir_bytes(orphan_dir)
            orphaned_strs.append(str(orphan_dir))
            if not dry_run:
                make_writable_recursive(orphan_dir)
                shutil.rmtree(orphan_dir, ignore_errors=True)
                store._prune_empty_parents(orphan_dir.parent)

        reclaimed_cache_bytes = 0
        removed_cache_files = 0
        cache_errors: list[str] = []

        if config.tmp_dir.exists():
            live_tmp_paths = _collect_live_tmp_paths(journal.list_entries())

            for entry in list(config.tmp_dir.iterdir()):
                if str(entry.resolve()) in live_tmp_paths:
                    continue
                if entry.is_dir():
                    size = _dir_bytes(entry)
                    reclaimed_cache_bytes += size
                    removed_cache_files += 1
                    if not dry_run:
                        try:
                            make_writable_recursive(entry)
                            shutil.rmtree(entry)
                        except OSError as exc:
                            cache_errors.append(f"Failed cleaning tmp dir {entry.name}: {exc}")
                elif entry.is_file() or entry.is_symlink():
                    size = entry.stat().st_size if not entry.is_symlink() else 0
                    reclaimed_cache_bytes += size
                    removed_cache_files += 1
                    if not dry_run:
                        try:
                            entry.unlink()
                        except OSError as exc:
                            cache_errors.append(f"Failed removing tmp item {entry.name}: {exc}")

        metadata_cache_dir = config.cache_dir / "metadata"
        if include_cache and metadata_cache_dir.exists():
            for entry in sorted(metadata_cache_dir.iterdir()):
                if entry.is_symlink():
                    removed_cache_files += 1
                    if not dry_run:
                        try:
                            entry.unlink()
                        except OSError as exc:
                            cache_errors.append(
                                f"Failed removing metadata cache link {entry.name}: {exc}"
                            )
                elif entry.is_dir():
                    size = _dir_bytes(entry)
                    file_cnt = sum(
                        1 for f in entry.rglob("*") if f.is_file() and not f.is_symlink()
                    )
                    reclaimed_cache_bytes += size
                    removed_cache_files += max(1, file_cnt)
                    if not dry_run:
                        try:
                            make_writable_recursive(entry)
                            shutil.rmtree(entry)
                        except OSError as exc:
                            cache_errors.append(
                                f"Failed cleaning metadata cache dir {entry.name}: {exc}"
                            )
                elif entry.is_file():
                    size = entry.stat().st_size
                    reclaimed_cache_bytes += size
                    removed_cache_files += 1
                    if not dry_run:
                        try:
                            entry.unlink()
                        except OSError as exc:
                            cache_errors.append(
                                f"Failed removing metadata cache file {entry.name}: {exc}"
                            )

        if not dry_run:
            db.checkpoint()

        return GCReport(
            dry_run=dry_run,
            removed_packages=removed_packages,
            reclaimed_store_bytes=reclaimed_store_bytes,
            reclaimed_cache_bytes=reclaimed_cache_bytes,
            removed_cache_files=removed_cache_files,
            orphaned_dirs=tuple(orphaned_strs),
            errors=tuple(cache_errors),
        )
