"""Integrity verification and symlink repair for store entries and projects."""

from __future__ import annotations

import json
import os
import stat
from dataclasses import dataclass
from pathlib import Path

from pyshare.config import LOCKFILE_FILENAME, MANIFEST_FILENAME, PyShareConfig, STORE_META_FILENAME
from pyshare.db import ProjectRecord, RegistryDB, StorePackageRecord
from pyshare.env import inspect_python_env
from pyshare.gc import _find_orphaned_store_dirs
from pyshare.journal import TransactionJournal, atomic_write_json_durable, recover_pending_transactions
from pyshare.linker import copy_package_to_env_writable, link_package_to_env
from pyshare.lockfile import build_lockfile_v2, validate_lockfile_payload
from pyshare.locks import LockManager, is_pid_alive
from pyshare.metadata import MetadataIndex, TargetEnvironment
from pyshare.wheel import compute_sha256


@dataclass(frozen=True)
class IntegrityIssue:
    """Single integrity violation found during verification."""

    scope: str  # "store" | "project" | "registry"
    target: str
    kind: str
    detail: str
    repairable: bool = False


@dataclass(frozen=True)
class IntegrityReport:
    """Aggregate report from verifying central store and project environments."""

    checked_store_packages: int
    checked_projects: int
    issues: list[IntegrityIssue]
    repaired_count: int = 0

    @property
    def ok(self) -> bool:
        return len(self.issues) == 0


def check_integrity(
    config: PyShareConfig,
    db: RegistryDB,
    *,
    project_name: str | None = None,
    repair: bool = False,
) -> IntegrityReport:
    """Verify SHA-256 digests, read-only permissions, registry consistency, and symlinks."""
    locks = LockManager(config)
    lock_cm = (
        locks.gc_exclusive(operation="check_repair")
        if repair
        else locks.gc_shared(operation="check")
    )
    with lock_cm:
        issues: list[IntegrityIssue] = []
        repaired_count = 0

        if repair:
            rec_rep = recover_pending_transactions(config, db, acquire_lock=False)
            repaired_count += len(
                [a for a in rec_rep.actions if a.outcome != "skipped_live"]
            )

        store_pkgs = db.list_store_packages()
        for sp in store_pkgs:
            sp_issues, sp_fixed = _verify_store_package(sp, repair=repair)
            issues.extend(sp_issues)
            repaired_count += sp_fixed

        journal = TransactionJournal(config)
        active_paths = journal.active_store_paths()

        if project_name is None:
            known_paths = {
                str(Path(sp.store_path).resolve()) for sp in store_pkgs
            }
            for orphan in _find_orphaned_store_dirs(config, known_paths, active_paths):
                issues.append(
                    IntegrityIssue(
                        scope="store",
                        target=orphan.name,
                        kind="orphaned_store_dir",
                        detail=f"Orphaned store directory not registered in SQLite: {orphan}",
                        repairable=False,
                    )
                )

            # Check for non-live pending journals
            for entry in journal.list_entries():
                pid = entry.get("pid", -1)
                if not (isinstance(pid, int) and pid > 0 and is_pid_alive(pid)):
                    issues.append(
                        IntegrityIssue(
                            scope="registry",
                            target=str(entry.get("tx_id")),
                            kind="pending_journal",
                            detail=(
                                f"Interrupted {entry.get('kind')} transaction at phase "
                                f"'{entry.get('phase')}' (run `pyshare recover`)"
                            ),
                            repairable=True,
                        )
                    )

            # Verify projects.json matches SQLite projects
            reg_issues, reg_fixed = _verify_projects_json(config, db, repair=repair)
            issues.extend(reg_issues)
            repaired_count += reg_fixed

        if project_name is not None:
            projects = [db.get_project(project_name)]
        else:
            projects = db.list_projects()

        for proj in projects:
            proj_issues, fixed = _verify_project(db, proj, repair=repair)
            issues.extend(proj_issues)
            repaired_count += fixed

        return IntegrityReport(
            checked_store_packages=len(store_pkgs),
            checked_projects=len(projects),
            issues=issues,
            repaired_count=repaired_count,
        )


