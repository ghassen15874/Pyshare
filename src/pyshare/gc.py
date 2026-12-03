"""Safe garbage collection for unused central store packages and cache."""

from __future__ import annotations

import shutil
from dataclasses import dataclass
from pathlib import Path

from pyshare.config import PyShareConfig
from pyshare.db import RegistryDB, StorePackageRecord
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

    @property
    def total_reclaimed_bytes(self) -> int:
        return self.reclaimed_store_bytes + self.reclaimed_cache_bytes


def run_gc(
    config: PyShareConfig,
    db: RegistryDB,
    *,
    dry_run: bool = False,
    include_cache: bool = False,
) -> GCReport:
    """Safely remove unreferenced store entries (and optionally cached wheels)."""
    store = PackageStore(config, db)
    unused = db.list_unused_store_packages()

    removed_packages: list[StorePackageRecord] = []
    reclaimed_store_bytes = 0

    for pkg in unused:
        # Double-check zero references right before removal
        dependents = db.get_store_dependents(pkg.id)
        if dependents:
            continue
        reclaimed_store_bytes += pkg.total_bytes
        if not dry_run:
            store.remove_unused_entry(pkg)
        removed_packages.append(pkg)

    reclaimed_cache_bytes = 0
    removed_cache_files = 0

    # Always clean stale temp staging dirs when not dry_run
    if config.tmp_dir.exists():
        for entry in list(config.tmp_dir.iterdir()):
            if entry.is_dir():
                size = sum(f.stat().st_size for f in entry.rglob("*") if f.is_file())
                reclaimed_cache_bytes += size
                removed_cache_files += 1
                if not dry_run:
                    make_writable_recursive(entry)
                    shutil.rmtree(entry, ignore_errors=True)
            elif entry.is_file():
                reclaimed_cache_bytes += entry.stat().st_size
                removed_cache_files += 1
                if not dry_run:
                    entry.unlink()

    if include_cache and config.wheel_cache_dir.exists():
        for whl in list(config.wheel_cache_dir.iterdir()):
            if whl.is_file():
                reclaimed_cache_bytes += whl.stat().st_size
                removed_cache_files += 1
                if not dry_run:
                    whl.unlink()

    return GCReport(
        dry_run=dry_run,
        removed_packages=removed_packages,
        reclaimed_store_bytes=reclaimed_store_bytes,
        reclaimed_cache_bytes=reclaimed_cache_bytes,
        removed_cache_files=removed_cache_files,
    )
