"""Scan existing Python virtual environments and migrate them into PyShare."""

from __future__ import annotations

import csv
import hashlib
import json
import os
import re
import shutil
import sys
import uuid
from dataclasses import dataclass
from email.parser import Parser
from pathlib import Path

from packaging.utils import canonicalize_name
from packaging.version import Version

from pyshare.config import PyShareConfig, STORE_META_FILENAME
from pyshare.db import ProjectRecord, RegistryDB, StorePackageRecord
from pyshare.env import EnvInfo, create_venv, is_tag_set_compatible, remove_venv
from pyshare.exceptions import ConfigError, ProjectNotFoundError, StoreError
from pyshare.integrity import _verify_project
from pyshare.journal import fsync_dir, recover_pending_transactions
from pyshare.linker import link_package_to_env
from pyshare.locks import LockManager
from pyshare.project import write_lockfile, write_manifest
from pyshare.store import PackageStore
from pyshare.wheel import _parse_entry_points, compute_sha256, make_writable_recursive

_DEFAULT_SKIP_DIRS = frozenset(
    {
        ".git",
        ".hg",
        ".svn",
        "node_modules",
        "__pycache__",
        ".pytest_cache",
        ".mypy_cache",
        ".cache",
        ".pyshare",
        ".pyshare-app",
        ".local",
        ".hf-cli",
        ".cargo",
        ".rustup",
        ".npm",
        "proc",
        "sys",
        "dev",
    }
)


@dataclass(frozen=True)
class DiscoveredVenv:
    """Metadata about an existing virtual environment found on disk."""

    venv_path: Path
    project_dir: Path
    site_packages: Path
    python_minor: str
    dist_count: int
    total_bytes: int


@dataclass(frozen=True)
class MigrateResult:
    """Result of migrating one virtual environment into PyShare."""

    project: ProjectRecord
    source_venv: Path
    adopted_packages: int
    stored_count: int
    reused_count: int
    source_bytes: int
    deleted_old: bool
    warnings: list[str]


def _dir_size_bytes(path: Path) -> int:
    total = 0
    for root, _dirs, files in os.walk(path, followlinks=False):
        root_p = Path(root)
        for fname in files:
            fp = root_p / fname
            try:
                if not fp.is_symlink():
                    total += fp.stat().st_size
            except OSError:
                pass
    return total


def scan_venvs(
    root: Path,
    *,
    include_tools: bool = False,
    config: PyShareConfig | None = None,
) -> list[DiscoveredVenv]:
    """Scan root directory for existing Python virtual environments."""
    root = root.expanduser().resolve()
    if not root.is_dir():
        raise ConfigError(f"Scan root is not a directory: {root}")

    skip_dirs = set(_DEFAULT_SKIP_DIRS)
    if include_tools:
        skip_dirs.discard(".local")
        skip_dirs.discard(".hf-cli")

    pyshare_home = config.home.resolve() if config else None
    found: list[DiscoveredVenv] = []

    for cur_root, dirs, files in os.walk(root, topdown=True, followlinks=False):
        cur_path = Path(cur_root)
        if pyshare_home is not None and (
            cur_path == pyshare_home or pyshare_home in cur_path.parents
        ):
            dirs[:] = []
            continue

        # Prune skipped directories in-place
        dirs[:] = [
            d
            for d in dirs
            if d not in skip_dirs and not (cur_path / d).is_symlink()
        ]

        if "pyvenv.cfg" in files:
            site_candidates = sorted(cur_path.glob("lib/python*/site-packages"))
            if site_candidates:
                sp_dir = site_candidates[0]
                py_dir_name = sp_dir.parent.name  # e.g., python3.13
                py_minor = py_dir_name.replace("python", "", 1)
                dist_count = len(list(sp_dir.glob("*.dist-info")))
                found.append(
                    DiscoveredVenv(
                        venv_path=cur_path,
                        project_dir=cur_path.parent,
                        site_packages=sp_dir,
                        python_minor=py_minor,
                        dist_count=dist_count,
                        total_bytes=_dir_size_bytes(cur_path),
                    )
                )
            # Do not descend inside a venv directory
            dirs[:] = []

    return sorted(found, key=lambda v: str(v.venv_path))


