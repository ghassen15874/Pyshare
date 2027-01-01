"""Central immutable package store operations for PyShare."""

from __future__ import annotations

import json
import os
import shutil
import stat
import uuid
from pathlib import Path

from packaging.utils import canonicalize_name

from pyshare.config import PyShareConfig, STORE_META_FILENAME
from pyshare.db import RegistryDB, StorePackageRecord
from pyshare.env import is_tag_set_compatible
from pyshare.exceptions import IntegrityError, StoreError
from pyshare.journal import TransactionJournal, fsync_dir
from pyshare.locks import LockManager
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
        self.locks = LockManager(config)
        self.journal = TransactionJournal(config)

    def entry_path(self, name: str, version: str, tag_key: str) -> Path:
        """Return the canonical store directory for (name, version, tag_key)."""
        return self.config.store_dir / canonicalize_name(name) / version / tag_key

    def _assert_inside_store(self, path: Path) -> Path:
        store_root = self.config.store_dir.resolve()
        resolved = path.resolve()
        if resolved == store_root or store_root not in resolved.parents:
            raise StoreError(
                f"Refusing store operation outside managed store {store_root}: {path}"
            )
        return resolved

    def verify_entry(
        self,
        store_pkg: StorePackageRecord,
        *,
        verify_hashes: bool = True,
        verify_permissions: bool = True,
    ) -> dict:
        """Verify store entry integrity, immutability permissions, and file digests."""
        entry_dir = Path(store_pkg.store_path)
        label = f"{store_pkg.name}=={store_pkg.version} ({store_pkg.tag_key})"

        if entry_dir.is_symlink() or not entry_dir.is_dir():
            raise IntegrityError(f"Store directory invalid or missing for {label}: {entry_dir}")

        self._assert_inside_store(entry_dir)
        meta_path = entry_dir / STORE_META_FILENAME
        if meta_path.is_symlink() or not meta_path.is_file():
            raise IntegrityError(f"Missing store metadata for {label}: {meta_path}")

        try:
            meta = json.loads(meta_path.read_text(encoding="utf-8"))
        except Exception as exc:
            raise IntegrityError(f"Corrupt metadata JSON for {label}: {exc}") from exc

        euid = os.geteuid()
        expected_sets: dict[str, set[str]] = {}
        for subdir_name, key in (
            ("files", "files"),
            ("scripts", "scripts"),
            ("prefix", "prefix_files"),
        ):
            base = entry_dir / subdir_name
            rel_map = meta.get(key, {})
            expected_sets[subdir_name] = set(rel_map.keys())
            for rel_posix, info in rel_map.items():
                fp = base / rel_posix
                if fp.is_symlink() or not fp.is_file():
                    raise IntegrityError(f"Missing or invalid store file for {label}: {fp}")
                st = fp.stat()
                if euid != 0 and st.st_uid != euid:
                    raise IntegrityError(
                        f"Unexpected file ownership (uid={st.st_uid}) in store for {label}: {fp}"
                    )
                if verify_permissions:
                    mode = stat.S_IMODE(st.st_mode)
                    if mode & (stat.S_IWUSR | stat.S_IWGRP | stat.S_IWOTH):
                        raise IntegrityError(
                            f"Store file is writable ({oct(mode)}) for {label}: {fp}"
                        )
                if verify_hashes and compute_sha256(fp) != info.get("sha256"):
                    raise IntegrityError(
                        f"SHA-256 mismatch for store file in {label}: {fp}"
                    )

            if base.exists():
                if base.is_symlink():
                    raise IntegrityError(f"Unexpected symlink inside store for {label}: {base}")
                expected = expected_sets[subdir_name]
                for root, dirs, files in os.walk(base, followlinks=False):
                    root_p = Path(root)
                    if verify_permissions:
                        dmode = stat.S_IMODE(root_p.stat().st_mode)
                        if dmode & (stat.S_IWUSR | stat.S_IWGRP | stat.S_IWOTH):
                            raise IntegrityError(
                                f"Store directory is writable ({oct(dmode)}) for {label}: {root_p}"
                            )
                    for d in dirs:
                        if (root_p / d).is_symlink():
                            raise IntegrityError(
                                f"Unexpected symlink directory in store for {label}: {root_p / d}"
                            )
                    for fname in files:
                        fp = root_p / fname
                        if fp.is_symlink():
                            raise IntegrityError(
                                f"Unexpected symlink file in store for {label}: {fp}"
                            )
                        rel = fp.relative_to(base).as_posix()
                        if rel not in expected:
                            raise IntegrityError(
                                f"Unexpected untracked file in store for {label}: {fp}"
                            )

        if verify_permissions:
            root_mode = stat.S_IMODE(entry_dir.stat().st_mode)
            if root_mode & (stat.S_IWUSR | stat.S_IWGRP | stat.S_IWOTH):
                raise IntegrityError(
                    f"Store entry root is writable ({oct(root_mode)}) for {label}: {entry_dir}"
                )

        return meta

    def find_compatible(
        self,
        name: str,
        version: str,
        env_tags: list[str],
        *,
        verify: bool = True,
        expected_sha256: str | None = None,
        expected_tag_key: str | None = None,
    ) -> StorePackageRecord | None:
        """Return the best ABI/platform-compatible verified store entry for (name, version).

        When ``expected_sha256`` is supplied, an existing entry is reused only if
        its registered ``wheel_sha256`` matches ``expected_sha256``. Mismatching
        hash conflicts for the same package identity raise ``StoreError`` rather
        than silently reusing different bytes.
        """
        canon = canonicalize_name(name)
        candidates = self.db.find_store_candidates(canon, version)
        norm_expected = expected_sha256.strip().lower() if expected_sha256 else None

        compatible: list[tuple[int, StorePackageRecord]] = []
        for cand in candidates:
            sp_path = Path(cand.store_path)
            if not (sp_path.is_dir() and (sp_path / STORE_META_FILENAME).is_file()):
                continue
            rank = is_tag_set_compatible(cand.wheel_tags, env_tags)
            if rank is not None:
                compatible.append((rank, cand))

        best_pkg: StorePackageRecord | None = None
        if norm_expected is not None:
            exact_matches = [
                (rank, cand)
                for rank, cand in compatible
                if (cand.wheel_sha256 or "").lower() == norm_expected
            ]
            if exact_matches:
                exact_matches.sort(key=lambda pair: pair[0])
                best_pkg = exact_matches[0][1]
            else:
                conflicting = [
                    cand
                    for _rank, cand in compatible
                    if expected_tag_key is None or cand.tag_key == expected_tag_key
                ]
                if conflicting:
                    conflict_rec = conflicting[0]
                    raise StoreError(
                        f"Store conflict for {canon}=={version} ({conflict_rec.tag_key}): "
                        f"registered sha256 {(conflict_rec.wheel_sha256 or 'none')[:12]} "
                        f"differs from expected {norm_expected[:12]}"
                    )
        elif compatible:
            compatible.sort(key=lambda pair: pair[0])
            best_pkg = compatible[0][1]

        if best_pkg is not None and verify:
            meta = self.verify_entry(best_pkg, verify_hashes=True, verify_permissions=True)
            meta_sha = meta.get("wheel_sha256")
            if (
                norm_expected is not None
                and isinstance(meta_sha, str)
                and meta_sha
                and meta_sha.lower() != norm_expected
            ):
                raise IntegrityError(
                    f"Store metadata wheel_sha256 mismatch for {canon}=={version} "
                    f"({best_pkg.tag_key}): metadata {meta_sha[:12]} differs from expected {norm_expected[:12]}"
                )

        return best_pkg

    def ingest_wheel(self, wheel_path: Path) -> StorePackageRecord:
        """Validate, extract, protect, and register a wheel in the central store."""
        info = validate_wheel(wheel_path)
        target_dir = self.entry_path(info.name, info.version, info.tag_key)
        self._assert_inside_store(target_dir)

        with self.locks.store_entry_lock(
            info.name, info.version, info.tag_key, operation="ingest_wheel"
        ):
            existing = self.db.get_store_package(info.name, info.version, info.tag_key)
            if existing is not None and Path(existing.store_path).is_dir():
                if existing.wheel_sha256 != info.wheel_sha256:
                    raise StoreError(
                        f"Store conflict for {info.name}=={info.version} ({info.tag_key}): "
                        f"existing sha256 {existing.wheel_sha256[:12]} differs from {info.wheel_sha256[:12]}"
                    )
                self.verify_entry(existing, verify_hashes=True, verify_permissions=True)
                return existing

            if target_dir.exists() or target_dir.is_symlink():
                if target_dir.is_symlink():
                    target_dir.unlink()
                else:
                    make_writable_recursive(target_dir)
                    shutil.rmtree(target_dir)

            stage_dir = (
                self.config.tmp_dir
                / f"stage-{info.name}-{info.version}-{uuid.uuid4().hex[:8]}"
            )
            tx = self.journal.begin(
                "store_ingest",
                "staged",
                {
                    "name": info.name,
                    "version": info.version,
                    "tag_key": info.tag_key,
                    "stage_dir": str(stage_dir),
                    "target_dir": str(target_dir),
                    "wheel_filename": info.wheel_filename,
                    "wheel_sha256": info.wheel_sha256,
                },
            )
            try:
                extracted = extract_wheel_to_store(
                    wheel_path=wheel_path,
                    target_dir=target_dir,
                    tmp_dir=self.config.tmp_dir,
                    wheel_info=info,
                    stage_dir=stage_dir,
                )
                self.journal.advance(tx, "committed_fs")

                rec = self.db.upsert_store_package(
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
                self.journal.advance(
                    tx, "committed_db", {"store_package_id": rec.id}
                )
                self.journal.commit_and_remove(tx)
                return rec
            except Exception:
                if tx.get("phase") == "committed_fs":
                    existing_db = self.db.get_store_package(
                        info.name, info.version, info.tag_key
                    )
                    if existing_db is None and target_dir.exists():
                        make_writable_recursive(target_dir)
                        shutil.rmtree(target_dir, ignore_errors=True)
                        fsync_dir(target_dir.parent)
                        self._prune_empty_parents(target_dir.parent)
                if stage_dir.exists():
                    make_writable_recursive(stage_dir)
                    shutil.rmtree(stage_dir, ignore_errors=True)
                self.journal.commit_and_remove(tx)
                raise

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
        """Delete an unused store entry from disk and DB with journal protection."""
        entry_dir = Path(store_pkg.store_path)
        self._assert_inside_store(entry_dir)

        with self.locks.store_entry_lock(
            store_pkg.name,
            store_pkg.version,
            store_pkg.tag_key,
            operation="gc_remove",
        ):
            dependents = self.db.get_store_dependents(store_pkg.id)
            if dependents:
                raise StoreError(
                    f"Cannot remove {store_pkg.name}=={store_pkg.version}: still referenced by {dependents}"
                )
            if store_pkg.id in self.journal.active_store_package_ids():
                raise StoreError(
                    f"Cannot remove {store_pkg.name}=={store_pkg.version}: protected by active transaction"
                )

            trash_dir = (
                self.config.tmp_dir
                / f"gc-trash-{store_pkg.name}-{store_pkg.version}-{uuid.uuid4().hex[:8]}"
            )
            tx = self.journal.begin(
                "gc_delete",
                "pending",
                {
                    "store_package_id": store_pkg.id,
                    "name": store_pkg.name,
                    "version": store_pkg.version,
                    "tag_key": store_pkg.tag_key,
                    "store_path": str(entry_dir),
                    "trash_path": str(trash_dir),
                },
            )
            try:
                if entry_dir.exists():
                    self.config.ensure_dirs()
                    os.chmod(entry_dir, 0o755)
                    os.replace(entry_dir, trash_dir)
                    fsync_dir(entry_dir.parent)
                    fsync_dir(trash_dir.parent)
                    self.journal.advance(tx, "moved_to_trash")

                self.db.delete_store_package_if_unused(store_pkg.id)
                self.journal.advance(tx, "deleted_db")

                if trash_dir.exists():
                    make_writable_recursive(trash_dir)
                    shutil.rmtree(trash_dir)
                self._prune_empty_parents(entry_dir.parent)
                self.journal.commit_and_remove(tx)
            except Exception:
                if tx.get("phase") == "moved_to_trash" and trash_dir.exists() and not entry_dir.exists():
                    entry_dir.parent.mkdir(parents=True, exist_ok=True)
                    os.replace(trash_dir, entry_dir)
                    os.chmod(entry_dir, 0o555)
                    self.journal.commit_and_remove(tx)
                raise

    def _prune_empty_parents(self, directory: Path) -> None:
        """Remove empty <version>/ and <package>/ directories up to store_dir."""
        store_root = self.config.store_dir.resolve()
        current = directory
        while current.resolve() != store_root and store_root in current.resolve().parents:
            try:
                if current.exists() and not any(current.iterdir()):
                    parent = current.parent
                    current.rmdir()
                    fsync_dir(parent)
                    current = parent
                else:
                    break
            except OSError:
                break
