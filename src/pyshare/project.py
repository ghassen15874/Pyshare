"""Project lifecycle, manifest/lockfile management, and install orchestration."""

from __future__ import annotations

import json
import os
import re
import shutil
import tempfile
import uuid
from dataclasses import dataclass
from pathlib import Path

from packaging.utils import canonicalize_name

from pyshare.config import (
    LOCKFILE_FILENAME,
    MANIFEST_FILENAME,
    PYTHON_VERSION_FILENAME,
    PyShareConfig,
)
from pyshare.db import ProjectPackageRecord, ProjectRecord, RegistryDB, StorePackageRecord, utc_now_iso
from pyshare.env import EnvInfo, create_venv, inspect_python_env, is_tag_set_compatible, remove_venv
from pyshare.exceptions import (
    CompatibilityError,
    ConfigError,
    DependencyResolutionError,
    ProjectExistsError,
    ProjectNotFoundError,
    StoreError,
)
from pyshare.graph import DependencyGraph
from pyshare.journal import (
    TransactionJournal,
    atomic_write_json_durable,
    fsync_dir,
    recover_pending_transactions,
)
from pyshare.linker import (
    convert_linked_package_to_local,
    copy_package_to_env_writable,
    link_package_to_env,
    unlink_paths_from_env,
)
from pyshare.lockfile import (
    build_lockfile_v2,
    check_lockfile_sync,
    load_and_validate_lockfile,
    migrate_lockfile_v1_to_v2,
    validate_lockfile_payload,
    verify_lockfile_artifacts,
    write_lockfile_durable,
)
from pyshare.locks import LockManager
from pyshare.metadata import (
    MetadataIndex,
    PackageMetadata,
    TargetEnvironment,
    is_python_compatible,
    is_wheel_compatible_with_env,
)
from pyshare.python_manager import (
    PythonInterpreter,
    PythonManager,
    find_python_version_file,
    read_python_version_file,
    write_python_version_file,
)
from pyshare.resolver import (
    ResolvedPackage,
    acquire_temporary_wheel,
    merge_requirements,
    parse_requirement_str,
    parse_requirements_file,
    resolve_dependencies,
    resolve_plan,
)
from pyshare.solver import ConflictDetail, ResolutionConflictError, ResolutionPlan
from pyshare.store import PackageStore

_PROJECT_NAME_RE = re.compile(r"^[A-Za-z0-9][A-Za-z0-9._-]{0,127}$")


@dataclass(frozen=True)
class InstallAction:
    """Summary of one package installed or reused during `pyshare install`."""

    name: str
    version: str
    tag_key: str
    store_action: str  # "reused" | "stored"
    is_direct: bool
    store_path: str


@dataclass(frozen=True)
class InstallResult:
    """Complete result of a project install/sync operation."""

    project: ProjectRecord
    actions: list[InstallAction]
    removed: list[tuple[str, str]]
    total_packages: int
    reused_count: int
    stored_count: int


@dataclass(frozen=True)
class LockCheckStatus:
    """Detailed read-only validation and sync result for an existing pyshare.lock."""

    ok: bool
    schema_version: int | None
    package_count: int
    diffs: list[str]
    warnings: tuple[str, ...]
    expected_v2_payload: dict


@dataclass(frozen=True)
class PythonSwitchResult:
    """Result of an ABI-safe transactional interpreter switch."""

    project: ProjectRecord
    previous_version: str
    previous_executable: str
    new_interpreter: PythonInterpreter
    relinked_packages: int
    retargeted_store_entries: int
    switched: bool = True


def _atomic_write_json(path: Path, payload: dict) -> None:
    atomic_write_json_durable(path, payload, mode=0o644)


def validate_project_name(name: str) -> str:
    if not _PROJECT_NAME_RE.match(name):
        raise ConfigError(
            f"Invalid project name '{name}'. Use letters, digits, '.', '_', or '-'."
        )
    return name


def read_manifest(project_dir: Path) -> dict:
    manifest_path = project_dir / MANIFEST_FILENAME
    if not manifest_path.is_file():
        raise ProjectNotFoundError(
            f"No {MANIFEST_FILENAME} found in {project_dir}"
        )
    return json.loads(manifest_path.read_text(encoding="utf-8"))


def write_manifest(
    project_dir: Path,
    name: str,
    python_version: str,
    dependencies: list[str],
    local_packages: list[str] | None = None,
) -> None:
    payload: dict[str, object] = {
        "schema_version": 1,
        "name": name,
        "python_version": python_version,
        "dependencies": dependencies,
    }
    if local_packages:
        payload["local_packages"] = sorted(set(local_packages))
    _atomic_write_json(project_dir / MANIFEST_FILENAME, payload)


def write_lockfile(
    project_dir: Path,
    project_name: str,
    python_version: str,
    entries: list[dict],
    *,
    target_env: TargetEnvironment | None = None,
    manifest: dict | None = None,
) -> None:
    """Write a deterministic v2 lockfile cleanly from package entries."""
    env_target = target_env or TargetEnvironment.for_python(python_version)
    metas: list[PackageMetadata] = []
    modes: dict[str, str] = {}
    specs: dict[str, str | None] = {}
    for entry in entries:
        cname = canonicalize_name(entry["name"])
        metas.append(
            PackageMetadata(
                name=cname,
                raw_name=cname,
                version=str(entry["version"]),
                tag_key=str(entry["tag_key"]),
                wheel_tags=tuple(entry.get("wheel_tags") or (str(entry["tag_key"]),)),
                wheel_filename=str(entry.get("wheel_filename") or ""),
                wheel_sha256=str(entry.get("wheel_sha256") or ""),
                requires_python=entry.get("requires_python"),
                requires_dist=tuple(entry.get("requires_dist", [])),
                source="store",
            )
        )
        modes[cname] = str(entry.get("storage_mode", "shared"))
        if entry.get("direct"):
            specs[cname] = entry.get("requested_spec")

    root_reqs = [(specs.get(p.name) or p.name) for p in metas if p.name in specs]
    graph = DependencyGraph.from_resolved(
        project_name=project_name,
        root_requirements=root_reqs,
        packages=metas,
        target_env=env_target,
        storage_modes=modes,
    )
    payload = build_lockfile_v2(
        project_name=project_name,
        target_env=env_target,
        packages=metas,
        graph=graph,
        manifest=manifest,
        storage_modes=modes,
        direct_specs=specs,
    )
    write_lockfile_durable(project_dir, payload)


def read_lockfile(project_dir: Path, *, expected_project: str | None = None) -> dict:
    """Read and validate pyshare.lock (supports legacy v1 and deterministic v2)."""
    return load_and_validate_lockfile(
        project_dir, expected_project=expected_project
    ).payload