def _resolve_matching_python(python_minor: str, override: str | None) -> str:
    if override:
        return override
    candidate = shutil.which(f"python{python_minor}")
    if candidate:
        return candidate
    if f"{sys.version_info.major}.{sys.version_info.minor}" == python_minor:
        return sys.executable
    return sys.executable


def _sanitize_project_name(raw: str) -> str:
    cleaned = re.sub(r"[^A-Za-z0-9._-]+", "-", raw).strip(".-_")
    return cleaned or "pyshare-project"


def _unique_project_name(
    db: RegistryDB, project_dir: Path, explicit_name: str | None = None
) -> str:
    if explicit_name:
        return _sanitize_project_name(explicit_name)

    home = Path.home().resolve()
    if project_dir.resolve() == home:
        base_parts = ["home-venv"]
    else:
        rel_parts = (
            list(project_dir.resolve().relative_to(home).parts)
            if home in project_dir.resolve().parents
            else list(project_dir.resolve().parts[-3:])
        )
        base_parts = rel_parts

    # Start from leaf directory name, then prepend parent segments on collision
    for depth in range(1, len(base_parts) + 1):
        cand = _sanitize_project_name("-".join(base_parts[-depth:]))
        try:
            db.get_project(cand)
        except ProjectNotFoundError:
            return cand

    base = _sanitize_project_name(base_parts[-1])
    idx = 2
    while True:
        cand = f"{base}-{idx}"
        try:
            db.get_project(cand)
        except ProjectNotFoundError:
            return cand
        idx += 1


def _make_adopted_tag_key(tags: list[str]) -> str:
    if not tags:
        return "py3-none-any"
    if "py3-none-any" in tags and len(tags) <= 2:
        return "py2.py3-none-any" if "py2-none-any" in tags else "py3-none-any"
    if len(tags) == 1 and len(tags[0]) <= 80:
        return tags[0]
    joined = ".".join(tags)
    if len(joined) <= 80 and all(c.isalnum() or c in "._-" for c in joined):
        return joined
    digest = hashlib.sha256(joined.encode("utf-8")).hexdigest()[:10]
    first = re.sub(r"[^A-Za-z0-9._-]+", "_", tags[0])[:48]
    return f"{first}-{digest}"


