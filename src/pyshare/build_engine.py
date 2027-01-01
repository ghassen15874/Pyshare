"""Isolated PEP 517/518 build engine using Store-backed build environments."""

from __future__ import annotations

import os
import shutil
import uuid
from dataclasses import dataclass
from pathlib import Path
from typing import Any

from packaging.requirements import InvalidRequirement, Requirement
from packaging.utils import canonicalize_name

from pyshare.config import PyShareConfig
from pyshare.db import RegistryDB, StorePackageRecord
from pyshare.env import (
    EnvInfo,
    create_venv,
    detect_virtualenv_cfg,
    inspect_python_env,
    is_tag_set_compatible,
    probe_interpreter,
    remove_venv,
    resolve_virtualenv_base_candidates,
)
from pyshare.exceptions import (
    BuildBackendError,
    BuildError,
    CompatibilityError,
    DependencyResolutionError,
    SdistError,
)
from pyshare.journal import (
    TransactionJournal,
    fsync_dir,
    recover_pending_transactions,
    remove_owned_build_path,
)
from pyshare.linker import link_package_to_env
from pyshare.locks import LockManager
from pyshare.pep517 import DEFAULT_HOOK_TIMEOUT_SECONDS, Pep517HookResult, run_pep517_hook
from pyshare.resolver import ResolvedPackage, acquire_temporary_wheel, resolve_dependencies
from pyshare.sdist import (
    BuildSystemSpec,
    SafeSdistExtractionResult,
    extract_sdist_safe,
    parse_build_system,
)
from pyshare.store import PackageStore
from pyshare.wheel import WheelInfo, compute_sha256, validate_wheel

DEFAULT_MIN_BUILD_FREE_BYTES = 64 * 1024 * 1024  # 64 MiB minimum headroom for build tmp_dir


@dataclass(frozen=True)
class BuildResult:
    """Result of building a wheel or sdist via the native PEP 517 engine."""

    artifact_kind: str  # "wheel" | "sdist"
    artifact_path: Path
    artifact_filename: str
    artifact_sha256: str
    build_system: BuildSystemSpec
    build_deps: tuple[ResolvedPackage, ...]
    reused_build_deps: tuple[str, ...]
    stored_build_deps: tuple[str, ...]
    dynamic_requires: tuple[str, ...]
    config_settings: dict[str, Any] | None
    isolated: bool
    wheel_info: WheelInfo | None = None
    metadata_dir_name: str | None = None
    extraction: SafeSdistExtractionResult | None = None
    stdout: str = ""
    stderr: str = ""


def _resolve_build_base_python(target_python: Path) -> Path:
    """Resolve the underlying non-virtualenv Python executable for creating an isolated build venv."""
    cfg_path = detect_virtualenv_cfg(target_python)
    if cfg_path is not None:
        for cand in resolve_virtualenv_base_candidates(cfg_path, exe_name=target_python.name):
            try:
                probed = probe_interpreter(cand)
                if not probed.is_virtualenv:
                    return Path(probed.canonical_path)
            except Exception:
                continue
    return target_python


def _copy_artifact_atomic(src_path: Path, dst_path: Path) -> None:
    dst_path.parent.mkdir(parents=True, exist_ok=True)
    tmp_dst = dst_path.parent / f".{dst_path.name}.{uuid.uuid4().hex[:8]}.tmp"
    try:
        shutil.copy2(src_path, tmp_dst)
        os.chmod(tmp_dst, 0o644)
        os.replace(tmp_dst, dst_path)
        fsync_dir(dst_path.parent)
    except Exception:
        if tmp_dst.exists():
            tmp_dst.unlink(missing_ok=True)
        raise


def _validate_returned_artifact(out_dir: Path, returned_name: str, expected_suffix: str) -> Path:
    if (
        not returned_name
        or "/" in returned_name
        or "\\" in returned_name
        or "\x00" in returned_name
        or returned_name in (".", "..")
    ):
        raise BuildBackendError(
            f"Backend returned unsafe artifact filename: {returned_name!r}"
        )
    out_root = out_dir.resolve()
    artifact_path = (out_root / returned_name).resolve()
    if not artifact_path.is_relative_to(out_root):
        raise BuildBackendError(
            f"Backend returned artifact outside staging output directory: {returned_name!r}"
        )
    if not artifact_path.is_file():
        raise BuildBackendError(
            f"Backend reported artifact '{returned_name}' that does not exist in {out_dir}"
        )
    if expected_suffix and not artifact_path.name.endswith(expected_suffix):
        raise BuildBackendError(
            f"Backend artifact '{artifact_path.name}' does not match expected '{expected_suffix}' extension"
        )
    return artifact_path