def _verify_projects_json(
    config: PyShareConfig, db: RegistryDB, *, repair: bool
) -> tuple[list[IntegrityIssue], int]:
    issues: list[IntegrityIssue] = []
    repaired = 0
    expected_names = {p.name for p in db.list_projects()}
    pjson = config.projects_json_path
    mismatch_detail: str | None = None

    if not pjson.is_file():
        mismatch_detail = f"Missing registry snapshot: {pjson}"
    else:
        try:
            data = json.loads(pjson.read_text(encoding="utf-8"))
            snap_names = set(data.get("projects", {}).keys())
            if snap_names != expected_names:
                mismatch_detail = (
                    f"projects.json out of sync with SQLite "
                    f"(missing={sorted(expected_names - snap_names)}, "
                    f"extra={sorted(snap_names - expected_names)})"
                )
        except Exception as exc:
            mismatch_detail = f"Corrupt projects.json: {exc}"

    if mismatch_detail:
        if repair:
            db.sync_projects_json()
            repaired += 1
        else:
            issues.append(
                IntegrityIssue(
                    scope="registry",
                    target="projects.json",
                    kind="registry_mismatch",
                    detail=mismatch_detail,
                    repairable=True,
                )
            )
    return issues, repaired


def _verify_store_package(
    sp: StorePackageRecord, *, repair: bool = False
) -> tuple[list[IntegrityIssue], int]:
    issues: list[IntegrityIssue] = []
    repaired = 0
    entry_dir = Path(sp.store_path)
    label = f"{sp.name}=={sp.version} ({sp.tag_key})"

    if entry_dir.is_symlink() or not entry_dir.is_dir():
        issues.append(
            IntegrityIssue(
                scope="store",
                target=label,
                kind="missing_dir",
                detail=f"Store directory is missing: {entry_dir}",
            )
        )
        return issues, 0

    meta_path = entry_dir / STORE_META_FILENAME
    if not meta_path.is_file():
        issues.append(
            IntegrityIssue(
                scope="store",
                target=label,
                kind="missing_file",
                detail=f"Missing metadata file: {meta_path}",
            )
        )
        return issues, 0

    try:
        meta = json.loads(meta_path.read_text(encoding="utf-8"))
        if not isinstance(meta, dict):
            raise ValueError("metadata root is not a JSON object")
    except Exception as exc:
        issues.append(
            IntegrityIssue(
                scope="store",
                target=label,
                kind="corrupt_metadata",
                detail=f"Corrupt metadata file {meta_path}: {exc}",
            )
        )
        return issues, 0
    for subdir_name, key in (
        ("files", "files"),
        ("scripts", "scripts"),
        ("prefix", "prefix_files"),
    ):
        base = entry_dir / subdir_name
        rel_map = meta.get(key, {})
        expected_set = set(rel_map.keys())
        for rel_posix, info in rel_map.items():
            fp = base / rel_posix
            if fp.is_symlink() or not fp.is_file():
                issues.append(
                    IntegrityIssue(
                        scope="store",
                        target=label,
                        kind="missing_file",
                        detail=f"Missing store file: {fp}",
                    )
                )
                continue

            actual_sha = compute_sha256(fp)
            if actual_sha != info["sha256"]:
                issues.append(
                    IntegrityIssue(
                        scope="store",
                        target=label,
                        kind="hash_mismatch",
                        detail=(
                            f"Modified file in store: {fp} "
                            f"(expected {info['sha256'][:12]}, got {actual_sha[:12]})"
                        ),
                    )
                )
                continue

            mode = stat.S_IMODE(fp.stat().st_mode)
            if mode & (stat.S_IWUSR | stat.S_IWGRP | stat.S_IWOTH):
                if repair:
                    expected_mode = int(info.get("mode", "0o444"), 8)
                    os.chmod(fp, expected_mode)
                    repaired += 1
                else:
                    issues.append(
                        IntegrityIssue(
                            scope="store",
                            target=label,
                            kind="writable",
                            detail=f"Store file is writable ({oct(mode)}): {fp}",
                            repairable=True,
                        )
                    )

        if base.exists() and not base.is_symlink():
            for root, dirs, files in os.walk(base, followlinks=False):
                root_p = Path(root)
                dmode = stat.S_IMODE(root_p.stat().st_mode)
                if dmode & (stat.S_IWUSR | stat.S_IWGRP | stat.S_IWOTH):
                    if repair:
                        os.chmod(root_p, 0o555)
                        repaired += 1
                    else:
                        issues.append(
                            IntegrityIssue(
                                scope="store",
                                target=label,
                                kind="writable",
                                detail=f"Store directory is writable ({oct(dmode)}): {root_p}",
                                repairable=True,
                            )
                        )
                for fname in files:
                    fp = root_p / fname
                    if fp.is_symlink():
                        issues.append(
                            IntegrityIssue(
                                scope="store",
                                target=label,
                                kind="unexpected_symlink",
                                detail=f"Unexpected symlink inside store: {fp}",
                            )
                        )
                    else:
                        rel = fp.relative_to(base).as_posix()
                        if rel not in expected_set:
                            issues.append(
                                IntegrityIssue(
                                    scope="store",
                                    target=label,
                                    kind="unexpected_file",
                                    detail=f"Unexpected untracked file in store: {fp}",
                                )
                            )

    root_mode = stat.S_IMODE(entry_dir.stat().st_mode)
    if root_mode & (stat.S_IWUSR | stat.S_IWGRP | stat.S_IWOTH):
        if repair:
            os.chmod(entry_dir, 0o555)
            repaired += 1
        else:
            issues.append(
                IntegrityIssue(
                    scope="store",
                    target=label,
                    kind="writable",
                    detail=f"Store root directory is writable ({oct(root_mode)}): {entry_dir}",
                    repairable=True,
                )
            )

    return issues, repaired