def _adopt_dist_info_into_store(
    *,
    dist_info_dir: Path,
    site_packages: Path,
    venv_path: Path,
    env_info: EnvInfo,
    config: PyShareConfig,
    db: RegistryDB,
    store: PackageStore,
) -> tuple[StorePackageRecord, str, list[str]]:
    """Ingest an already-installed distribution from a venv into ~/.pyshare/store/."""
    meta_file = dist_info_dir / "METADATA"
    if not meta_file.is_file():
        raise StoreError(f"Missing METADATA in {dist_info_dir}")

    meta_msg = Parser().parsestr(meta_file.read_text(encoding="utf-8", errors="replace"))
    raw_name = (meta_msg.get("Name") or dist_info_dir.name.rsplit("-", 1)[0]).strip()
    canon_name = canonicalize_name(raw_name)
    version = (meta_msg.get("Version") or "0.0.0").strip()
    requires_dist = [r.strip() for r in meta_msg.get_all("Requires-Dist", []) if r.strip()]

    wheel_file = dist_info_dir / "WHEEL"
    if wheel_file.is_file():
        wmsg = Parser().parsestr(wheel_file.read_text(encoding="utf-8", errors="replace"))
        is_purelib = (wmsg.get("Root-Is-Purelib") or "true").strip().lower() == "true"
        wheel_tags = [t.strip() for t in wmsg.get_all("Tag", []) if t.strip()]
    else:
        is_purelib = True
        wheel_tags = []

    entry_points = {"console_scripts": {}, "gui_scripts": {}}
    ep_file = dist_info_dir / "entry_points.txt"
    if ep_file.is_file():
        entry_points = _parse_entry_points(
            ep_file.read_text(encoding="utf-8", errors="replace")
        )
    ep_script_names = set(entry_points["console_scripts"].keys()) | set(
        entry_points["gui_scripts"].keys()
    )

    # Read RECORD to know exact files belonging to this distribution
    record_file = dist_info_dir / "RECORD"
    record_entries: list[str] = []
    if record_file.is_file():
        with record_file.open("r", encoding="utf-8", errors="replace", newline="") as fh:
            reader = csv.reader(fh)
            for row in reader:
                if row and row[0].strip():
                    record_entries.append(row[0].strip())
    else:
        for f in dist_info_dir.rglob("*"):
            if f.is_file():
                record_entries.append(f.relative_to(site_packages).as_posix())

    # If WHEEL metadata lacked tags, infer native ABI vs pure Python from RECORD
    if not wheel_tags:
        has_so = any(p.endswith(".so") or ".so." in p for p in record_entries)
        if has_so:
            wheel_tags = [env_info.supported_tags[0]]
            is_purelib = False
        else:
            wheel_tags = ["py3-none-any"]

    # Check if an ABI-compatible copy of this exact version is ALREADY in the store!
    existing = store.find_compatible(canon_name, version, env_info.supported_tags, verify=True)
    if existing is not None:
        return existing, "reused", requires_dist

    tag_key = _make_adopted_tag_key(wheel_tags)
    locks = LockManager(config)
    with locks.store_entry_lock(canon_name, version, tag_key, operation="adopt"):
        existing_after_lock = store.find_compatible(
            canon_name, version, env_info.supported_tags, verify=True
        )
        if existing_after_lock is not None:
            return existing_after_lock, "reused", requires_dist

        existing_exact = db.get_store_package(canon_name, version, tag_key)
        if existing_exact is not None and Path(existing_exact.store_path).is_dir():
            store.verify_entry(existing_exact, verify_hashes=True, verify_permissions=True)
            return existing_exact, "reused", requires_dist

    target_dir = store.entry_path(canon_name, version, tag_key)
    if target_dir.exists() and (target_dir / STORE_META_FILENAME).is_file():
        meta_json = json.loads((target_dir / STORE_META_FILENAME).read_text(encoding="utf-8"))
        rec = db.upsert_store_package(
            name=canon_name,
            version=version,
            tag_key=tag_key,
            wheel_tags=meta_json.get("tags", wheel_tags),
            wheel_filename=meta_json.get("wheel_filename", f"{canon_name}-{version}-{tag_key}.whl"),
            wheel_sha256=meta_json.get("wheel_sha256", ""),
            store_path=target_dir,
            is_purelib=bool(meta_json.get("is_purelib", is_purelib)),
            total_bytes=int(meta_json["total_bytes"]),
            disk_bytes=int(meta_json["disk_bytes"]),
            file_count=int(meta_json["file_count"]),
        )
        return rec, "reused", requires_dist

    return _stage_and_commit_adopted(
        canon_name=canon_name,
        raw_name=raw_name,
        version=version,
        tag_key=tag_key,
        wheel_tags=wheel_tags,
        is_purelib=is_purelib,
        requires_dist=requires_dist,
        entry_points=entry_points,
        ep_script_names=ep_script_names,
        record_entries=record_entries,
        dist_info_dir=dist_info_dir,
        site_packages=site_packages,
        venv_path=venv_path,
        target_dir=target_dir,
        config=config,
        db=db,
    )