def _merge_build_specs(static_reqs: tuple[str, ...], dynamic_reqs: list[str]) -> list[str]:
    merged: list[str] = []
    seen: set[str] = set()
    for raw in list(static_reqs) + list(dynamic_reqs):
        cleaned = raw.strip()
        if not cleaned:
            raise BuildBackendError("Backend returned an empty dynamic requirement.")
        try:
            Requirement(cleaned)
        except InvalidRequirement as exc:
            raise BuildBackendError(
                f"Backend returned invalid PEP 508 dynamic requirement {raw!r}: {exc}"
            ) from exc
        if cleaned not in seen:
            seen.add(cleaned)
            merged.append(cleaned)
    return merged


class BuildEngine:
    """Orchestrates PEP 517/518 builds in Store-backed isolated environments."""

    def __init__(
        self,
        config: PyShareConfig,
        db: RegistryDB | None = None,
        store: PackageStore | None = None,
    ) -> None:
        self.config = config
        self.config.ensure_dirs()
        self.db = db or RegistryDB(config)
        self.store = store or PackageStore(config, self.db)
        self.locks = LockManager(config)
        self.journal = TransactionJournal(config)

    def _check_tmp_disk_space(self, min_free_bytes: int) -> None:
        if min_free_bytes <= 0:
            return
        usage = shutil.disk_usage(self.config.tmp_dir)
        if usage.free < min_free_bytes:
            raise BuildError(
                f"Insufficient free space in {self.config.tmp_dir}: "
                f"{usage.free} bytes available, {min_free_bytes} bytes required."
            )

    def _resolve_and_populate_build_env(
        self,
        *,
        reqs: list[str],
        build_env_info: EnvInfo,
        base_python: Path,
        find_links: list[str],
        no_index: bool,
        index_url: str | None,
        extra_index_urls: list[str],
        resolver: str,
        already_linked: dict[str, StorePackageRecord],
    ) -> tuple[list[ResolvedPackage], list[str], list[str]]:
        if not reqs:
            return [], [], []

        resolved = resolve_dependencies(
            requirements=reqs,
            env_info=build_env_info,
            config=self.config,
            find_links=find_links,
            no_index=no_index,
            index_url=index_url,
            extra_index_urls=extra_index_urls,
            allow_sdist=False,
            resolver=resolver,
            store=self.store,
        )

        # Ensure every resolved build dependency is verified in the central store
        store_items: list[tuple[ResolvedPackage, StorePackageRecord, str]] = []
        for rpkg in resolved:
            expected_whl_sha = rpkg.expected_wheel_sha256
            sp = self.store.find_compatible(
                rpkg.name,
                rpkg.version,
                build_env_info.supported_tags,
                verify=True,
                expected_sha256=expected_whl_sha,
                expected_tag_key=rpkg.tag_key if rpkg.is_wheel else None,
            )
            if sp is not None:
                store_items.append((rpkg, sp, "reused"))
                continue

            with acquire_temporary_wheel(
                rpkg,
                env_info=build_env_info,
                config=self.config,
                find_links=find_links,
                no_index=no_index,
                index_url=index_url,
                extra_index_urls=extra_index_urls,
                allow_sdist=False,
            ) as wheel_path:
                sp = self.store.ingest_wheel(wheel_path)
            if is_tag_set_compatible(sp.wheel_tags, build_env_info.supported_tags) is None:
                raise CompatibilityError(
                    f"Build dependency {sp.wheel_filename} is incompatible with Python {build_env_info.python_version}"
                )
            store_items.append((rpkg, sp, "stored"))

        # Check if any previously linked build package changed version/tag during merged resolution
        desired_by_name = {canonicalize_name(sp.name): sp for _rp, sp, _act in store_items}
        need_rebuild = any(
            name not in desired_by_name or already_linked[name].id != desired_by_name[name].id
            for name in already_linked
        )
        if need_rebuild and already_linked:
            remove_venv(build_env_info.env_path)
            rebuilt_info = create_venv(build_env_info.env_path, base_python=base_python)
            already_linked.clear()
            build_env_info = rebuilt_info

        reused: list[str] = []
        stored: list[str] = []
        for _rpkg, sp, action in store_items:
            cname = canonicalize_name(sp.name)
            if action == "reused":
                reused.append(f"{sp.name}=={sp.version}")
            else:
                stored.append(f"{sp.name}=={sp.version}")
            if cname not in already_linked:
                link_package_to_env(sp, build_env_info, verify_hashes=True)
                already_linked[cname] = sp

        return resolved, reused, stored

    def build(
        self,
        source: Path,
        *,
        out_dir: Path | None = None,
        target_env_info: EnvInfo | None = None,
        target_python: str | Path | None = None,
        artifact_kind: str = "wheel",
        isolated: bool = True,
        config_settings: dict[str, Any] | None = None,
        find_links: list[str] | None = None,
        no_index: bool = False,
        index_url: str | None = None,
        extra_index_urls: list[str] | None = None,
        resolver: str = "auto",
        timeout: float = DEFAULT_HOOK_TIMEOUT_SECONDS,
        prepare_metadata: bool = False,
        min_free_bytes: int = DEFAULT_MIN_BUILD_FREE_BYTES,
    ) -> BuildResult:
        """Build a wheel or sdist cleanly from a local directory or source archive."""
        if artifact_kind not in ("wheel", "sdist"):
            raise BuildError(f"Unsupported artifact kind: {artifact_kind!r}")

        source_path = source.expanduser().resolve()
        if not source_path.exists():
            raise SdistError(f"Build source does not exist: {source}")

        # Non-blocking stale recovery prevents serializing concurrent live builds behind gc_exclusive
        recover_pending_transactions(self.config, self.db, wait_for_lock=False)
        self._check_tmp_disk_space(min_free_bytes)

        is_archive = source_path.is_file()
        suffix = uuid.uuid4().hex[:12]

        task_src_dir = (
            self.config.tmp_dir / f"build-src-{suffix}" if is_archive else source_path
        )
        task_env_dir = self.config.tmp_dir / f"build-env-{suffix}"
        task_out_dir = self.config.tmp_dir / f"build-out-{suffix}"
        task_home_dir = self.config.tmp_dir / f"build-home-{suffix}"
        task_meta_dir = self.config.tmp_dir / f"build-meta-{suffix}"

        owned_dirs: list[Path] = [task_out_dir, task_home_dir]
        if is_archive:
            owned_dirs.append(task_src_dir)
        if isolated:
            owned_dirs.append(task_env_dir)
        if prepare_metadata and artifact_kind == "wheel":
            owned_dirs.append(task_meta_dir)

        final_out_dir = (
            out_dir.expanduser().resolve()
            if out_dir is not None
            else (source_path.parent if is_archive else source_path) / "dist"
        )

        created_dirs: list[Path] = []
        stdout_logs: list[str] = []
        stderr_logs: list[str] = []

        with self.locks.gc_shared(operation="package_build"):
            # Write WAL journal BEFORE creating any task-owned temp directories
            tx = self.journal.begin(
                "package_build",
                "initializing",
                {
                    "source_path": str(source_path),
                    "artifact_kind": artifact_kind,
                    "out_dir": str(final_out_dir),
                    "owned_dirs": [str(p) for p in owned_dirs],
                },
            )
            try:
                self._check_tmp_disk_space(min_free_bytes)

                for d in (task_out_dir, task_home_dir):
                    d.mkdir(parents=True, exist_ok=True)
                    os.chmod(d, 0o700)
                    created_dirs.append(d)

                extraction_res: SafeSdistExtractionResult | None = None
                if is_archive:
                    self.journal.advance(tx, "extracting_source")
                    created_dirs.append(task_src_dir)
                    extraction_res = extract_sdist_safe(source_path, task_src_dir)
                    work_src_dir = extraction_res.source_dir
                else:
                    work_src_dir = source_path

                spec = parse_build_system(work_src_dir)

                # Determine target python + interpreter compatibility tags
                if target_env_info is not None:
                    env_info_for_tags = target_env_info
                    raw_py = target_env_info.python_executable
                    base_python = _resolve_build_base_python(raw_py)
                    probed = probe_interpreter(base_python)
                elif target_python is not None:
                    probed = probe_interpreter(target_python)
                    base_python = _resolve_build_base_python(Path(probed.canonical_path))
                    if base_python != Path(probed.canonical_path):
                        probed = probe_interpreter(base_python)
                    env_info_for_tags = EnvInfo(
                        env_path=base_python.parent.parent,
                        python_executable=base_python,
                        python_version=probed.version,
                        site_packages=Path("."),
                        bin_dir=base_python.parent,
                        supported_tags=list(probed.supported_tags),
                    )
                else:
                    import sys

                    cur_exe = Path(sys.executable).resolve()
                    base_python = _resolve_build_base_python(cur_exe)
                    probed = probe_interpreter(base_python)
                    env_info_for_tags = EnvInfo(
                        env_path=base_python.parent.parent,
                        python_executable=base_python,
                        python_version=probed.version,
                        site_packages=Path("."),
                        bin_dir=base_python.parent,
                        supported_tags=list(probed.supported_tags),
                    )

                fl_list = list(find_links or [])
                ei_list = list(extra_index_urls or [])

                already_linked: dict[str, StorePackageRecord] = {}
                resolved_deps: list[ResolvedPackage] = []
                reused_deps: list[str] = []
                stored_deps: list[str] = []

                if isolated:
                    self.journal.advance(tx, "creating_build_env")
                    created_dirs.append(task_env_dir)
                    build_env_info = create_venv(task_env_dir, base_python=base_python)
                    exec_python = build_env_info.python_executable

                    if spec.requires:
                        self.journal.advance(tx, "resolving_build_deps")
                        resolved_deps, reused_deps, stored_deps = (
                            self._resolve_and_populate_build_env(
                                reqs=list(spec.requires),
                                build_env_info=build_env_info,
                                base_python=base_python,
                                find_links=fl_list,
                                no_index=no_index,
                                index_url=index_url,
                                extra_index_urls=ei_list,
                                resolver=resolver,
                                already_linked=already_linked,
                            )
                        )
                else:
                    build_env_info = env_info_for_tags
                    exec_python = env_info_for_tags.python_executable

                # Phase 1 hook: dynamic build requirements
                self.journal.advance(tx, "running_backend")
                req_hook = (
                    "get_requires_for_build_wheel"
                    if artifact_kind == "wheel"
                    else "get_requires_for_build_sdist"
                )
                req_res: Pep517HookResult = run_pep517_hook(
                    python_executable=exec_python,
                    source_dir=work_src_dir,
                    build_backend=spec.build_backend,
                    hook=req_hook,
                    backend_path=spec.backend_path,
                    config_settings=config_settings,
                    home_dir=task_home_dir,
                    tmp_dir=self.config.tmp_dir,
                    timeout=timeout,
                    offline=no_index,
                    isolated_interpreter=isolated,
                )
                if req_res.stdout:
                    stdout_logs.append(req_res.stdout)
                if req_res.stderr:
                    stderr_logs.append(req_res.stderr)

                dynamic_reqs = list(req_res.result or [])
                if dynamic_reqs and isolated:
                    merged_reqs = _merge_build_specs(spec.requires, dynamic_reqs)
                    resolved_deps, reused_2, stored_2 = (
                        self._resolve_and_populate_build_env(
                            reqs=merged_reqs,
                            build_env_info=build_env_info,
                            base_python=base_python,
                            find_links=fl_list,
                            no_index=no_index,
                            index_url=index_url,
                            extra_index_urls=ei_list,
                            resolver=resolver,
                            already_linked=already_linked,
                        )
                    )
                    reused_deps = sorted(set(reused_deps) | set(reused_2))
                    stored_deps = sorted(set(stored_deps) | set(stored_2))
                elif dynamic_reqs:
                    _merge_build_specs(spec.requires, dynamic_reqs)

                # Optional PEP 517 prepare_metadata_for_build_wheel hook
                meta_dir_name: str | None = None
                meta_dir_arg: Path | None = None
                if prepare_metadata and artifact_kind == "wheel":
                    task_meta_dir.mkdir(parents=True, exist_ok=True)
                    os.chmod(task_meta_dir, 0o700)
                    created_dirs.append(task_meta_dir)
                    meta_res = run_pep517_hook(
                        python_executable=exec_python,
                        source_dir=work_src_dir,
                        build_backend=spec.build_backend,
                        hook="prepare_metadata_for_build_wheel",
                        backend_path=spec.backend_path,
                        config_settings=config_settings,
                        metadata_directory=task_meta_dir,
                        home_dir=task_home_dir,
                        tmp_dir=self.config.tmp_dir,
                        timeout=timeout,
                        offline=no_index,
                        isolated_interpreter=isolated,
                    )
                    if meta_res.stdout:
                        stdout_logs.append(meta_res.stdout)
                    if meta_res.stderr:
                        stderr_logs.append(meta_res.stderr)
                    if not meta_res.hook_missing and meta_res.result:
                        candidate_name = str(meta_res.result)
                        if (
                            "/" in candidate_name
                            or "\\" in candidate_name
                            or ".." in candidate_name
                        ):
                            raise BuildBackendError(
                                f"Unsafe metadata directory name returned by backend: {candidate_name!r}",
                                hook="prepare_metadata_for_build_wheel",
                            )
                        meta_path = (task_meta_dir / candidate_name).resolve()
                        if not meta_path.is_relative_to(task_meta_dir.resolve()) or not meta_path.is_dir():
                            raise BuildBackendError(
                                f"Missing prepared metadata directory: {candidate_name!r}",
                                hook="prepare_metadata_for_build_wheel",
                            )
                        meta_dir_name = candidate_name
                        meta_dir_arg = meta_path

                # Final build hook
                if artifact_kind == "wheel":
                    build_res = run_pep517_hook(
                        python_executable=exec_python,
                        source_dir=work_src_dir,
                        build_backend=spec.build_backend,
                        hook="build_wheel",
                        backend_path=spec.backend_path,
                        config_settings=config_settings,
                        wheel_directory=task_out_dir,
                        metadata_directory=meta_dir_arg,
                        home_dir=task_home_dir,
                        tmp_dir=self.config.tmp_dir,
                        timeout=timeout,
                        offline=no_index,
                        isolated_interpreter=isolated,
                    )
                    expected_ext = ".whl"
                else:
                    build_res = run_pep517_hook(
                        python_executable=exec_python,
                        source_dir=work_src_dir,
                        build_backend=spec.build_backend,
                        hook="build_sdist",
                        backend_path=spec.backend_path,
                        config_settings=config_settings,
                        sdist_directory=task_out_dir,
                        home_dir=task_home_dir,
                        tmp_dir=self.config.tmp_dir,
                        timeout=timeout,
                        offline=no_index,
                        isolated_interpreter=isolated,
                    )
                    expected_ext = ".tar.gz"

                if build_res.stdout:
                    stdout_logs.append(build_res.stdout)
                if build_res.stderr:
                    stderr_logs.append(build_res.stderr)

                self.journal.advance(tx, "verifying_output")
                staged_artifact = _validate_returned_artifact(
                    task_out_dir, str(build_res.result), expected_ext
                )

                wheel_info: WheelInfo | None = None
                if artifact_kind == "wheel":
                    wheel_info = validate_wheel(staged_artifact)
                    if (
                        is_tag_set_compatible(
                            wheel_info.wheel_tags, env_info_for_tags.supported_tags
                        )
                        is None
                    ):
                        raise CompatibilityError(
                            f"Built wheel {staged_artifact.name} is not compatible with "
                            f"target Python {env_info_for_tags.python_version}"
                        )

                artifact_sha = compute_sha256(staged_artifact)
                all_stdout = "".join(stdout_logs)
                all_stderr = "".join(stderr_logs)

                dest_artifact = final_out_dir / staged_artifact.name
                _copy_artifact_atomic(staged_artifact, dest_artifact)

                return BuildResult(
                    artifact_kind=artifact_kind,
                    artifact_path=dest_artifact,
                    artifact_filename=dest_artifact.name,
                    artifact_sha256=artifact_sha,
                    build_system=spec,
                    build_deps=tuple(resolved_deps),
                    reused_build_deps=tuple(reused_deps),
                    stored_build_deps=tuple(stored_deps),
                    dynamic_requires=tuple(dynamic_reqs),
                    config_settings=config_settings,
                    isolated=isolated,
                    wheel_info=wheel_info,
                    metadata_dir_name=meta_dir_name,
                    extraction=extraction_res,
                    stdout=all_stdout,
                    stderr=all_stderr,
                )
            finally:
                cleanup_ok = True
                cleanup_errors: list[str] = []
                for d in reversed(created_dirs):
                    try:
                        removed, _is_owned = remove_owned_build_path(
                            self.config.tmp_dir, d, ignore_errors=False
                        )
                        if not removed:
                            cleanup_ok = False
                    except OSError as exc:
                        cleanup_ok = False
                        cleanup_errors.append(f"{d.name}: {exc}")
                if cleanup_ok:
                    self.journal.commit_and_remove(tx)
                elif cleanup_errors:
                    import sys

                    active_exc = sys.exc_info()[1]
                    if active_exc is not None:
                        if hasattr(active_exc, "add_note"):
                            active_exc.add_note(
                                "Build cleanup also failed (journal preserved for recovery): "
                                + "; ".join(cleanup_errors)
                            )
                    else:
                        raise BuildError(
                            "Failed cleaning build staging directories: "
                            + "; ".join(cleanup_errors)
                        )
