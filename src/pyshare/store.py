"""Central immutable package store operations for PyShare."""

from __future__ import annotations

import json
import shutil
from pathlib import Path

from packaging.utils import canonicalize_name

from pyshare.config import PyShareConfig, STORE_META_FILENAME
from pyshare.db import RegistryDB, StorePackageRecord
from pyshare.env import is_tag_set_compatible
from pyshare.exceptions import StoreError
from pyshare.wheel import (
    compute_sha256,
    extract_wheel_to_store,
    make_writable_recursive,
    validate_wheel,
)


class PackageStore:
    """Manages central physical package storage in ~/.pyshare/store/."""

    def __init__(self, config: PyShareConfig, db: RegistryDB) -> None:
        self.config = config
        self.db = db

    def entry_path(self, name: str, version: str, tag_key: str) -> Path:
        """Return the canonical store directory for (name, version, tag_key)."""
        return self.config.store_dir / canonicalize_name(name) / version / tag_key

    def find_compatible(
        self, name: str, version: str, env_tags: list[str]
    ) -> StorePackageRecord | None:
        """Return the best ABI/platform-compatible store entry for (name, version)."""
        canon = canonicalize_name(name)
        candidates = self.db.find_store_candidates(canon, version)
        best_pkg: StorePackageRecord | None = None
        best_rank: int | None = None

        for cand in candidates:
            sp_path = Path(cand.store_path)
            if not (sp_path.is_dir() and (sp_path / STORE_META_FILENAME).is_file()):
                continue
            rank = is_tag_set_compatible(cand.wheel_tags, env_tags)
            if rank is not None and (best_rank is None or rank < best_rank):
                best_rank = rank
                best_pkg = cand

        return best_pkg

    def ingest_wheel(self, wheel_path: Path) -> StorePackageRecord:
        """Validate, extract, protect, and register a wheel in the central store."""
        info = validate_wheel(wheel_path)
        existing = self.db.get_store_package(info.name, info.version, info.tag_key)
        target_dir = self.entry_path(info.name, info.version, info.tag_key)

        if existing is not None and Path(existing.store_path).is_dir():
            if existing.wheel_sha256 != info.wheel_sha256:
                raise StoreError(
                    f"Store conflict for {info.name}=={info.version} ({info.tag_key}): "
                    f"existing sha256 {existing.wheel_sha256[:12]} differs from {info.wheel_sha256[:12]}"
                )
            return existing

        extracted = extract_wheel_to_store(
            wheel_path=wheel_path,
            target_dir=target_dir,
            tmp_dir=self.config.tmp_dir,
            wheel_info=info,
        )
        return self.db.upsert_store_package(
            name=info.name,
            version=info.version,
            tag_key=info.tag_key,
            wheel_tags=info.wheel_tags,
            wheel_filename=info.wheel_filename,
            wheel_sha256=info.wheel_sha256,
            store_path=extracted.store_path,
            is_purelib=info.is_purelib,
            total_bytes=extracted.total_bytes,
            disk_bytes=extracted.disk_bytes,
            file_count=extracted.file_count,
        )

    @staticmethod
    def read_metadata(store_pkg: StorePackageRecord) -> dict:
        """Load .pyshare-meta.json for a store entry."""
        meta_path = Path(store_pkg.store_path) / STORE_META_FILENAME
        if not meta_path.is_file():
            raise StoreError(
                f"Missing store metadata for {store_pkg.name}=={store_pkg.version}: {meta_path}"
            )
        return json.loads(meta_path.read_text(encoding="utf-8"))

    def remove_unused_entry(self, store_pkg: StorePackageRecord) -> None:
        """Delete an unused store entry from DB and disk safely."""
        # Enforce ref_count == 0 in DB first before touching disk
        self.db.delete_store_package_if_unused(store_pkg.id)
        entry_dir = Path(store_pkg.store_path)
        if entry_dir.exists():
            make_writable_recursive(entry_dir)
            shutil.rmtree(entry_dir)
            self._prune_empty_parents(entry_dir.parent)

    def _prune_empty_parents(self, directory: Path) -> None:
        """Remove empty <version>/ and <package>/ directories up to store_dir."""
        store_root = self.config.store_dir.resolve()
        current = directory
        while current.resolve() != store_root and store_root in current.resolve().parents:
            try:
                if current.exists() and not any(current.iterdir()):
                    current.rmdir()
                    current = current.parent
                else:
                    break
            except OSError:
                break