def _stage_and_commit_adopted(
    *,
    canon_name: str,
    raw_name: str,
    version: str,
    tag_key: str,
    wheel_tags: list[str],
    is_purelib: bool,
    requires_dist: list[str],
    entry_points: dict,
    ep_script_names: set[str],
    record_entries: list[str],
    dist_info_dir: Path,
    site_packages: Path,
    venv_path: Path,
    target_dir: Path,
    config: PyShareConfig,
    db: RegistryDB,
) -> tuple[StorePackageRecord, str, list[str]]:

    # Stage files from existing site-packages into central store
    config.tmp_dir.mkdir(parents=True, exist_ok=True)
    stage_dir = config.tmp_dir / f"adopt-{canon_name}-{version}-{uuid.uuid4().hex[:8]}"
    files_root = stage_dir / "files"
    scripts_root = stage_dir / "scripts"
    prefix_root = stage_dir / "prefix"
    files_root.mkdir(parents=True, exist_ok=True)

    file_records: dict[str, dict[str, object]] = {}
    script_records: dict[str, dict[str, object]] = {}
    prefix_records: dict[str, dict[str, object]] = {}
    file_modes: dict[Path, int] = {}
    total_bytes = 0
    disk_bytes = 0
    file_count = 0
    sp_resolved = site_packages.resolve()
    venv_resolved = venv_path.resolve()

    try:
        seen_rel: set[str] = set()
        for rec_rel in record_entries:
            # Skip bytecode caches
            parts = rec_rel.split("/")
            if "__pycache__" in parts or rec_rel.endswith((".pyc", ".pyo")):
                continue

            src_path = (site_packages / rec_rel).resolve()
            if not src_path.is_file():
                continue

            if sp_resolved in src_path.parents:
                rel_path = src_path.relative_to(sp_resolved)
                rel_posix = rel_path.as_posix()
                if rel_posix in seen_rel:
                    continue
                seen_rel.add(rel_posix)
                dest_path = files_root / rel_path
                rec_map = file_records
                is_script = False
            elif venv_resolved in src_path.parents:
                venv_rel = src_path.relative_to(venv_resolved)
                if venv_rel.parts[0] == "bin":
                    script_name = venv_rel.name
                    if script_name in ep_script_names or script_name in seen_rel:
                        continue
                    seen_rel.add(f"bin/{script_name}")
                    scripts_root.mkdir(parents=True, exist_ok=True)
                    dest_path = scripts_root / script_name
                    rel_posix = script_name
                    rec_map = script_records
                    is_script = True
                else:
                    rel_posix = venv_rel.as_posix()
                    if f"prefix/{rel_posix}" in seen_rel:
                        continue
                    seen_rel.add(f"prefix/{rel_posix}")
                    prefix_root.mkdir(parents=True, exist_ok=True)
                    dest_path = prefix_root / venv_rel
                    rec_map = prefix_records
                    is_script = False
            else:
                continue

            dest_path.parent.mkdir(parents=True, exist_ok=True)
            shutil.copy2(src_path, dest_path)

            src_mode = src_path.stat().st_mode
            is_exec = bool(src_mode & 0o111) or is_script
            target_mode = 0o555 if is_exec else 0o444
            file_modes[dest_path] = target_mode

            st = dest_path.stat()
            sha = compute_sha256(dest_path)
            rec_map[rel_posix] = {
                "sha256": sha,
                "size": st.st_size,
                "mode": oct(target_mode),
            }
            total_bytes += st.st_size
            disk_bytes += getattr(st, "st_blocks", 0) * 512
            file_count += 1

        # Deterministic digest representing adopted package contents
        manifest_digest = hashlib.sha256(
            json.dumps(
                {"files": file_records, "scripts": script_records, "prefix": prefix_records},
                sort_keys=True,
            ).encode("utf-8")
        ).hexdigest()

        meta_payload = {
            "schema_version": 1,
            "name": canon_name,
            "raw_name": raw_name,
            "version": version,
            "tag_key": tag_key,
            "tags": wheel_tags,
            "wheel_filename": f"{raw_name.replace('-', '_')}-{version}-{tag_key}.whl",
            "wheel_sha256": manifest_digest,
            "is_purelib": is_purelib,
            "dist_info_dir": dist_info_dir.name,
            "adopted_from": str(venv_path),
            "total_bytes": total_bytes,
            "disk_bytes": disk_bytes,
            "file_count": file_count,
            "files": file_records,
            "scripts": script_records,
            "prefix_files": prefix_records,
            "entry_points": entry_points,
        }
        meta_out = stage_dir / STORE_META_FILENAME
        meta_out.write_text(json.dumps(meta_payload, indent=2) + "\n", encoding="utf-8")

        for fp, mode in file_modes.items():
            os.chmod(fp, mode)
        os.chmod(meta_out, 0o444)

        dir_paths: list[Path] = []
        for root, dirs, _files in os.walk(stage_dir, topdown=False):
            for d in dirs:
                dir_paths.append(Path(root) / d)
        for dpath in dir_paths:
            os.chmod(dpath, 0o555)

        target_dir.parent.mkdir(parents=True, exist_ok=True)
        os.replace(stage_dir, target_dir)
        os.chmod(target_dir, 0o555)
        fsync_dir(target_dir.parent)

        store_rec = db.upsert_store_package(
            name=canon_name,
            version=version,
            tag_key=tag_key,
            wheel_tags=wheel_tags,
            wheel_filename=meta_payload["wheel_filename"],
            wheel_sha256=manifest_digest,
            store_path=target_dir,
            is_purelib=is_purelib,
            total_bytes=total_bytes,
            disk_bytes=disk_bytes,
            file_count=file_count,
        )
        return store_rec, "stored", requires_dist
    except Exception:
        if stage_dir.exists():
            make_writable_recursive(stage_dir)
            shutil.rmtree(stage_dir, ignore_errors=True)
        raise