def find_project_root(start_dir: Path | None = None) -> Path | None:
    """Walk upward from start_dir looking for pyshare.json."""
    cur = (start_dir or Path.cwd()).resolve()
    while True:
        if (cur / MANIFEST_FILENAME).is_file():
            return cur
        if cur.parent == cur:
            return None
        cur = cur.parent


class ProjectManager:
    """High-level coordinator for PyShare projects."""

    def __init__(self, config: PyShareConfig) -> None:
        self.config = config
        self.db = RegistryDB(config)
        self.store = PackageStore(config, self.db)
        self.locks = LockManager(config)
        self.journal = TransactionJournal(config)
        self.python_mgr = PythonManager(config, self.db)

    def resolve_project(
        self, project_name: str | None = None, cwd: Path | None = None
    ) -> ProjectRecord:
        """Resolve target project by explicit name or nearest pyshare.json."""
        if project_name:
            return self.db.get_project(project_name)

        root = find_project_root(cwd)
        if root is not None:
            manifest = read_manifest(root)
            name = manifest.get("name")
            if name:
                return self.db.get_project(name)
            by_dir = self.db.get_project_by_dir(root)
            if by_dir is not None:
                return by_dir

        raise ProjectNotFoundError(
            "No PyShare project found in current directory (or parent directories). "
            "Run `pyshare create <name>` or pass `--project <name>`."
        )

    def create_project(
        self,
        name: str,
        *,
        project_dir: Path | None = None,
        python: str | Path | None = None,
        init_existing: bool = False,
    ) -> ProjectRecord:
        """Create a new isolated project, venv, manifest, lockfile, and registry entry."""
        validate_project_name(name)
        self.config.ensure_dirs()
        recover_pending_transactions(self.config, self.db)

        with self.locks.project_lock(name, exclusive=True, operation="create_project"):
            # Check registry before touching filesystem
            try:
                self.db.get_project(name)
            except ProjectNotFoundError:
                pass
            else:
                raise ProjectExistsError(f"Project '{name}' already exists.")

            target_dir = (
                project_dir.resolve()
                if project_dir is not None
                else (Path.cwd() / name).resolve()
            )
            created_dir = False
            if target_dir.exists():
                if not init_existing and (target_dir / MANIFEST_FILENAME).exists():
                    raise ProjectExistsError(
                        f"Directory already contains {MANIFEST_FILENAME}: {target_dir}"
                    )
                if not init_existing and any(target_dir.iterdir()):
                    raise ProjectExistsError(
                        f"Directory '{target_dir}' already exists and is not empty. "
                        "Use `pyshare init` inside the directory or choose a different name."
                    )
            else:
                target_dir.mkdir(parents=True, exist_ok=True)
                created_dir = True

            env_path = self.config.environments_dir / name
            env_created = False
            registered = False
            try:
                selected_interp, _source = self.python_mgr.select_for_project(
                    explicit_python=python,
                    project_dir=target_dir,
                    register=True,
                )
                env_info = create_venv(
                    env_path, base_python=selected_interp.canonical_path
                )
                env_created = True
                record = self.db.create_project(
                    name=name,
                    project_dir=target_dir,
                    env_path=env_path,
                    python_version=env_info.python_version,
                    python_executable=str(env_info.python_executable),
                    abi_tags=env_info.supported_tags[:25],
                )
                registered = True
                write_manifest(target_dir, name, env_info.python_version, [])
                write_lockfile(target_dir, name, env_info.python_version, [])
                return record
            except Exception:
                if registered:
                    try:
                        self.db.delete_project(name)
                    except Exception:
                        pass
                if env_created:
                    remove_venv(env_path)
                if created_dir and target_dir.exists():
                    shutil.rmtree(target_dir, ignore_errors=True)
                raise

    def _ensure_store_items(
        self,
        *,
        project_name: str,
        resolved_pkgs: list[ResolvedPackage],
        env_info: EnvInfo,
        find_links: list[str] | None = None,
        no_index: bool = False,
        index_url: str | None = None,
        extra_index_urls: list[str] | None = None,
        allow_sdist: bool = False,
    ) -> list[tuple[ResolvedPackage, StorePackageRecord, str]]:
        """Resolve every package cleanly into verified Central Store entries before mutating env."""
        store_items: list[tuple[ResolvedPackage, StorePackageRecord, str]] = []
        for rpkg in resolved_pkgs:
            expected_whl_sha = rpkg.expected_wheel_sha256
            expected_sd_sha = rpkg.expected_sdist_sha256
            existing_store: StorePackageRecord | None = None
            # When an sdist digest is explicitly pinned, Store entries lack source tarball
            # provenance and cannot be assumed built from that exact sdist; acquire/verify sdist instead.
            if rpkg.is_wheel or expected_sd_sha is None:
                existing_store = self.store.find_compatible(
                    rpkg.name,
                    rpkg.version,
                    env_info.supported_tags,
                    verify=True,
                    expected_sha256=expected_whl_sha,
                    expected_tag_key=rpkg.tag_key if rpkg.is_wheel else None,
                )
            if existing_store is not None:
                store_items.append((rpkg, existing_store, "reused"))
                continue

            with acquire_temporary_wheel(
                rpkg,
                env_info=env_info,
                config=self.config,
                find_links=find_links or [],
                no_index=no_index,
                index_url=index_url,
                extra_index_urls=extra_index_urls or [],
                allow_sdist=allow_sdist,
            ) as wheel_path:
                stored_rec = self.store.ingest_wheel(wheel_path)
            if is_tag_set_compatible(stored_rec.wheel_tags, env_info.supported_tags) is None:
                raise CompatibilityError(
                    f"Wheel {stored_rec.wheel_filename} is not compatible with "
                    f"project '{project_name}' Python {env_info.python_version}"
                )
            store_items.append((rpkg, stored_rec, "stored"))
        return store_items

    def install(
        self,
        project: ProjectRecord,
        specs: list[str] | None = None,
        *,
        requirements_files: list[Path] | None = None,
        locked: bool = False,
        find_links: list[str] | None = None,
        no_index: bool = False,
        index_url: str | None = None,
        extra_index_urls: list[str] | None = None,
        allow_sdist: bool = False,
        resolver: str = "pip",
        local_packages: list[str] | None = None,
    ) -> InstallResult:
        """Resolve, store centrally, and symlink dependencies into a project."""
        recover_pending_transactions(self.config, self.db)

        with self.locks.gc_shared(operation="install"):
            with self.locks.project_lock(
                project.name, exclusive=True, operation="install"
            ):
                project = self.db.get_project(project.name)
                project_dir = Path(project.project_dir)
                env_info = inspect_python_env(Path(project.env_path))
                manifest = (
                    read_manifest(project_dir)
                    if (project_dir / MANIFEST_FILENAME).is_file()
                    else {
                        "name": project.name,
                        "python_version": project.python_version,
                        "dependencies": [],
                    }
                )

                effective_local = {
                    canonicalize_name(p)
                    for p in list(manifest.get("local_packages", [])) + list(local_packages or [])
                }

                if locked:
                    return self._install_from_lockfile(
                        project, project_dir, env_info, manifest, effective_local
                    )

                incoming_specs = list(specs or [])
                all_find_links = list(find_links or [])
                all_extra_indexes = list(extra_index_urls or [])
                effective_no_index = no_index
                effective_index_url = index_url

                for req_file in requirements_files or []:
                    parsed_rf = parse_requirements_file(req_file)
                    incoming_specs.extend(parsed_rf.requirements)
                    all_find_links.extend(parsed_rf.find_links)
                    effective_no_index = effective_no_index or parsed_rf.no_index
                    if parsed_rf.index_url and not effective_index_url:
                        effective_index_url = parsed_rf.index_url
                    all_extra_indexes.extend(parsed_rf.extra_index_urls)

                existing_deps: list[str] = list(manifest.get("dependencies", []))
                if incoming_specs:
                    target_deps, _ = merge_requirements(existing_deps, incoming_specs)
                else:
                    target_deps = existing_deps

                if not target_deps:
                    raise DependencyResolutionError(
                        "No packages specified and manifest has no dependencies to install."
                    )

                resolved_pkgs = resolve_dependencies(
                    requirements=target_deps,
                    env_info=env_info,
                    config=self.config,
                    find_links=all_find_links,
                    no_index=effective_no_index,
                    index_url=effective_index_url,
                    extra_index_urls=all_extra_indexes,
                    allow_sdist=allow_sdist,
                    resolver=resolver,
                    store=self.store,
                )

                # Phase 1: Ensure every resolved package is verified in the central store BEFORE mutating the env
                store_items = self._ensure_store_items(
                    project_name=project.name,
                    resolved_pkgs=resolved_pkgs,
                    env_info=env_info,
                    find_links=all_find_links,
                    no_index=effective_no_index,
                    index_url=effective_index_url,
                    extra_index_urls=all_extra_indexes,
                    allow_sdist=allow_sdist,
                )

                # Phase 2: Apply links atomically with journal + rollback on error
                return self._apply_project_packages(
                    project=project,
                    project_dir=project_dir,
                    env_info=env_info,
                    new_dependencies=target_deps,
                    store_items=store_items,
                    local_packages=effective_local,
                )

    def _install_from_lockfile(
        self,
        project: ProjectRecord,
        project_dir: Path,
        env_info: EnvInfo,
        manifest: dict,
        local_packages: set[str] | None = None,
    ) -> InstallResult:
        validation = load_and_validate_lockfile(project_dir)
        verified_items = verify_lockfile_artifacts(validation, self.store, env_info)
        store_items: list[tuple[ResolvedPackage, StorePackageRecord, str]] = []
        effective_local = set(local_packages or set())

        for entry, store_rec in verified_items:
            name = canonicalize_name(entry["name"])
            if entry.get("storage_mode") == "local":
                effective_local.add(name)
            rpkg = ResolvedPackage(
                name=name,
                version=str(entry["version"]),
                tag_key=str(entry["tag_key"]),
                wheel_filename=entry.get("wheel_filename"),
                download_url="",
                sha256=entry.get("wheel_sha256"),
                requires_dist=entry.get("requires_dist", []),
                is_wheel=True,
                is_direct=bool(entry.get("direct", False)),
                requested_spec=entry.get("requested_spec"),
                requires_python=entry.get("requires_python"),
                extras=tuple(entry.get("extras", [])),
            )
            store_items.append((rpkg, store_rec, "reused"))

        return self._apply_project_packages(
            project=project,
            project_dir=project_dir,
            env_info=env_info,
            new_dependencies=list(manifest.get("dependencies", [])),
            store_items=store_items,
            local_packages=effective_local,
        )

    def _apply_project_packages(
        self,
        *,
        project: ProjectRecord,
        project_dir: Path,
        env_info: EnvInfo,
        new_dependencies: list[str],
        store_items: list[tuple[ResolvedPackage, StorePackageRecord, str]],
        local_packages: set[str] | None = None,
    ) -> InstallResult:
        old_records = self.db.get_project_packages(project.id)
        old_by_store_id = {rec.store_package_id: rec for rec in old_records}
        desired_store_ids = {sp.id for _rp, sp, _act in store_items}
        local_set = {canonicalize_name(p) for p in (local_packages or set())}

        previous_manifest = (
            read_manifest(project_dir)
            if (project_dir / MANIFEST_FILENAME).is_file()
            else None
        )
        previous_lockfile = (
            json.loads((project_dir / LOCKFILE_FILENAME).read_text(encoding="utf-8"))
            if (project_dir / LOCKFILE_FILENAME).is_file()
            else None
        )
        desired_manifest: dict[str, object] = {
            "schema_version": 1,
            "name": project.name,
            "python_version": env_info.python_version,
            "dependencies": new_dependencies,
        }
        if local_set:
            desired_manifest["local_packages"] = sorted(local_set)

        idx = MetadataIndex()
        target_env = TargetEnvironment.from_env_info(env_info)
        lock_metas: list[PackageMetadata] = []
        storage_modes: dict[str, str] = {}
        direct_specs: dict[str, str | None] = {}
        extras_map: dict[str, tuple[str, ...]] = {}
        for rpkg, sp, _act in store_items:
            meta = idx.get_store_metadata(sp)
            lock_metas.append(meta)
            storage_modes[sp.name] = "local" if sp.name in local_set else "shared"
            if rpkg.is_direct:
                direct_specs[sp.name] = rpkg.requested_spec
            if rpkg.extras:
                extras_map[sp.name] = tuple(rpkg.extras)

        root_for_graph = list(new_dependencies) or [
            (direct_specs.get(m.name) or m.name)
            for m in lock_metas
            if m.name in direct_specs
        ]
        dep_graph = DependencyGraph.from_resolved(
            project_name=project.name,
            root_requirements=root_for_graph,
            packages=lock_metas,
            target_env=target_env,
            active_extras_map=extras_map or None,
            storage_modes=storage_modes,
        )
        desired_lockfile = build_lockfile_v2(
            project_name=project.name,
            target_env=target_env,
            packages=lock_metas,
            graph=dep_graph,
            manifest=desired_manifest,
            storage_modes=storage_modes,
            direct_specs=direct_specs,
            active_extras=extras_map,
        )

        tx = self.journal.begin(
            "project_install",
            "linking_env",
            {
                "project_id": project.id,
                "project_name": project.name,
                "project_dir": str(project_dir),
                "env_path": str(env_info.env_path),
                "previous_links": [
                    {
                        "store_package_id": r.store_package_id,
                        "store_path": r.store_package.store_path,
                        "is_direct": r.is_direct,
                        "requested_spec": r.requested_spec,
                        "storage_mode": r.storage_mode,
                        "linked_paths": r.linked_paths,
                    }
                    for r in old_records
                ],
                "desired_links": [
                    {
                        "store_package_id": sp.id,
                        "store_path": sp.store_path,
                        "is_direct": rpkg.is_direct,
                        "requested_spec": rpkg.requested_spec,
                        "storage_mode": "local" if sp.name in local_set else "shared",
                        "requires_dist": rpkg.requires_dist,
                    }
                    for rpkg, sp, _act in store_items
                ],
                "previous_manifest": previous_manifest,
                "previous_lockfile": previous_lockfile,
                "desired_manifest": desired_manifest,
                "desired_lockfile": desired_lockfile,
            },
        )

        to_unlink = [
            rec for rec in old_records if rec.store_package_id not in desired_store_ids
        ]
        keep_paths: set[str] = set()
        for rec in old_records:
            if rec.store_package_id in desired_store_ids:
                keep_paths.update(rec.linked_paths)

        unlinked_records: list[ProjectPackageRecord] = []
        newly_linked: list[tuple[StorePackageRecord, list[str]]] = []
        final_links: list[tuple[int, bool, str | None, list[str], str]] = []
        actions: list[InstallAction] = []
        db_committed = False

        try:
            for rec in to_unlink:
                unlink_paths_from_env(
                    env_info, rec.linked_paths, protected_paths=keep_paths
                )
                unlinked_records.append(rec)

            for rpkg, sp, store_action in store_items:
                target_mode = "local" if sp.name in local_set else "shared"
                prev_rec = old_by_store_id.get(sp.id)
                if prev_rec is not None and prev_rec.storage_mode == target_mode:
                    linked_paths = prev_rec.linked_paths
                else:
                    if prev_rec is not None:
                        unlink_paths_from_env(
                            env_info, prev_rec.linked_paths, protected_paths=keep_paths
                        )
                        unlinked_records.append(prev_rec)
                    if target_mode == "local":
                        linked_paths = copy_package_to_env_writable(sp, env_info)
                    else:
                        linked_paths = link_package_to_env(sp, env_info)
                    newly_linked.append((sp, linked_paths))

                final_links.append(
                    (sp.id, rpkg.is_direct, rpkg.requested_spec, linked_paths, target_mode)
                )
                actions.append(
                    InstallAction(
                        name=sp.name,
                        version=sp.version,
                        tag_key=sp.tag_key,
                        store_action=store_action,
                        is_direct=rpkg.is_direct,
                        store_path=sp.store_path,
                    )
                )

            self.journal.advance(tx, "updating_registry")
            self.db.replace_project_packages(project.id, final_links)
            db_committed = True
            self.journal.advance(tx, "committed_db")

            _atomic_write_json(project_dir / MANIFEST_FILENAME, desired_manifest)
            _atomic_write_json(project_dir / LOCKFILE_FILENAME, desired_lockfile)
            self.journal.commit_and_remove(tx)
        except Exception:
            rollback_ok = True
            for _sp, paths in reversed(newly_linked):
                try:
                    unlink_paths_from_env(
                        env_info, paths, protected_paths=keep_paths
                    )
                except Exception:
                    rollback_ok = False
            for rec in unlinked_records:
                try:
                    if rec.storage_mode == "local":
                        copy_package_to_env_writable(rec.store_package, env_info)
                    else:
                        link_package_to_env(rec.store_package, env_info)
                except Exception:
                    rollback_ok = False
            if db_committed:
                try:
                    self.db.replace_project_packages(
                        project.id,
                        [
                            (
                                r.store_package_id,
                                r.is_direct,
                                r.requested_spec,
                                r.linked_paths,
                                r.storage_mode,
                            )
                            for r in old_records
                        ],
                    )
                except Exception:
                    rollback_ok = False
            if previous_manifest is not None:
                try:
                    _atomic_write_json(
                        project_dir / MANIFEST_FILENAME, previous_manifest
                    )
                except Exception:
                    rollback_ok = False
            if previous_lockfile is not None:
                try:
                    _atomic_write_json(
                        project_dir / LOCKFILE_FILENAME, previous_lockfile
                    )
                except Exception:
                    rollback_ok = False
            if rollback_ok:
                self.journal.commit_and_remove(tx)
            raise

        reused_count = sum(1 for a in actions if a.store_action == "reused")
        stored_count = sum(1 for a in actions if a.store_action == "stored")
        removed = [(r.store_package.name, r.store_package.version) for r in to_unlink]
        updated_project = self.db.get_project(project.name)

        return InstallResult(
            project=updated_project,
            actions=actions,
            removed=removed,
            total_packages=len(actions),
            reused_count=reused_count,
            stored_count=stored_count,
        )

    def uninstall(
        self,
        project: ProjectRecord,
        package_names: list[str],
        *,
        find_links: list[str] | None = None,
        no_index: bool = False,
        index_url: str | None = None,
        resolver: str = "pip",
    ) -> InstallResult:
        """Remove direct packages from a project and prune orphaned transitive deps."""
        recover_pending_transactions(self.config, self.db)

        with self.locks.gc_shared(operation="uninstall"):
            with self.locks.project_lock(
                project.name, exclusive=True, operation="uninstall"
            ):
                project = self.db.get_project(project.name)
                project_dir = Path(project.project_dir)
                env_info = inspect_python_env(Path(project.env_path))
                manifest = read_manifest(project_dir)
                existing_deps: list[str] = list(manifest.get("dependencies", []))
                targets = {canonicalize_name(p) for p in package_names}

                remaining_deps = [
                    spec
                    for spec in existing_deps
                    if canonicalize_name(parse_requirement_str(spec).name) not in targets
                ]
                if len(remaining_deps) == len(existing_deps):
                    missing = ", ".join(sorted(targets))
                    raise DependencyResolutionError(
                        f"Package(s) not listed in project '{project.name}' dependencies: {missing}"
                    )

                remaining_local = [
                    p
                    for p in manifest.get("local_packages", [])
                    if canonicalize_name(p) not in targets
                ]

                if not remaining_deps:
                    return self._apply_project_packages(
                        project=project,
                        project_dir=project_dir,
                        env_info=env_info,
                        new_dependencies=[],
                        store_items=[],
                        local_packages=set(remaining_local),
                    )

                resolved_pkgs = resolve_dependencies(
                    requirements=remaining_deps,
                    env_info=env_info,
                    config=self.config,
                    find_links=find_links or [],
                    no_index=no_index,
                    index_url=index_url,
                    resolver=resolver,
                    store=self.store,
                )
                store_items = self._ensure_store_items(
                    project_name=project.name,
                    resolved_pkgs=resolved_pkgs,
                    env_info=env_info,
                    find_links=find_links or [],
                    no_index=no_index,
                    index_url=index_url,
                )

                return self._apply_project_packages(
                    project=project,
                    project_dir=project_dir,
                    env_info=env_info,
                    new_dependencies=remaining_deps,
                    store_items=store_items,
                    local_packages=set(remaining_local),
                )

    def remove_project(
        self, name: str, *, delete_dir: bool = False
    ) -> tuple[ProjectRecord, int]:
        """Unregister a project and delete its isolated venv (leaving store packages intact for GC)."""
        recover_pending_transactions(self.config, self.db)

        with self.locks.gc_shared(operation="remove_project"):
            with self.locks.project_lock(
                name, exclusive=True, operation="remove_project"
            ):
                proj = self.db.get_project(name)
                tx = self.journal.begin(
                    "project_remove",
                    "pending",
                    {
                        "project_name": proj.name,
                        "env_path": proj.env_path,
                        "project_dir": proj.project_dir,
                        "delete_dir": delete_dir,
                    },
                )
                try:
                    project = self.db.delete_project(name)
                    self.journal.advance(tx, "deleted_db")

                    env_path = Path(project.env_path)
                    remove_venv(env_path)

                    project_dir = Path(project.project_dir)
                    if delete_dir and project_dir.exists():
                        shutil.rmtree(project_dir)

                    self.journal.commit_and_remove(tx)
                except Exception:
                    # If DB wasn't deleted yet, clear unstarted journal
                    try:
                        self.db.get_project(name)
                        self.journal.commit_and_remove(tx)
                    except ProjectNotFoundError:
                        pass
                    raise

                unused_count = len(self.db.list_unused_store_packages())
                return project, unused_count

    def relocate_project(self, name: str, new_project_dir: Path) -> ProjectRecord:
        """Update registered project_dir when an existing project directory moved with its manifest."""
        target_dir = new_project_dir.expanduser().resolve()
        if not target_dir.is_dir():
            raise ConfigError(f"Target project directory does not exist: {target_dir}")
        manifest_path = target_dir / MANIFEST_FILENAME
        if not manifest_path.is_file():
            raise ConfigError(
                f"Cannot relocate '{name}': no {MANIFEST_FILENAME} found in {target_dir}"
            )
        try:
            mdata = json.loads(manifest_path.read_text(encoding="utf-8"))
        except Exception as exc:
            raise ConfigError(f"Corrupt manifest {manifest_path}: {exc}") from exc
        if not isinstance(mdata, dict) or mdata.get("name") != name:
            raise ConfigError(
                f"Manifest in {target_dir} belongs to '{mdata.get('name') if isinstance(mdata, dict) else None}', expected '{name}'"
            )

        with self.locks.gc_shared(operation="relocate_project"):
            with self.locks.project_lock(
                name, exclusive=True, operation="relocate_project"
            ):
                proj = self.db.get_project(name)
                updated = self.db.update_project_dir(proj.id, target_dir)
                self.db.sync_projects_json()
                return updated

    def switch_package_to_local(
        self, project_name: str, package_name: str
    ) -> ProjectPackageRecord:
        """Convert an installed package in a project to local writable copies while preserving regular files."""
        target_canon = canonicalize_name(package_name)
        with self.locks.gc_shared(operation="switch_local"):
            with self.locks.project_lock(
                project_name, exclusive=True, operation="switch_local"
            ):
                proj = self.db.get_project(project_name)
                env_info = inspect_python_env(Path(proj.env_path))
                links = self.db.get_project_packages(proj.id)

                target_pp: ProjectPackageRecord | None = None
                updated_links = []
                for pp in links:
                    if canonicalize_name(pp.store_package.name) == target_canon:
                        target_pp = pp
                        new_paths = convert_linked_package_to_local(
                            pp.store_package, env_info, pp.linked_paths
                        )
                        updated_links.append(
                            (
                                pp.store_package_id,
                                pp.is_direct,
                                pp.requested_spec,
                                new_paths,
                                "local",
                            )
                        )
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

                if target_pp is None:
                    raise StoreError(
                        f"Package '{package_name}' is not registered in project '{project_name}'."
                    )

                self.db.replace_project_packages(proj.id, updated_links)

                manifest_path = Path(proj.project_dir) / MANIFEST_FILENAME
                if manifest_path.is_file():
                    mdata = json.loads(manifest_path.read_text(encoding="utf-8"))
                    local_list = list(mdata.get("local_packages", []))
                    if target_canon not in {canonicalize_name(x) for x in local_list}:
                        local_list.append(target_pp.store_package.name)
                        write_manifest(
                            Path(proj.project_dir),
                            mdata.get("name", proj.name),
                            mdata.get("python_version", proj.python_version),
                            list(mdata.get("dependencies", [])),
                            local_packages=local_list,
                        )

                self.db.sync_projects_json()
                for pp in self.db.get_project_packages(proj.id):
                    if canonicalize_name(pp.store_package.name) == target_canon:
                        return pp
                raise StoreError("Unexpected missing package after local switch.")

    # --- P2 Read-Only Resolution, Conflict Inspection, Graph, and Lock Operations ---

    def plan_resolution(
        self,
        project: ProjectRecord,
        *,
        find_links: list[str] | None = None,
        no_index: bool = False,
        index_url: str | None = None,
        extra_index_urls: list[str] | None = None,
        resolver: str = "auto",
        allow_prereleases: bool = False,
    ) -> ResolutionPlan:
        """Resolve a project's declared requirements read-only without mutating its environment."""
        project_dir = Path(project.project_dir)
        manifest = read_manifest(project_dir)
        env_info = inspect_python_env(Path(project.env_path))
        deps = list(manifest.get("dependencies", []))
        return resolve_plan(
            project_name=project.name,
            requirements=deps,
            env_info=env_info,
            config=self.config,
            store=self.store,
            find_links=find_links,
            no_index=no_index,
            index_url=index_url,
            extra_index_urls=extra_index_urls,
            resolver=resolver,
            allow_prereleases=allow_prereleases,
        )

    def inspect_conflicts(
        self,
        project: ProjectRecord,
        *,
        find_links: list[str] | None = None,
        no_index: bool = False,
        index_url: str | None = None,
        extra_index_urls: list[str] | None = None,
        resolver: str = "auto",
        allow_prereleases: bool = False,
    ) -> list[ConflictDetail]:
        """Inspect dependency conflicts read-only and return structured chain explanations."""
        try:
            self.plan_resolution(
                project,
                find_links=find_links,
                no_index=no_index,
                index_url=index_url,
                extra_index_urls=extra_index_urls,
                resolver=resolver,
                allow_prereleases=allow_prereleases,
            )
            return []
        except ResolutionConflictError as exc:
            return exc.conflicts

    def build_project_graph(
        self,
        project: ProjectRecord,
        *,
        from_resolved: bool = False,
        find_links: list[str] | None = None,
        no_index: bool = False,
        resolver: str = "auto",
    ) -> DependencyGraph:
        """Return a validated DependencyGraph from installed packages or read-only resolution."""
        if from_resolved:
            return self.plan_resolution(
                project,
                find_links=find_links,
                no_index=no_index,
                resolver=resolver,
            ).graph

        env_info = inspect_python_env(Path(project.env_path))
        target_env = TargetEnvironment.from_env_info(env_info)
        project_dir = Path(project.project_dir)
        manifest = (
            read_manifest(project_dir)
            if (project_dir / MANIFEST_FILENAME).is_file()
            else {"dependencies": []}
        )
        links = self.db.get_project_packages(project.id)
        idx = MetadataIndex()
        metas = [idx.get_store_metadata(pp.store_package) for pp in links]
        modes = {pp.store_package.name: pp.storage_mode for pp in links}
        direct_reqs = list(manifest.get("dependencies", []))
        if not direct_reqs:
            direct_reqs = [
                pp.requested_spec or pp.store_package.name
                for pp in links
                if pp.is_direct
            ]
        return DependencyGraph.from_resolved(
            project_name=project.name,
            root_requirements=direct_reqs,
            packages=metas,
            target_env=target_env,
            storage_modes=modes,
        )

    def explain_package_why(
        self,
        project: ProjectRecord,
        package_name: str,
        *,
        from_resolved: bool = False,
        find_links: list[str] | None = None,
        no_index: bool = False,
        resolver: str = "auto",
    ) -> list[list[str]]:
        """Explain every dependency chain requiring package_name in project."""
        graph = self.build_project_graph(
            project,
            from_resolved=from_resolved,
            find_links=find_links,
            no_index=no_index,
            resolver=resolver,
        )
        return graph.explain_why(package_name)

    def check_lockfile_status(
        self,
        project: ProjectRecord,
        *,
        find_links: list[str] | None = None,
        no_index: bool = False,
        index_url: str | None = None,
        extra_index_urls: list[str] | None = None,
        resolver: str = "auto",
        allow_prereleases: bool = False,
        strict_v2: bool = False,
    ) -> LockCheckStatus:
        """Read and validate existing pyshare.lock (v1 or v2) against current resolution without modifying files."""
        project_dir = Path(project.project_dir)
        manifest = read_manifest(project_dir)
        plan = self.plan_resolution(
            project,
            find_links=find_links,
            no_index=no_index,
            index_url=index_url,
            extra_index_urls=extra_index_urls,
            resolver=resolver,
            allow_prereleases=allow_prereleases,
        )
        links = self.db.get_project_packages(project.id)
        modes = {pp.store_package.name: pp.storage_mode for pp in links}
        for p in manifest.get("local_packages", []):
            modes[canonicalize_name(p)] = "local"

        v2_payload = build_lockfile_v2(
            project_name=project.name,
            target_env=plan.target_env,
            packages=plan.packages,
            graph=plan.graph,
            manifest=manifest,
            storage_modes=modes,
            active_extras=plan.active_extras,
        )

        try:
            validation = load_and_validate_lockfile(
                project_dir, expected_project=project.name
            )
        except Exception as exc:
            return LockCheckStatus(
                ok=False,
                schema_version=None,
                package_count=0,
                diffs=[str(exc)],
                warnings=(),
                expected_v2_payload=v2_payload,
            )

        diffs = check_lockfile_sync(validation, v2_payload, strict_v2=strict_v2)
        return LockCheckStatus(
            ok=len(diffs) == 0,
            schema_version=validation.schema_version,
            package_count=len(validation.payload.get("packages", [])),
            diffs=diffs,
            warnings=validation.warnings,
            expected_v2_payload=v2_payload,
        )

    def migrate_project_lockfile(self, project: ProjectRecord) -> tuple[bool, dict]:
        """Explicitly migrate a validated v1 pyshare.lock to deterministic v2 using verified store metadata."""
        project_dir = Path(project.project_dir)
        env_info = inspect_python_env(Path(project.env_path))
        target_env = TargetEnvironment.from_env_info(env_info)
        manifest = (
            read_manifest(project_dir)
            if (project_dir / MANIFEST_FILENAME).is_file()
            else None
        )

        with self.locks.gc_shared(operation="lock_migrate"):
            with self.locks.project_lock(
                project.name, exclusive=True, operation="lock_migrate"
            ):
                validation = load_and_validate_lockfile(
                    project_dir, expected_project=project.name
                )
                if validation.schema_version == 2:
                    return False, validation.payload

                verified_items = verify_lockfile_artifacts(
                    validation, self.store, env_info
                )
                idx = MetadataIndex()
                meta_by_key = {
                    (rec.name, rec.version, rec.tag_key): idx.get_store_metadata(rec)
                    for _entry, rec in verified_items
                }

                # Preserve storage_mode from DB/manifest alongside v1 entry data
                links = self.db.get_project_packages(project.id)
                db_modes = {pp.store_package.name: pp.storage_mode for pp in links}
                if manifest:
                    for p in manifest.get("local_packages", []):
                        db_modes[canonicalize_name(p)] = "local"
                v1_with_modes = dict(validation.payload)
                patched_entries = []
                for entry in validation.payload.get("packages", []):
                    cname = canonicalize_name(entry["name"])
                    copied = dict(entry)
                    if "storage_mode" not in copied and cname in db_modes:
                        copied["storage_mode"] = db_modes[cname]
                    patched_entries.append(copied)
                v1_with_modes["packages"] = patched_entries

                v2_payload = migrate_lockfile_v1_to_v2(
                    v1_with_modes,
                    target_env,
                    meta_by_key,
                    manifest=manifest,
                )
                validate_lockfile_payload(v2_payload, expected_project=project.name)
                write_lockfile_durable(project_dir, v2_payload)
                return True, v2_payload

    def generate_or_check_lockfile(
        self,
        project: ProjectRecord,
        *,
        check_only: bool = False,
        find_links: list[str] | None = None,
        no_index: bool = False,
        index_url: str | None = None,
        extra_index_urls: list[str] | None = None,
        resolver: str = "auto",
        allow_prereleases: bool = False,
        strict_v2: bool = False,
    ) -> tuple[bool, list[str], dict]:
        """Generate deterministic pyshare.lock v2 or verify an existing lockfile without touching env/store."""
        if check_only:
            status = self.check_lockfile_status(
                project,
                find_links=find_links,
                no_index=no_index,
                index_url=index_url,
                extra_index_urls=extra_index_urls,
                resolver=resolver,
                allow_prereleases=allow_prereleases,
                strict_v2=strict_v2,
            )
            return status.ok, status.diffs, status.expected_v2_payload

        project_dir = Path(project.project_dir)
        manifest = read_manifest(project_dir)
        plan = self.plan_resolution(
            project,
            find_links=find_links,
            no_index=no_index,
            index_url=index_url,
            extra_index_urls=extra_index_urls,
            resolver=resolver,
            allow_prereleases=allow_prereleases,
        )
        links = self.db.get_project_packages(project.id)
        modes = {pp.store_package.name: pp.storage_mode for pp in links}
        for p in manifest.get("local_packages", []):
            modes[canonicalize_name(p)] = "local"

        v2_payload = build_lockfile_v2(
            project_name=project.name,
            target_env=plan.target_env,
            packages=plan.packages,
            graph=plan.graph,
            manifest=manifest,
            storage_modes=modes,
            active_extras=plan.active_extras,
        )

        with self.locks.project_lock(project.name, exclusive=True, operation="lock"):
            write_lockfile_durable(project_dir, v2_payload)
        return True, [], v2_payload

    # --- P3.1 Python Version Pinning & ABI-Safe Switching ---

    def pin_project_python(
        self, project: ProjectRecord, spec: str
    ) -> tuple[PythonInterpreter, Path]:
        """Resolve and pin an interpreter version/spec to project/.python-version without mutating venv."""
        project_dir = Path(project.project_dir)
        if not project_dir.is_dir():
            raise ConfigError(
                f"Cannot pin interpreter for '{project.name}': project directory missing ({project_dir})."
            )
        interp = self.python_mgr.resolve_interpreter_spec(spec, register=True)
        with self.locks.project_lock(project.name, exclusive=True, operation="python_pin"):
            # Write the exact resolved version or explicit spec cleanly
            pin_path = write_python_version_file(project_dir, str(spec).strip())
        return interp, pin_path

    def switch_project_python(
        self,
        project: ProjectRecord,
        spec: str | Path,
        *,
        pin: bool = False,
    ) -> PythonSwitchResult:
        """Transactionally switch a project's Python interpreter only if all installed packages pass ABI & Python checks."""
        recover_pending_transactions(self.config, self.db)

        with self.locks.gc_shared(operation="python_switch"):
            with self.locks.project_lock(
                project.name, exclusive=True, operation="python_switch"
            ):
                proj = self.db.get_project(project.name)
                project_dir = Path(proj.project_dir)
                old_env_path = Path(proj.env_path)
                target_interp = self.python_mgr.resolve_interpreter_spec(
                    spec, register=True
                )

                current_real = ""
                try:
                    current_real = str(Path(proj.python_executable).resolve())
                except OSError:
                    current_real = proj.python_executable

                if current_real == target_interp.canonical_path and old_env_path.is_dir():
                    if pin and project_dir.is_dir():
                        write_python_version_file(project_dir, str(spec).strip())
                    links = self.db.get_project_packages(proj.id)
                    return PythonSwitchResult(
                        project=proj,
                        previous_version=proj.python_version,
                        previous_executable=proj.python_executable,
                        new_interpreter=target_interp,
                        relinked_packages=len(links),
                        retargeted_store_entries=0,
                        switched=False,
                    )

                links = self.db.get_project_packages(proj.id)
                idx = MetadataIndex()
                target_env = TargetEnvironment.for_python(
                    target_interp.version,
                    supported_tags=target_interp.abi_tags,
                )

                # Pre-flight validation: verify every installed package is compatible BEFORE touching existing venv
                incompatibilities: list[str] = []
                plan_store: list[tuple[ProjectPackageRecord, StorePackageRecord, PackageMetadata]] = []
                retargeted = 0

                for pp in links:
                    sp = pp.store_package
                    meta = idx.get_store_metadata(sp)
                    if not is_python_compatible(meta.requires_python, target_interp.version):
                        incompatibilities.append(
                            f"{sp.name}=={sp.version}: requires Python {meta.requires_python}, incompatible with {target_interp.version}"
                        )
                        continue

                    if pp.storage_mode == "local":
                        rank = is_wheel_compatible_with_env(sp.wheel_tags, target_env)
                        if rank is None:
                            incompatibilities.append(
                                f"{sp.name}=={sp.version} (local, {sp.tag_key}): ABI/platform tags incompatible with Python {target_interp.version}"
                            )
                            continue
                        plan_store.append((pp, sp, meta))
                        continue

                    # Shared store package: reuse same entry if ABI compatible, else search central store for compatible build
                    compat_sp = self.store.find_compatible(
                        sp.name, sp.version, list(target_interp.abi_tags), verify=True
                    )
                    if compat_sp is None:
                        incompatibilities.append(
                            f"{sp.name}=={sp.version} ({sp.tag_key}): ABI/platform incompatible with Python {target_interp.version} and no compatible wheel exists in central store"
                        )
                        continue
                    if compat_sp.id != sp.id:
                        retargeted += 1
                    plan_store.append((pp, compat_sp, idx.get_store_metadata(compat_sp)))

                if incompatibilities:
                    raise CompatibilityError(
                        f"Cannot switch project '{proj.name}' from Python {proj.python_version} to {target_interp.version} ({target_interp.canonical_path}):\n  - "
                        + "\n  - ".join(incompatibilities)
                    )

                manifest_path = project_dir / MANIFEST_FILENAME
                previous_manifest = (
                    read_manifest(project_dir) if manifest_path.is_file() else None
                )
                desired_manifest = dict(previous_manifest) if previous_manifest else None
                if desired_manifest is not None:
                    desired_manifest["python_version"] = target_interp.version

                old_site_pkg = (
                    inspect_python_env(old_env_path).site_packages
                    if old_env_path.is_dir()
                    else None
                )

                new_env_dir = (
                    old_env_path.parent
                    / f".switch-new-{proj.name}-{uuid.uuid4().hex[:8]}"
                )
                bak_env_dir = (
                    old_env_path.parent
                    / f".switch-bak-{proj.name}-{uuid.uuid4().hex[:8]}"
                )
                desired_pin_spec = (
                    str(spec).strip()
                    if (pin or (project_dir / PYTHON_VERSION_FILENAME).is_file())
                    else None
                )
                tx = self.journal.begin(
                    "python_switch",
                    "staging_env",
                    {
                        "project_id": proj.id,
                        "project_name": proj.name,
                        "project_dir": str(project_dir),
                        "env_path": str(old_env_path),
                        "new_env_dir": str(new_env_dir),
                        "bak_env_dir": str(bak_env_dir),
                        "desired_manifest": desired_manifest,
                        "desired_pin_spec": desired_pin_spec,
                        "previous_python": {
                            "version": proj.python_version,
                            "executable": proj.python_executable,
                        },
                    },
                )

                swapped = False
                db_committed = False
                try:
                    new_env_info = create_venv(
                        new_env_dir, base_python=target_interp.canonical_path
                    )
                    new_links: list[tuple[int, bool, str | None, list[str], str]] = []
                    lock_metas: list[PackageMetadata] = []
                    lock_modes: dict[str, str] = {}
                    lock_specs: dict[str, str | None] = {}

                    for pp, target_sp, meta in plan_store:
                        if pp.storage_mode == "local":
                            linked_paths = copy_package_to_env_writable(
                                target_sp, new_env_info
                            )
                            # Preserve modified user files from prior local environment when present
                            if old_site_pkg is not None:
                                for rel in pp.linked_paths:
                                    if rel.startswith("site-packages/"):
                                        sub = rel[len("site-packages/") :]
                                        old_f = old_site_pkg / sub
                                        new_f = new_env_info.site_packages / sub
                                        if old_f.is_file() and not old_f.is_symlink():
                                            shutil.copy2(old_f, new_f)
                        else:
                            linked_paths = link_package_to_env(
                                target_sp, new_env_info
                            )
                        new_links.append(
                            (
                                target_sp.id,
                                pp.is_direct,
                                pp.requested_spec,
                                linked_paths,
                                pp.storage_mode,
                            )
                        )
                        lock_metas.append(meta)
                        lock_modes[target_sp.name] = pp.storage_mode
                        if pp.is_direct:
                            lock_specs[target_sp.name] = pp.requested_spec

                    # Validate new environment interpreter before atomic swap
                    verified_new = inspect_python_env(new_env_dir)

                    root_reqs = (
                        list(desired_manifest.get("dependencies", []))
                        if desired_manifest
                        else [
                            (lock_specs.get(m.name) or m.name)
                            for m in lock_metas
                            if m.name in lock_specs
                        ]
                    )
                    new_target_env = TargetEnvironment.from_env_info(verified_new)
                    dep_graph = DependencyGraph.from_resolved(
                        project_name=proj.name,
                        root_requirements=root_reqs,
                        packages=lock_metas,
                        target_env=new_target_env,
                        storage_modes=lock_modes,
                    )
                    desired_lockfile = build_lockfile_v2(
                        project_name=proj.name,
                        target_env=new_target_env,
                        packages=lock_metas,
                        graph=dep_graph,
                        manifest=desired_manifest,
                        storage_modes=lock_modes,
                        direct_specs=lock_specs,
                    )

                    desired_py_exe = str(
                        old_env_path / "bin" / verified_new.python_executable.name
                    )
                    self.journal.advance(
                        tx,
                        "swapping_env",
                        {
                            "desired_lockfile": desired_lockfile,
                            "desired_python": {
                                "version": verified_new.python_version,
                                "executable": desired_py_exe,
                            },
                        },
                    )
                    if old_env_path.is_dir():
                        os.replace(old_env_path, bak_env_dir)
                    os.replace(new_env_dir, old_env_path)
                    fsync_dir(old_env_path.parent)
                    swapped = True

                    self.journal.advance(tx, "updating_registry")
                    updated_proj = self.db.apply_python_switch_atomic(
                        project_id=proj.id,
                        tx_id=tx["tx_id"],
                        links=new_links,
                        python_version=verified_new.python_version,
                        python_executable=desired_py_exe,
                        abi_tags=verified_new.supported_tags[:25],
                    )
                    db_committed = True
                    self.journal.advance(tx, "committed_db")

                    if desired_manifest is not None:
                        atomic_write_json_durable(
                            manifest_path, desired_manifest, mode=0o644
                        )
                    if (project_dir / LOCKFILE_FILENAME).is_file():
                        write_lockfile_durable(project_dir, desired_lockfile)
                    if desired_pin_spec is not None and project_dir.is_dir():
                        write_python_version_file(project_dir, desired_pin_spec)

                    if bak_env_dir.is_dir():
                        remove_venv(bak_env_dir)
                        fsync_dir(old_env_path.parent)
                    self.journal.commit_and_remove(tx)

                    return PythonSwitchResult(
                        project=updated_proj,
                        previous_version=proj.python_version,
                        previous_executable=proj.python_executable,
                        new_interpreter=target_interp,
                        relinked_packages=len(new_links),
                        retargeted_store_entries=retargeted,
                        switched=True,
                    )
                except Exception:
                    committed_in_db = db_committed or self.db.has_committed_transaction(
                        tx["tx_id"]
                    )
                    if committed_in_db:
                        # SQLite commit is authoritative: do NOT roll back the swapped environment;
                        # advance journal best-effort so recovery can finalize idempotently.
                        try:
                            self.journal.advance(tx, "committed_db")
                        except Exception:
                            pass
                        raise

                    rollback_ok = True
                    if swapped and bak_env_dir.is_dir():
                        try:
                            if old_env_path.is_dir():
                                if new_env_dir.exists():
                                    remove_venv(new_env_dir)
                                os.replace(old_env_path, new_env_dir)
                            os.replace(bak_env_dir, old_env_path)
                            fsync_dir(old_env_path.parent)
                        except Exception:
                            rollback_ok = False
                    if new_env_dir.is_dir() and old_env_path.is_dir():
                        try:
                            remove_venv(new_env_dir)
                        except Exception:
                            rollback_ok = False
                    if rollback_ok:
                        self.journal.commit_and_remove(tx)
                    raise
