"""Integrity verification and symlink repair for store entries and projects."""

from __future__ import annotations

import json
import os
import stat
from dataclasses import dataclass
from pathlib import Path

from pyshare.config import PyShareConfig, STORE_META_FILENAME
from pyshare.db import ProjectRecord, RegistryDB, StorePackageRecord
from pyshare.env import inspect_python_env
from pyshare.linker import link_package_to_env
from pyshare.wheel import compute_sha256


@dataclass(frozen=True)
class IntegrityIssue:
    """Single integrity violation found during verification."""

    scope: str  # "store" | "project"
    target: str
    kind: str  # "missing_dir" | "missing_file" | "hash_mismatch" | "writable" | "broken_symlink" | "replaced_file"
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
    """Verify SHA-256 digests, read-only permissions, and project symlinks."""
    issues: list[IntegrityIssue] = []
    repaired_count = 0

    store_pkgs = db.list_store_packages()
    for sp in store_pkgs:
        issues.extend(_verify_store_package(sp, repair=repair))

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


def _verify_store_package(
    sp: StorePackageRecord, *, repair: bool = False
) -> list[IntegrityIssue]:
    issues: list[IntegrityIssue] = []
    entry_dir = Path(sp.store_path)
    label = f"{sp.name}=={sp.version} ({sp.tag_key})"

    if not entry_dir.is_dir():
        issues.append(
            IntegrityIssue(
                scope="store",
                target=label,
                kind="missing_dir",
                detail=f"Store directory is missing: {entry_dir}",
            )
        )
        return issues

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
        return issues

    meta = json.loads(meta_path.read_text(encoding="utf-8"))
    for subdir_name, key in (("files", "files"), ("scripts", "scripts"), ("prefix", "prefix_files")):
        base = entry_dir / subdir_name
        for rel_posix, info in meta.get(key, {}).items():
            fp = base / rel_posix
            if not fp.is_file():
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

    return issues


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
        pkg_broken = False

        for rel in pp.linked_paths:
            if rel.startswith("site-packages/"):
                sub = rel[len("site-packages/") :]
                dst = env_info.site_packages / sub
                expected_src = store_files / sub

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
                    p = (
                        env_info.site_packages / rel[len("site-packages/") :]
                        if rel.startswith("site-packages/")
                        else env_info.bin_dir / rel[len("bin/") :]
                    )
                    if p.is_symlink() or p.is_file():
                        p.unlink()
                new_paths = link_package_to_env(pp.store_package, env_info)
                updated_links.append(
                    (pp.store_package_id, pp.is_direct, pp.requested_spec, new_paths)
                )
                repaired += 1
            else:
                updated_links.append(
                    (pp.store_package_id, pp.is_direct, pp.requested_spec, pp.linked_paths)
                )
        db.replace_project_packages(proj.id, updated_links)

    return issues, repaired