def migrate_venv(
    config: PyShareConfig,
    venv_path: Path,
    *,
    project_name: str | None = None,
    python: str | None = None,
    delete_old: bool = False,
) -> MigrateResult:
    """Migrate an existing venv into ~/.pyshare/store/ and ~/.pyshare/environments/."""
    venv_path = venv_path.expanduser().resolve()
    if not (venv_path / "pyvenv.cfg").is_file():
        raise ConfigError(f"Not a valid virtual environment (missing pyvenv.cfg): {venv_path}")

    site_candidates = sorted(venv_path.glob("lib/python*/site-packages"))
    if not site_candidates:
        raise ConfigError(f"No site-packages directory found in {venv_path}")
    site_packages = site_candidates[0]
    python_minor = site_packages.parent.name.replace("python", "", 1)

    db = RegistryDB(config)
    recover_pending_transactions(config, db)
    store = PackageStore(config, db)
    locks = LockManager(config)
    source_bytes = _dir_size_bytes(venv_path)

    project_dir = venv_path.parent
    resolved_name = _unique_project_name(db, project_dir, explicit_name=project_name)
    target_python = _resolve_matching_python(python_minor, python)

    with locks.gc_shared(operation="migrate"):
        with locks.project_lock(resolved_name, exclusive=True, operation="migrate"):
            return _migrate_venv_locked(
                config=config,
                db=db,
                store=store,
                venv_path=venv_path,
                site_packages=site_packages,
                python_minor=python_minor,
                project_dir=project_dir,
                resolved_name=resolved_name,
                target_python=target_python,
                source_bytes=source_bytes,
                delete_old=delete_old,
            )