def _verify_project(
    db: RegistryDB, proj: ProjectRecord, *, repair: bool = False
) -> tuple[list[IntegrityIssue], int]:
    issues: list[IntegrityIssue] = []
    repaired = 0
    env_path = Path(proj.env_path)

    if not env_path.is_dir():
        issues.append(
            IntegrityIssue(
                scope="project",
                target=proj.name,
                kind="missing_dir",
                detail=f"Project environment missing: {env_path}",
            )
        )
        return issues, 0

    env_info = inspect_python_env(env_path)
    links = db.get_project_packages(proj.id)
    needs_repair_pkgs = []

    for pp in links:
        sp = pp.store_package
        store_files = Path(sp.store_path) / "files"
        store_prefix = Path(sp.store_path) / "prefix"
        pkg_broken = False
        is_local = pp.storage_mode == "local"

        for rel in pp.linked_paths:
            if rel.startswith("site-packages/") or rel.startswith("prefix/"):
                if rel.startswith("site-packages/"):
                    sub = rel[len("site-packages/") :]
                    dst = env_info.site_packages / sub
                    expected_src = store_files / sub
                else:
                    sub = rel[len("prefix/") :]
                    dst = env_info.env_path / sub
                    expected_src = store_prefix / sub

                if is_local:
                    if dst.is_symlink() or not dst.is_file():
                        pkg_broken = True
                        if not repair:
                            issues.append(
                                IntegrityIssue(
                                    scope="project",
                                    target=proj.name,
                                    kind="missing_file",
                                    detail=f"Missing local writable file for {sp.name}=={sp.version}: {dst}",
                                    repairable=True,
                                )
                            )
                    continue

                if not dst.exists() and not dst.is_symlink():
                    pkg_broken = True
                    if not repair:
                        issues.append(
                            IntegrityIssue(
                                scope="project",
                                target=proj.name,
                                kind="missing_file",
                                detail=f"Missing symlink for {sp.name}=={sp.version}: {dst}",
                                repairable=True,
                            )
                        )
                elif not dst.is_symlink():
                    pkg_broken = True
                    if not repair:
                        issues.append(
                            IntegrityIssue(
                                scope="project",
                                target=proj.name,
                                kind="replaced_file",
                                detail=f"Expected symlink but found regular file: {dst}",
                                repairable=True,
                            )
                        )
                else:
                    try:
                        resolved_target = dst.resolve(strict=True)
                    except OSError:
                        pkg_broken = True
                        if not repair:
                            issues.append(
                                IntegrityIssue(
                                    scope="project",
                                    target=proj.name,
                                    kind="broken_symlink",
                                    detail=f"Broken symlink: {dst} -> {os.readlink(dst)}",
                                    repairable=True,
                                )
                            )
                    else:
                        if expected_src.exists() and resolved_target != expected_src.resolve():
                            pkg_broken = True
                            if not repair:
                                issues.append(
                                    IntegrityIssue(
                                        scope="project",
                                        target=proj.name,
                                        kind="broken_symlink",
                                        detail=f"Symlink points to unexpected target: {dst} -> {resolved_target}",
                                        repairable=True,
                                    )
                                )
            elif rel.startswith("bin/"):
                sub = rel[len("bin/") :]
                dst = env_info.bin_dir / sub
                if not dst.is_file():
                    pkg_broken = True
                    if not repair:
                        issues.append(
                            IntegrityIssue(
                                scope="project",
                                target=proj.name,
                                kind="missing_file",
                                detail=f"Missing entry-point script: {dst}",
                                repairable=True,
                            )
                        )

        if pkg_broken and repair and Path(sp.store_path).is_dir():
            needs_repair_pkgs.append(pp)

    if repair and needs_repair_pkgs:
        updated_links = []
        for pp in links:
            if pp in needs_repair_pkgs:
                for rel in pp.linked_paths:
                    if rel.startswith("site-packages/"):
                        p = env_info.site_packages / rel[len("site-packages/") :]
                    elif rel.startswith("prefix/"):
                        p = env_info.env_path / rel[len("prefix/") :]
                    else:
                        p = env_info.bin_dir / rel[len("bin/") :]
                    if p.is_symlink() or p.is_file():
                        p.unlink()
                if pp.storage_mode == "local":
                    new_paths = copy_package_to_env_writable(pp.store_package, env_info)
                else:
                    new_paths = link_package_to_env(pp.store_package, env_info)
                updated_links.append(
                    (
                        pp.store_package_id,
                        pp.is_direct,
                        pp.requested_spec,
                        new_paths,
                        pp.storage_mode,
                    )
                )
                repaired += 1
            else:
                updated_links.append(
                    (
                        pp.store_package_id,
                        pp.is_direct,
                        pp.requested_spec,
                        pp.linked_paths,
                        pp.storage_mode,
                    )
                )
        db.replace_project_packages(proj.id, updated_links)

    # Verify project manifest exists and is valid JSON
    project_dir = Path(proj.project_dir)
    manifest_path = project_dir / MANIFEST_FILENAME
    if not manifest_path.is_file():
        detail = (
            f"Missing project directory & manifest (legacy/detached environment): {project_dir}"
            if not project_dir.is_dir()
            else f"Missing project manifest: {manifest_path}"
        )
        issues.append(
            IntegrityIssue(
                scope="project",
                target=proj.name,
                kind="manifest_mismatch",
                detail=detail,
                repairable=False,
            )
        )
    else:
        try:
            mdata = json.loads(manifest_path.read_text(encoding="utf-8"))
            if not isinstance(mdata, dict) or mdata.get("name") != proj.name:
                issues.append(
                    IntegrityIssue(
                        scope="project",
                        target=proj.name,
                        kind="manifest_mismatch",
                        detail=f"Manifest {manifest_path} name mismatch or malformed",
                        repairable=False,
                    )
                )
        except Exception as exc:
            issues.append(
                IntegrityIssue(
                    scope="project",
                    target=proj.name,
                    kind="manifest_mismatch",
                    detail=f"Corrupt manifest {manifest_path}: {exc}",
                    repairable=False,
                )
            )

    # Verify project lockfile matches DB package set and schema invariants
    lock_path = project_dir / LOCKFILE_FILENAME
    expected_pkg_keys = {(pp.store_package.name, pp.store_package.version, pp.store_package.tag_key) for pp in links}
    if lock_path.is_file():
        def _rebuild_lock() -> None:
            idx = MetadataIndex()
            target_env = TargetEnvironment.from_env_info(env_info)
            metas = [idx.get_store_metadata(pp.store_package) for pp in links]
            direct_specs = {
                pp.store_package.name: pp.requested_spec
                for pp in links
                if pp.is_direct
            }
            modes = {pp.store_package.name: pp.storage_mode for pp in links}
            mdata_manifest = (
                json.loads(manifest_path.read_text(encoding="utf-8"))
                if manifest_path.is_file()
                else None
            )
            repaired_payload = build_lockfile_v2(
                project_name=proj.name,
                target_env=target_env,
                packages=metas,
                manifest=mdata_manifest,
                storage_modes=modes,
                direct_specs=direct_specs,
            )
            atomic_write_json_durable(lock_path, repaired_payload, mode=0o644)

        try:
            lock_data = json.loads(lock_path.read_text(encoding="utf-8"))
            validated = validate_lockfile_payload(lock_data, expected_project=proj.name)
            lock_keys = {
                (e["name"], e["version"], e["tag_key"])
                for e in validated.payload.get("packages", [])
            }
            if lock_keys != expected_pkg_keys:
                if repair:
                    _rebuild_lock()
                    repaired += 1
                else:
                    issues.append(
                        IntegrityIssue(
                            scope="project",
                            target=proj.name,
                            kind="lockfile_mismatch",
                            detail=f"Lockfile {lock_path} does not match SQLite registry",
                            repairable=True,
                        )
                    )
        except Exception as exc:
            if repair:
                try:
                    _rebuild_lock()
                    repaired += 1
                except Exception:
                    issues.append(
                        IntegrityIssue(
                            scope="project",
                            target=proj.name,
                            kind="lockfile_mismatch",
                            detail=f"Corrupt lockfile {lock_path}: {exc}",
                            repairable=True,
                        )
                    )
            else:
                issues.append(
                    IntegrityIssue(
                        scope="project",
                        target=proj.name,
                        kind="lockfile_mismatch",
                        detail=f"Corrupt lockfile {lock_path}: {exc}",
                        repairable=True,
                    )
                )

    return issues, repaired
