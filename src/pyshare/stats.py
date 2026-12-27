"""Storage analyzer and disk savings calculator for PyShare."""

from __future__ import annotations

from dataclasses import dataclass
from pathlib import Path

from pyshare.config import PyShareConfig
from pyshare.db import RegistryDB


@dataclass(frozen=True)
class PackageSavings:
    name: str
    version: str
    tag_key: str
    ref_count: int
    dependents: list[str]
    physical_bytes: int
    virtual_bytes: int
    saved_bytes: int


@dataclass(frozen=True)
class StorageStats:
    project_count: int
    store_package_count: int
    shared_package_count: int
    unused_package_count: int
    physical_bytes: int
    physical_disk_bytes: int
    virtual_bytes: int
    saved_bytes: int
    savings_percent: float
    reclaimable_bytes: int
    cache_bytes: int
    packages: list[PackageSavings]


def format_bytes(num_bytes: int) -> str:
    """Format byte count as human-readable size."""
    value = float(num_bytes)
    for unit in ("B", "KB", "MB", "GB", "TB"):
        if value < 1024.0 or unit == "TB":
            if unit == "B":
                return f"{int(value)} B"
            return f"{value:.2f} {unit}"
        value /= 1024.0
    return f"{num_bytes} B"


def _dir_file_bytes(path: Path) -> int:
    if not path.exists():
        return 0
    return sum(p.stat().st_size for p in path.rglob("*") if p.is_file() and not p.is_symlink())


def compute_storage_stats(config: PyShareConfig, db: RegistryDB) -> StorageStats:
    """Analyze physical store size vs virtual duplicated size across projects."""
    projects = db.list_projects()
    store_pkgs = db.list_store_packages()
    dependents_map = db.get_all_store_dependents()

    local_counts: dict[int, int] = {}
    with db._connect() as conn:
        for row in conn.execute(
            "SELECT store_package_id, COUNT(*) AS cnt FROM project_packages "
            "WHERE storage_mode = 'local' GROUP BY store_package_id"
        ).fetchall():
            local_counts[int(row["store_package_id"])] = int(row["cnt"])

    physical_bytes = 0
    physical_disk_bytes = 0
    virtual_bytes = 0
    reclaimable_bytes = 0
    shared_count = 0
    unused_count = 0
    pkg_rows: list[PackageSavings] = []

    for sp in store_pkgs:
        dependents = dependents_map.get(sp.id, [])
        ref_count = len(dependents)
        local_cnt = local_counts.get(sp.id, 0)
        shared_cnt = max(0, ref_count - local_cnt)
        phys = sp.total_bytes + (sp.total_bytes * local_cnt)
        virt = sp.total_bytes * ref_count
        saved = max(0, (shared_cnt - 1) * sp.total_bytes) if shared_cnt >= 2 else 0

        physical_bytes += phys
        physical_disk_bytes += sp.disk_bytes + (sp.disk_bytes * local_cnt)
        virtual_bytes += virt
        if shared_cnt >= 2:
            shared_count += 1
        elif ref_count == 0:
            unused_count += 1
            reclaimable_bytes += sp.total_bytes

        pkg_rows.append(
            PackageSavings(
                name=sp.name,
                version=sp.version,
                tag_key=sp.tag_key,
                ref_count=ref_count,
                dependents=dependents,
                physical_bytes=phys,
                virtual_bytes=virt,
                saved_bytes=saved,
            )
        )

    saved_bytes = max(0, virtual_bytes - physical_bytes)
    savings_pct = (saved_bytes / virtual_bytes * 100.0) if virtual_bytes > 0 else 0.0
    cache_bytes = _dir_file_bytes(config.cache_dir)

    return StorageStats(
        project_count=len(projects),
        store_package_count=len(store_pkgs),
        shared_package_count=shared_count,
        unused_package_count=unused_count,
        physical_bytes=physical_bytes,
        physical_disk_bytes=physical_disk_bytes,
        virtual_bytes=virtual_bytes,
        saved_bytes=saved_bytes,
        savings_percent=savings_pct,
        reclaimable_bytes=reclaimable_bytes,
        cache_bytes=cache_bytes,
        packages=pkg_rows,
    )
