"""Project lifecycle, manifest/lockfile management, and install orchestration."""

from __future__ import annotations

import json
import os
import re
import shutil
import tempfile
from dataclasses import dataclass
from pathlib import Path

from packaging.utils import canonicalize_name

from pyshare.config import LOCKFILE_FILENAME, MANIFEST_FILENAME, PyShareConfig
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
from pyshare.linker import link_package_to_env, unlink_paths_from_env
from pyshare.resolver import (
    ResolvedPackage,
    acquire_wheel,
    merge_requirements,
    parse_requirement_str,
    parse_requirements_file,
    resolve_dependencies,
)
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


def _atomic_write_json(path: Path, payload: dict) -> None:
    path.parent.mkdir(parents=True, exist_ok=True)
    fd, tmp_name = tempfile.mkstemp(
        prefix=path.name + ".", suffix=".tmp", dir=str(path.parent)
    )
    try:
        with os.fdopen(fd, "w", encoding="utf-8") as fh:
            json.dump(payload, fh, indent=2)
            fh.write("\n")
        os.replace(tmp_name, path)
    except Exception:
        if os.path.exists(tmp_name):
            os.unlink(tmp_name)
        raise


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
    project_dir: Path, name: str, python_version: str, dependencies: list[str]
) -> None:
    _atomic_write_json(
        project_dir / MANIFEST_FILENAME,
        {
            "schema_version": 1,
            "name": name,
            "python_version": python_version,
            "dependencies": dependencies,
        },
    )


def write_lockfile(
    project_dir: Path,
    project_name: str,
    python_version: str,
    entries: list[dict],
) -> None:
    _atomic_write_json(
        project_dir / LOCKFILE_FILENAME,
        {
            "schema_version": 1,
            "project": project_name,
            "python_version": python_version,
            "generated_at": utc_now_iso(),
            "packages": sorted(entries, key=lambda e: (e["name"], e["version"])),
        },
    )