def _migrate_venv_locked(
    *,
    config: PyShareConfig,
    db: RegistryDB,
    store: PackageStore,
    venv_path: Path,
    site_packages: Path,
    python_minor: str,
    project_dir: Path,
    resolved_name: str,
    target_python: str,
    source_bytes: int,
    delete_old: bool,
) -> MigrateResult:

    env_path = config.environments_dir / resolved_name
    env_created = False
    registered = False
    warnings: list[str] = []

    try:
        env_info = create_venv(env_path, base_python=target_python)
        env_created = True

        target_mm = ".".join(env_info.python_version.split(".")[:2])
        if target_mm != python_minor:
            warnings.append(
                f"Source venv was Python {python_minor}, migrated env uses Python {env_info.python_version}"
            )

        proj_rec = db.create_project(
            name=resolved_name,
            project_dir=project_dir,
            env_path=env_path,
            python_version=env_info.python_version,
            python_executable=str(env_info.python_executable),
            abi_tags=env_info.supported_tags[:25],
        )
        registered = True

        # Deduplicate stale multiple .dist-info directories for the same package, keeping highest version
        raw_dist_dirs = sorted(site_packages.glob("*.dist-info"))
        by_canon_dist: dict[str, tuple[Version, Path]] = {}
        for d in raw_dist_dirs:
            meta_f = d / "METADATA"
            if meta_f.is_file():
                msg = Parser().parsestr(meta_f.read_text(encoding="utf-8", errors="replace"))
                cname = canonicalize_name((msg.get("Name") or d.name.rsplit("-", 1)[0]).strip())
                ver_str = (msg.get("Version") or "0").strip()
            else:
                parts = d.name[: -len(".dist-info")].rsplit("-", 1)
                cname = canonicalize_name(parts[0])
                ver_str = parts[1] if len(parts) > 1 else "0"
            try:
                parsed_v = Version(ver_str)
            except Exception:
                parsed_v = Version("0")
            prev = by_canon_dist.get(cname)
            if prev is None or parsed_v >= prev[0]:
                by_canon_dist[cname] = (parsed_v, d)
        dist_dirs = [pair[1] for _k, pair in sorted(by_canon_dist.items())]
        adopted_items: list[tuple[StorePackageRecord, str, list[str]]] = []
        seen_pkg_ids: set[int] = set()
        stored_count = 0
        reused_count = 0

        for d in dist_dirs:
            sp_rec, action, reqs = _adopt_dist_info_into_store(
                dist_info_dir=d,
                site_packages=site_packages,
                venv_path=venv_path,
                env_info=env_info,
                config=config,
                db=db,
                store=store,
            )
            if sp_rec.id in seen_pkg_ids:
                continue
            seen_pkg_ids.add(sp_rec.id)
            if is_tag_set_compatible(sp_rec.wheel_tags, env_info.supported_tags) is None:
                warnings.append(
                    f"Skipped linking {sp_rec.name}=={sp_rec.version} ({sp_rec.tag_key}): incompatible with Python {env_info.python_version}"
                )
                continue
            if action == "stored":
                stored_count += 1
            else:
                reused_count += 1
            adopted_items.append((sp_rec, action, reqs))

        final_links: list[tuple[int, bool, str | None, list[str]]] = []
        lock_entries: list[dict] = []
        direct_specs: list[str] = []

        for sp_rec, _action, reqs in adopted_items:
            linked_paths = link_package_to_env(sp_rec, env_info)
            spec = f"{sp_rec.name}=={sp_rec.version}"
            direct_specs.append(spec)
            final_links.append((sp_rec.id, True, spec, linked_paths))
            lock_entries.append(
                {
                    "name": sp_rec.name,
                    "version": sp_rec.version,
                    "tag_key": sp_rec.tag_key,
                    "wheel_filename": sp_rec.wheel_filename,
                    "wheel_sha256": sp_rec.wheel_sha256,
                    "direct": True,
                    "requested_spec": spec,
                    "requires_dist": reqs,
                }
            )

        db.replace_project_packages(proj_rec.id, final_links)
        write_manifest(project_dir, resolved_name, env_info.python_version, direct_specs)
        write_lockfile(project_dir, resolved_name, env_info.python_version, lock_entries)

        issues, _fixed = _verify_project(db, proj_rec, repair=False)
        if issues:
            raise StoreError(
                f"Migration verification failed for '{resolved_name}': "
                + "; ".join(i.detail for i in issues[:3])
            )

        deleted_old = False
        if delete_old:
            shutil.rmtree(venv_path)
            deleted_old = True

        return MigrateResult(
            project=db.get_project(resolved_name),
            source_venv=venv_path,
            adopted_packages=len(adopted_items),
            stored_count=stored_count,
            reused_count=reused_count,
            source_bytes=source_bytes,
            deleted_old=deleted_old,
            warnings=warnings,
        )
    except Exception:
        if registered:
            try:
                db.delete_project(resolved_name)
            except Exception:
                pass
        if env_created:
            remove_venv(env_path)
        raise