def read_lockfile(project_dir: Path) -> dict:
    lock_path = project_dir / LOCKFILE_FILENAME
    if not lock_path.is_file():
        raise ProjectNotFoundError(f"Lockfile not found: {lock_path}")
    return json.loads(lock_path.read_text(encoding="utf-8"))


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
        try:
            env_info = create_venv(env_path, base_python=python)
            env_created = True
            record = self.db.create_project(
                name=name,
                project_dir=target_dir,
                env_path=env_path,
                python_version=env_info.python_version,
                python_executable=str(env_info.python_executable),
                abi_tags=env_info.supported_tags[:25],
            )
            write_manifest(target_dir, name, env_info.python_version, [])
            write_lockfile(target_dir, name, env_info.python_version, [])
            return record
        except Exception:
            if env_created:
                remove_venv(env_path)
            if created_dir and target_dir.exists():
                shutil.rmtree(target_dir, ignore_errors=True)
            raise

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
    ) -> InstallResult:
        """Resolve, store centrally, and symlink dependencies into a project."""
        project_dir = Path(project.project_dir)
        env_info = inspect_python_env(Path(project.env_path))
        manifest = read_manifest(project_dir) if (project_dir / MANIFEST_FILENAME).is_file() else {
            "name": project.name,
            "python_version": project.python_version,
            "dependencies": [],
        }

        if locked:
            return self._install_from_lockfile(project, project_dir, env_info, manifest)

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
        )

        # Phase 1: Ensure every resolved package is in the central store BEFORE mutating the env
        store_items: list[tuple[ResolvedPackage, StorePackageRecord, str]] = []
        for rpkg in resolved_pkgs:
            existing_store = self.store.find_compatible(
                rpkg.name, rpkg.version, env_info.supported_tags
            )
            if existing_store is not None and (
                rpkg.tag_key is None or existing_store.tag_key == rpkg.tag_key
            ):
                store_items.append((rpkg, existing_store, "reused"))
                continue

            if existing_store is not None:
                # Compatible store entry exists (even if tag_key string differs)
                store_items.append((rpkg, existing_store, "reused"))
                continue

            wheel_path = acquire_wheel(
                rpkg,
                env_info=env_info,
                config=self.config,
                find_links=all_find_links,
                no_index=effective_no_index,
                index_url=effective_index_url,
                extra_index_urls=all_extra_indexes,
                allow_sdist=allow_sdist,
            )
            stored_rec = self.store.ingest_wheel(wheel_path)
            if is_tag_set_compatible(stored_rec.wheel_tags, env_info.supported_tags) is None:
                raise CompatibilityError(
                    f"Wheel {stored_rec.wheel_filename} is not compatible with "
                    f"project '{project.name}' Python {env_info.python_version}"
                )
            store_items.append((rpkg, stored_rec, "stored"))

        # Phase 2: Apply links atomically with rollback on error
        return self._apply_project_packages(
            project=project,
            project_dir=project_dir,
            env_info=env_info,
            new_dependencies=target_deps,
            store_items=store_items,
        )

    def _install_from_lockfile(
        self,
        project: ProjectRecord,
        project_dir: Path,
        env_info: EnvInfo,
        manifest: dict,
    ) -> InstallResult:
        lock = read_lockfile(project_dir)
        locked_pkgs = lock.get("packages", [])
        store_items: list[tuple[ResolvedPackage, StorePackageRecord, str]] = []

        for entry in locked_pkgs:
            name = canonicalize_name(entry["name"])
            version = entry["version"]
            tag_key = entry["tag_key"]
            expected_sha = entry.get("wheel_sha256")
            store_rec = self.db.get_store_package(name, version, tag_key)
            if store_rec is None or not Path(store_rec.store_path).is_dir():
                raise StoreError(
                    f"Locked package {name}=={version} ({tag_key}) is missing from central store. "
                    "Run `pyshare install` without `--locked` to re-fetch."
                )
            if expected_sha and store_rec.wheel_sha256 != expected_sha:
                raise StoreError(
                    f"Checksum mismatch for locked package {name}=={version}: "
                    f"store has {store_rec.wheel_sha256[:12]}, lockfile expects {expected_sha[:12]}"
                )
            if is_tag_set_compatible(store_rec.wheel_tags, env_info.supported_tags) is None:
                raise CompatibilityError(
                    f"Locked package {name}=={version} ({tag_key}) is incompatible with "
                    f"Python {env_info.python_version}"
                )
            rpkg = ResolvedPackage(
                name=name,
                version=version,
                tag_key=tag_key,
                wheel_filename=entry.get("wheel_filename"),
                download_url="",
                sha256=expected_sha,
                requires_dist=entry.get("requires_dist", []),
                is_wheel=True,
                is_direct=bool(entry.get("direct", False)),
                requested_spec=entry.get("requested_spec"),
            )
            store_items.append((rpkg, store_rec, "reused"))

        return self._apply_project_packages(
            project=project,
            project_dir=project_dir,
            env_info=env_info,
            new_dependencies=list(manifest.get("dependencies", [])),
            store_items=store_items,
        )

    def _apply_project_packages(
        self,
        *,
        project: ProjectRecord,
        project_dir: Path,
        env_info: EnvInfo,
        new_dependencies: list[str],
        store_items: list[tuple[ResolvedPackage, StorePackageRecord, str]],
    ) -> InstallResult:
        old_records = self.db.get_project_packages(project.id)
        old_by_store_id = {rec.store_package_id: rec for rec in old_records}
        desired_store_ids = {sp.id for _rp, sp, _act in store_items}

        to_unlink = [rec for rec in old_records if rec.store_package_id not in desired_store_ids]
        unlinked_records: list[ProjectPackageRecord] = []
        newly_linked: list[tuple[StorePackageRecord, list[str]]] = []
        final_links: list[tuple[int, bool, str | None, list[str]]] = []
        actions: list[InstallAction] = []
        lock_entries: list[dict] = []

        try:
            for rec in to_unlink:
                unlink_paths_from_env(env_info, rec.linked_paths)
                unlinked_records.append(rec)

            for rpkg, sp, store_action in store_items:
                if sp.id in old_by_store_id:
                    linked_paths = old_by_store_id[sp.id].linked_paths
                else:
                    linked_paths = link_package_to_env(sp, env_info)
                    newly_linked.append((sp, linked_paths))

                final_links.append(
                    (sp.id, rpkg.is_direct, rpkg.requested_spec, linked_paths)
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
                lock_entries.append(
                    {
                        "name": sp.name,
                        "version": sp.version,
                        "tag_key": sp.tag_key,
                        "wheel_filename": sp.wheel_filename,
                        "wheel_sha256": sp.wheel_sha256,
                        "direct": rpkg.is_direct,
                        "requested_spec": rpkg.requested_spec,
                        "requires_dist": rpkg.requires_dist,
                    }
                )

            self.db.replace_project_packages(project.id, final_links)
            write_manifest(
                project_dir, project.name, env_info.python_version, new_dependencies
            )
            write_lockfile(
                project_dir, project.name, env_info.python_version, lock_entries
            )
        except Exception:
            # Roll back newly linked packages and restore previously unlinked ones
            for _sp, paths in reversed(newly_linked):
                try:
                    unlink_paths_from_env(env_info, paths)
                except Exception:
                    pass
            for rec in unlinked_records:
                try:
                    link_package_to_env(rec.store_package, env_info)
                except Exception:
                    pass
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

        if not remaining_deps:
            return self._apply_project_packages(
                project=project,
                project_dir=project_dir,
                env_info=env_info,
                new_dependencies=[],
                store_items=[],
            )

        resolved_pkgs = resolve_dependencies(
            requirements=remaining_deps,
            env_info=env_info,
            config=self.config,
            find_links=find_links or [],
            no_index=no_index,
            index_url=index_url,
            resolver=resolver,
        )
        store_items: list[tuple[ResolvedPackage, StorePackageRecord, str]] = []
        for rpkg in resolved_pkgs:
            existing_store = self.store.find_compatible(
                rpkg.name, rpkg.version, env_info.supported_tags
            )
            if existing_store is not None:
                store_items.append((rpkg, existing_store, "reused"))
            else:
                wheel_path = acquire_wheel(
                    rpkg,
                    env_info=env_info,
                    config=self.config,
                    find_links=find_links or [],
                    no_index=no_index,
                    index_url=index_url,
                )
                stored_rec = self.store.ingest_wheel(wheel_path)
                store_items.append((rpkg, stored_rec, "stored"))

        return self._apply_project_packages(
            project=project,
            project_dir=project_dir,
            env_info=env_info,
            new_dependencies=remaining_deps,
            store_items=store_items,
        )

    def remove_project(
        self, name: str, *, delete_dir: bool = False
    ) -> tuple[ProjectRecord, int]:
        """Unregister a project and delete its isolated venv (leaving store packages intact for GC)."""
        project = self.db.delete_project(name)
        env_path = Path(project.env_path)
        remove_venv(env_path)

        project_dir = Path(project.project_dir)
        if delete_dir and project_dir.exists():
            shutil.rmtree(project_dir)

        unused_count = len(self.db.list_unused_store_packages())
        return project, unused_count
