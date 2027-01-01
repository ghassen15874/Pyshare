"""Dependency resolution (pip + optional uv) and wheel acquisition for PyShare."""

from __future__ import annotations

import importlib.util
import json
import os
import shutil
import subprocess
import sys
import uuid
from contextlib import contextmanager
from dataclasses import dataclass
from pathlib import Path
from typing import Iterator
from urllib.parse import unquote, urlparse

from packaging.requirements import InvalidRequirement, Requirement
from packaging.utils import canonicalize_name, parse_wheel_filename

from pyshare.config import PyShareConfig
from pyshare.db import RegistryDB
from pyshare.env import EnvInfo
from pyshare.exceptions import (
    CompatibilityError,
    DependencyResolutionError,
    WheelError,
)
from pyshare.graph import DependencyGraph
from pyshare.journal import TransactionJournal, remove_owned_tmp_path
from pyshare.locks import LockManager
from pyshare.metadata import (
    MetadataIndex,
    PackageMetadata,
    TargetEnvironment,
    metadata_from_wheel,
    parse_requirement_strict,
)
from pyshare.solver import (
    CompositeArtifactProvider,
    InMemoryArtifactProvider,
    PackageProvider,
    ResolutionConflictError,
    ResolutionPlan,
    StoreArtifactProvider,
    WheelhouseArtifactProvider,
    resolve_with_backtracking,
)
from pyshare.store import PackageStore
from pyshare.wheel import compute_sha256, make_tag_key, validate_wheel


def _pip_runner() -> tuple[list[str], dict[str, str]]:
    """Locate a working `python -m pip` invocation without modifying system Python."""
    if importlib.util.find_spec("pip") is not None:
        return [sys.executable, "-m", "pip"], os.environ.copy()

    # Check system python3-pip-whl wheel (zipimportable via PYTHONPATH)
    wheel_dir = Path("/usr/share/python-wheels")
    if wheel_dir.is_dir():
        pip_wheels = sorted(wheel_dir.glob("pip-*.whl"), reverse=True)
        if pip_wheels:
            env = os.environ.copy()
            existing_pp = env.get("PYTHONPATH", "")
            env["PYTHONPATH"] = (
                f"{pip_wheels[0]}:{existing_pp}" if existing_pp else str(pip_wheels[0])
            )
            return [sys.executable, "-m", "pip"], env

    # Fall back to any other python3 interpreter on PATH that has pip
    for cand in ("python3.14", "python3.13", "python3.12", "python3.11", "python3"):
        exe = shutil.which(cand)
        if exe:
            probe = subprocess.run(
                [exe, "-c", "import pip"],
                capture_output=True,
                text=True,
                check=False,
            )
            if probe.returncode == 0:
                return [exe, "-m", "pip"], os.environ.copy()

    raise DependencyResolutionError(
        "No working pip module found for dependency resolution. "
        "Install python3-pip / python3-pip-whl or pass `--resolver uv`."
    )


@dataclass(frozen=True)
class ResolvedPackage:
    """A single resolved distribution from the dependency graph."""

    name: str
    version: str
    tag_key: str | None
    wheel_filename: str | None
    download_url: str
    sha256: str | None
    requires_dist: list[str]
    is_wheel: bool
    is_direct: bool
    requested_spec: str | None
    requires_python: str | None = None
    extras: tuple[str, ...] = ()
    wheel_tags: tuple[str, ...] = ()
    source: str = "pip"
    sdist_sha256: str | None = None

    @property
    def expected_wheel_sha256(self) -> str | None:
        """Return expected `.whl` SHA-256 only when the resolved artifact is a wheel."""
        return self.sha256 if self.is_wheel else None

    @property
    def expected_sdist_sha256(self) -> str | None:
        """Return expected source archive SHA-256 when the resolved artifact is an sdist."""
        if self.is_wheel:
            return None
        return self.sdist_sha256 or self.sha256


@dataclass(frozen=True)
class ParsedRequirementsFile:
    """Requirements and pip options parsed from a requirements.txt file."""

    requirements: list[str]
    find_links: list[str]
    no_index: bool
    index_url: str | None
    extra_index_urls: list[str]


def parse_requirement_str(raw: str) -> Requirement:
    """Validate and parse a PEP 508 requirement string."""
    try:
        return Requirement(raw.strip())
    except InvalidRequirement as exc:
        raise DependencyResolutionError(f"Invalid requirement '{raw}': {exc}") from exc


def parse_requirements_file(
    req_file: Path, _seen: set[Path] | None = None
) -> ParsedRequirementsFile:
    """Parse a requirements.txt file, supporting -r includes and index flags."""
    resolved = req_file.resolve()
    if not resolved.is_file():
        raise DependencyResolutionError(f"Requirements file not found: {req_file}")

    seen = _seen if _seen is not None else set()
    if resolved in seen:
        raise DependencyResolutionError(f"Circular -r include detected: {req_file}")
    seen.add(resolved)

    reqs: list[str] = []
    find_links: list[str] = []
    no_index = False
    index_url: str | None = None
    extra_index_urls: list[str] = []

    for lineno, raw_line in enumerate(
        resolved.read_text(encoding="utf-8").splitlines(), start=1
    ):
        line = raw_line.strip()
        if not line or line.startswith("#"):
            continue
        # Strip inline comments
        if " #" in line:
            line = line.split(" #", 1)[0].strip()
        if not line:
            continue

        if line.startswith(("-r ", "--requirement ")):
            inc = line.split(None, 1)[1].strip()
            inc_path = (resolved.parent / inc).resolve()
            nested = parse_requirements_file(inc_path, seen)
            reqs.extend(nested.requirements)
            find_links.extend(nested.find_links)
            no_index = no_index or nested.no_index
            if nested.index_url and not index_url:
                index_url = nested.index_url
            extra_index_urls.extend(nested.extra_index_urls)
        elif line.startswith(("-f ", "--find-links ")):
            val = line.split(None, 1)[1].strip()
            candidate = resolved.parent / val
            find_links.append(str(candidate.resolve()) if candidate.exists() else val)
        elif line == "--no-index":
            no_index = True
        elif line.startswith(("-i ", "--index-url ")):
            index_url = line.split(None, 1)[1].strip()
        elif line.startswith("--extra-index-url "):
            extra_index_urls.append(line.split(None, 1)[1].strip())
        elif line.startswith("-"):
            raise DependencyResolutionError(
                f"Unsupported option in {req_file}:{lineno}: {line}"
            )
        else:
            parse_requirement_str(line)
            reqs.append(line)

    return ParsedRequirementsFile(
        requirements=reqs,
        find_links=find_links,
        no_index=no_index,
        index_url=index_url,
        extra_index_urls=extra_index_urls,
    )


def merge_requirements(
    existing_specs: list[str], new_specs: list[str]
) -> tuple[list[str], dict[str, str]]:
    """Merge new direct requirements into existing ones, replacing matching package names."""
    ordered: dict[str, str] = {}
    for spec in existing_specs:
        req = parse_requirement_str(spec)
        ordered[canonicalize_name(req.name)] = spec.strip()

    seen_new: dict[str, str] = {}
    for spec in new_specs:
        req = parse_requirement_str(spec)
        canon = canonicalize_name(req.name)
        if canon in seen_new and seen_new[canon] != spec.strip():
            # Keep both specs if passed together in the same command so the resolver
            # catches conflicting constraints (e.g. `requests==2.32.4 requests==2.31.0`).
            pass
        seen_new[canon] = spec.strip()
        ordered[canon] = spec.strip()

    # If the caller passed conflicting specs for the same package in one call,
    # pass all new_specs plus non-overridden existing specs to the resolver.
    new_names = [canonicalize_name(parse_requirement_str(s).name) for s in new_specs]
    if len(new_names) != len(set(new_names)):
        merged = [
            spec
            for spec in existing_specs
            if canonicalize_name(parse_requirement_str(spec).name) not in set(new_names)
        ]
        merged.extend(s.strip() for s in new_specs)
        return merged, {
            canonicalize_name(parse_requirement_str(s).name): s.strip() for s in merged
        }

    return list(ordered.values()), ordered


def _can_use_local_native_solver(
    *,
    find_links: list[str],
    no_index: bool,
    index_url: str | None,
    extra_index_urls: list[str],
    allow_sdist: bool,
) -> bool:
    if allow_sdist or index_url or extra_index_urls or not no_index:
        return False
    for raw in find_links:
        parsed = urlparse(raw)
        if parsed.scheme in ("http", "https"):
            return False
    return True


def _build_local_providers(
    *,
    config: PyShareConfig,
    find_links: list[str],
    store: PackageStore | None = None,
    extra_provider: PackageProvider | None = None,
) -> tuple[CompositeArtifactProvider, MetadataIndex]:
    idx = MetadataIndex(config.cache_dir / "metadata")
    if store is None:
        db = RegistryDB(config)
        store = PackageStore(config, db)
    providers: list[PackageProvider] = [
        StoreArtifactProvider(store, idx, verify_entries=True),
        WheelhouseArtifactProvider(find_links, idx),
    ]
    if extra_provider is not None:
        providers.append(extra_provider)
    return CompositeArtifactProvider(providers), idx


def _extract_direct_url_metadata(
    requirements: Sequence[str], idx: MetadataIndex
) -> dict[str, PackageMetadata]:
    overrides: dict[str, PackageMetadata] = {}
    for raw in requirements:
        req = parse_requirement_strict(raw)
        if req.url:
            parsed = urlparse(req.url)
            local_whl = Path(unquote(parsed.path))
            meta = idx.get_wheel_metadata(local_whl)
            overrides[canonicalize_name(req.name)] = meta
    return overrides


def resolve_plan(
    *,
    project_name: str,
    requirements: list[str],
    env_info: EnvInfo,
    config: PyShareConfig,
    store: PackageStore | None = None,
    find_links: list[str] | None = None,
    no_index: bool = False,
    index_url: str | None = None,
    extra_index_urls: list[str] | None = None,
    allow_sdist: bool = False,
    resolver: str = "auto",
    allow_prereleases: bool = False,
) -> ResolutionPlan:
    """Resolve dependencies into a full ResolutionPlan with graph and store reuse summary."""
    target_env = TargetEnvironment.from_env_info(env_info)
    if not requirements:
        empty_graph = DependencyGraph(project_name, {}, [])
        return ResolutionPlan(
            project_name=project_name,
            target_env=target_env,
            root_requirements=(),
            packages=(),
            graph=empty_graph,
            active_extras={},
            reused_from_store=(),
            to_acquire=(),
        )

    fl_list = list(find_links or [])
    ei_list = list(extra_index_urls or [])
    provider, idx = _build_local_providers(config=config, find_links=fl_list, store=store)
    url_overrides = _extract_direct_url_metadata(requirements, idx)

    if resolver == "native" or _can_use_local_native_solver(
        find_links=fl_list,
        no_index=no_index,
        index_url=index_url,
        extra_index_urls=ei_list,
        allow_sdist=allow_sdist,
    ):
        return resolve_with_backtracking(
            project_name=project_name,
            root_requirements=requirements,
            provider=provider,
            target_env=target_env,
            allow_prereleases=allow_prereleases,
            direct_urls=url_overrides,
        )

    if resolver == "auto":
        # Store-first offline attempt; only fall back to remote index when missing local artifacts.
        try:
            return resolve_with_backtracking(
                project_name=project_name,
                root_requirements=requirements,
                provider=provider,
                target_env=target_env,
                allow_prereleases=allow_prereleases,
                direct_urls=url_overrides,
            )
        except ResolutionConflictError as exc:
            if not exc.missing_packages:
                raise

    # Remote / pip / uv resolution fallback converted cleanly into ResolutionPlan
    resolved = resolve_dependencies(
        requirements=requirements,
        env_info=env_info,
        config=config,
        find_links=fl_list,
        no_index=no_index,
        index_url=index_url,
        extra_index_urls=ei_list,
        allow_sdist=allow_sdist,
        resolver=resolver if resolver in ("pip", "uv") else "pip",
        store=store,
        allow_prereleases=allow_prereleases,
    )
    if store is None:
        store = PackageStore(config, RegistryDB(config))
    metas: list[PackageMetadata] = []
    for rpkg in resolved:
        # When an sdist digest is explicitly pinned, Store wheels without source provenance
        # cannot prove they were built from that exact tarball; do not claim Store reuse.
        expected_whl_sha = rpkg.expected_wheel_sha256
        expected_sd_sha = rpkg.expected_sdist_sha256
        sp_match = None
        if rpkg.is_wheel or expected_sd_sha is None:
            sp_match = store.find_compatible(
                rpkg.name,
                rpkg.version,
                env_info.supported_tags,
                verify=True,
                expected_sha256=expected_whl_sha,
                expected_tag_key=rpkg.tag_key if rpkg.is_wheel else None,
            )
        if sp_match is not None:
            metas.append(idx.get_store_metadata(sp_match))
        else:
            metas.append(
                PackageMetadata(
                    name=rpkg.name,
                    raw_name=rpkg.name,
                    version=rpkg.version,
                    tag_key=rpkg.tag_key or "unknown",
                    wheel_tags=rpkg.wheel_tags or ((rpkg.tag_key,) if rpkg.tag_key else ()),
                    wheel_filename=rpkg.wheel_filename or "",
                    wheel_sha256=expected_whl_sha or "",
                    requires_python=rpkg.requires_python,
                    requires_dist=tuple(rpkg.requires_dist),
                    source="wheel" if rpkg.download_url.startswith("file://") else "remote",
                    source_path=rpkg.download_url or None,
                )
            )
    graph = DependencyGraph.from_resolved(
        project_name=project_name,
        root_requirements=requirements,
        packages=metas,
        target_env=target_env,
    )
    return ResolutionPlan(
        project_name=project_name,
        target_env=target_env,
        root_requirements=tuple(r.strip() for r in requirements if r.strip()),
        packages=tuple(metas),
        graph=graph,
        active_extras={n.name: n.active_extras for n in graph.nodes.values()},
        reused_from_store=tuple(m for m in metas if m.source == "store"),
        to_acquire=tuple(m for m in metas if m.source != "store"),
    )


def resolve_dependencies(
    requirements: list[str],
    env_info: EnvInfo,
    config: PyShareConfig,
    *,
    find_links: list[str] | None = None,
    no_index: bool = False,
    index_url: str | None = None,
    extra_index_urls: list[str] | None = None,
    allow_sdist: bool = False,
    resolver: str = "pip",
    store: PackageStore | None = None,
    allow_prereleases: bool = False,
) -> list[ResolvedPackage]:
    """Resolve full dependency graph for a project environment."""
    if not requirements:
        return []

    fl_list = list(find_links or [])
    ei_list = list(extra_index_urls or [])

    if resolver == "native" or (
        resolver in ("pip", "auto")
        and _can_use_local_native_solver(
            find_links=fl_list,
            no_index=no_index,
            index_url=index_url,
            extra_index_urls=ei_list,
            allow_sdist=allow_sdist,
        )
    ):
        provider, idx = _build_local_providers(
            config=config, find_links=fl_list, store=store
        )
        url_overrides = _extract_direct_url_metadata(requirements, idx)
        target_env = TargetEnvironment.from_env_info(env_info)
        try:
            plan = resolve_with_backtracking(
                project_name="project",
                root_requirements=requirements,
                provider=provider,
                target_env=target_env,
                allow_prereleases=allow_prereleases,
                direct_urls=url_overrides,
            )
            direct_map = {
                canonicalize_name(parse_requirement_strict(r).name): r.strip()
                for r in requirements
            }
            resolved_out: list[ResolvedPackage] = []
            for pkg in plan.packages:
                dl_url = ""
                if pkg.source == "wheel" and pkg.source_path:
                    dl_url = Path(pkg.source_path).as_uri()
                node = plan.graph.nodes.get(pkg.name)
                resolved_out.append(
                    ResolvedPackage(
                        name=pkg.name,
                        version=pkg.version,
                        tag_key=pkg.tag_key,
                        wheel_filename=pkg.wheel_filename,
                        download_url=dl_url,
                        sha256=pkg.wheel_sha256 or None,
                        requires_dist=list(pkg.requires_dist),
                        is_wheel=True,
                        is_direct=node.direct if node else (pkg.name in direct_map),
                        requested_spec=node.requested_spec if node else direct_map.get(pkg.name),
                        requires_python=pkg.requires_python,
                        extras=node.active_extras if node else (),
                        wheel_tags=pkg.wheel_tags,
                        source=pkg.source,
                    )
                )
            return resolved_out
        except ResolutionConflictError:
            if resolver == "native" or not _can_use_local_native_solver(
                find_links=fl_list,
                no_index=no_index,
                index_url=index_url,
                extra_index_urls=ei_list,
                allow_sdist=allow_sdist,
            ):
                raise
            raise

    if resolver == "uv":
        return _resolve_with_uv_then_pip(
            requirements=requirements,
            env_info=env_info,
            config=config,
            find_links=fl_list,
            no_index=no_index,
            index_url=index_url,
            extra_index_urls=ei_list,
            allow_sdist=allow_sdist,
        )
    if resolver not in ("pip", "auto"):
        raise DependencyResolutionError(f"Unknown resolver backend: {resolver}")

    return _resolve_with_pip(
        requirements=requirements,
        env_info=env_info,
        config=config,
        find_links=fl_list,
        no_index=no_index,
        index_url=index_url,
        extra_index_urls=ei_list,
        allow_sdist=allow_sdist,
    )


def _resolve_with_uv_then_pip(
    *,
    requirements: list[str],
    env_info: EnvInfo,
    config: PyShareConfig,
    find_links: list[str],
    no_index: bool,
    index_url: str | None,
    extra_index_urls: list[str],
    allow_sdist: bool,
) -> list[ResolvedPackage]:
    """Optional uv resolver integration: compile constraints with uv, then inspect wheels."""
    uv_bin = shutil.which("uv")
    if not uv_bin:
        raise DependencyResolutionError(
            "uv resolver requested, but 'uv' executable was not found in PATH."
        )

    cmd = [
        uv_bin,
        "pip",
        "compile",
        "-",
        "--python",
        str(env_info.python_executable),
        "--no-header",
        "--no-annotate",
        "--quiet",
    ]
    if no_index:
        cmd.append("--no-index")
    if index_url:
        cmd.extend(["--index-url", index_url])
    for extra in extra_index_urls:
        cmd.extend(["--extra-index-url", extra])
    for fl in find_links:
        cmd.extend(["--find-links", fl])

    res = subprocess.run(
        cmd,
        input="\n".join(requirements) + "\n",
        capture_output=True,
        text=True,
        check=False,
    )
    if res.returncode != 0:
        raise DependencyResolutionError(
            f"uv dependency resolution failed:\n{res.stderr.strip() or res.stdout.strip()}"
        )

    pinned = [
        line.strip()
        for line in res.stdout.splitlines()
        if line.strip() and not line.strip().startswith("#")
    ]
    direct_map = {
        canonicalize_name(parse_requirement_str(r).name): r for r in requirements
    }
    resolved = _resolve_with_pip(
        requirements=pinned,
        env_info=env_info,
        config=config,
        find_links=find_links,
        no_index=no_index,
        index_url=index_url,
        extra_index_urls=extra_index_urls,
        allow_sdist=allow_sdist,
    )
    # Restore direct flags from the original user requirements
    adjusted: list[ResolvedPackage] = []
    for pkg in resolved:
        is_direct = pkg.name in direct_map
        adjusted.append(
            ResolvedPackage(
                name=pkg.name,
                version=pkg.version,
                tag_key=pkg.tag_key,
                wheel_filename=pkg.wheel_filename,
                download_url=pkg.download_url,
                sha256=pkg.sha256,
                requires_dist=pkg.requires_dist,
                is_wheel=pkg.is_wheel,
                is_direct=is_direct,
                requested_spec=direct_map.get(pkg.name),
                sdist_sha256=pkg.sdist_sha256,
            )
        )
    return adjusted


def _resolve_with_pip(
    *,
    requirements: list[str],
    env_info: EnvInfo,
    config: PyShareConfig,
    find_links: list[str],
    no_index: bool,
    index_url: str | None,
    extra_index_urls: list[str],
    allow_sdist: bool,
) -> list[ResolvedPackage]:
    """Use pip's native resolver with `--dry-run --report` against the target env."""
    config.ensure_dirs()
    report_path = config.tmp_dir / f"pip-report-{uuid.uuid4().hex[:8]}.json"

    pip_prefix, pip_env = _pip_runner()
    cmd = [
        *pip_prefix,
        "--python",
        str(env_info.python_executable),
        "install",
        "--dry-run",
        "--ignore-installed",
        "--no-input",
        "--disable-pip-version-check",
        "--report",
        str(report_path),
    ]
    if not allow_sdist:
        cmd.extend(["--only-binary", ":all:"])
    if no_index:
        cmd.append("--no-index")
    if index_url:
        cmd.extend(["--index-url", index_url])
    for extra in extra_index_urls:
        cmd.extend(["--extra-index-url", extra])
    for fl in find_links:
        cmd.extend(["--find-links", fl])
    cmd.extend(requirements)

    direct_specs: dict[str, str] = {}
    for req_str in requirements:
        req = parse_requirement_str(req_str)
        direct_specs[canonicalize_name(req.name)] = req_str

    try:
        res = subprocess.run(cmd, env=pip_env, capture_output=True, text=True, check=False)
        if res.returncode != 0:
            err_msg = res.stderr.strip() or res.stdout.strip()
            raise DependencyResolutionError(
                f"Dependency resolution failed:\n{err_msg}"
            )
        if not report_path.is_file():
            raise DependencyResolutionError("pip did not produce a resolution report.")
        report = json.loads(report_path.read_text(encoding="utf-8"))
    finally:
        if report_path.exists():
            report_path.unlink()

    resolved: list[ResolvedPackage] = []
    for item in report.get("install", []):
        meta = item.get("metadata", {})
        canon_name = canonicalize_name(meta["name"])
        version = str(meta["version"])
        dl_info = item.get("download_info", {})
        url = dl_info.get("url", "")
        hashes = dl_info.get("archive_info", {}).get("hashes", {})
        raw_sha256 = hashes.get("sha256")
        requires_dist = [str(r) for r in meta.get("requires_dist", [])]

        parsed_url = urlparse(url)
        if not raw_sha256 and parsed_url.fragment:
            for frag_part in parsed_url.fragment.split("&"):
                if frag_part.startswith("sha256="):
                    raw_sha256 = frag_part.split("=", 1)[1].strip() or None
                    break
        filename = Path(unquote(parsed_url.path)).name
        is_wheel = filename.endswith(".whl")
        tag_key: str | None = None

        if is_wheel:
            try:
                parse_wheel_filename(filename)
                tag_key = make_tag_key(filename)
            except Exception as exc:
                raise WheelError(
                    f"Resolved wheel has invalid filename '{filename}': {exc}"
                ) from exc
        elif not allow_sdist:
            raise CompatibilityError(
                f"Package {canon_name}=={version} resolved to non-wheel '{filename}'. "
                "PyShare v0.1 installs standard wheels; pass --allow-sdist to build from source."
            )

        is_direct = canon_name in direct_specs or bool(item.get("requested", False))
        resolved.append(
            ResolvedPackage(
                name=canon_name,
                version=version,
                tag_key=tag_key,
                wheel_filename=filename if is_wheel else None,
                download_url=url,
                sha256=raw_sha256 if is_wheel else None,
                sdist_sha256=None if is_wheel else raw_sha256,
                requires_dist=requires_dist,
                is_wheel=is_wheel,
                is_direct=is_direct,
                requested_spec=direct_specs.get(canon_name),
            )
        )

    return resolved


def acquire_temporary_wheel_dirs() -> tuple[str, ...]:
    return ("dl-", "wheelbuild-")


@contextmanager
def acquire_temporary_wheel(
    pkg: ResolvedPackage,
    env_info: EnvInfo,
    config: PyShareConfig,
    *,
    find_links: list[str] | None = None,
    no_index: bool = False,
    index_url: str | None = None,
    extra_index_urls: list[str] | None = None,
    allow_sdist: bool = False,
) -> Iterator[Path]:
    """Obtain a temporary local .whl path for ingestion and delete owned staging afterwards.

    Local ``file://`` wheelhouse paths are yielded directly without deletion.
    Downloaded wheels and built sdists live strictly inside ``config.tmp_dir``
    while registered in a ``wheel_acquire`` transaction journal and are
    removed deterministically once Store registration succeeds or fails.
    """
    config.ensure_dirs()
    parsed_url = urlparse(pkg.download_url)

    # 1. Local file:// wheel (user-supplied external wheelhouse: verify, never delete)
    expected_wheel_sha = pkg.expected_wheel_sha256
    expected_sdist_sha = pkg.expected_sdist_sha256
    if parsed_url.scheme == "file" and pkg.is_wheel:
        local_path = Path(unquote(parsed_url.path))
        if not local_path.is_file():
            raise DependencyResolutionError(
                f"Local wheel file does not exist for {pkg.name}=={pkg.version}: {local_path}"
            )
        if expected_wheel_sha and compute_sha256(local_path) != expected_wheel_sha:
            raise WheelError(f"SHA-256 mismatch for local wheel {local_path}")
        validate_wheel(local_path)
        yield local_path
        return

    if not pkg.is_wheel and not allow_sdist:
        raise CompatibilityError(
            f"No wheel available for {pkg.name}=={pkg.version}; pass --allow-sdist to build."
        )

    prefix = "dl-" if pkg.is_wheel else "wheelbuild-"
    work_dir = config.tmp_dir / f"{prefix}{uuid.uuid4().hex[:12]}"
    journal = TransactionJournal(config)
    locks = LockManager(config)

    with locks.gc_shared(operation="wheel_acquire"):
        tx = journal.begin(
            "wheel_acquire",
            "acquiring",
            {
                "name": pkg.name,
                "version": pkg.version,
                "download_dir": str(work_dir),
            },
        )
        try:
            work_dir.mkdir(parents=True, exist_ok=True)
            os.chmod(work_dir, 0o700)
            pip_prefix, pip_env = _pip_runner()

            if pkg.is_wheel:
                cmd = [
                    *pip_prefix,
                    "--python",
                    str(env_info.python_executable),
                    "download",
                    "--no-deps",
                    "--only-binary",
                    ":all:",
                    "--no-input",
                    "--disable-pip-version-check",
                    "--dest",
                    str(work_dir),
                ]
                if no_index:
                    cmd.append("--no-index")
                if index_url:
                    cmd.extend(["--index-url", index_url])
                for extra in extra_index_urls or []:
                    cmd.extend(["--extra-index-url", extra])
                for fl in find_links or []:
                    cmd.extend(["--find-links", fl])
                target = pkg.download_url if pkg.download_url else f"{pkg.name}=={pkg.version}"
                cmd.append(target)

                res = subprocess.run(cmd, env=pip_env, capture_output=True, text=True, check=False)
                if res.returncode != 0:
                    raise DependencyResolutionError(
                        f"Failed to download wheel for {pkg.name}=={pkg.version}:\n"
                        f"{res.stderr.strip() or res.stdout.strip()}"
                    )
                downloaded = list(work_dir.glob("*.whl"))
                if len(downloaded) != 1:
                    raise WheelError(
                        f"Expected 1 downloaded wheel for {pkg.name}=={pkg.version}, found {len(downloaded)}"
                    )
                dl_whl = downloaded[0]
                if expected_wheel_sha and compute_sha256(dl_whl) != expected_wheel_sha:
                    raise WheelError(f"Downloaded wheel checksum mismatch for {dl_whl.name}")
                validate_wheel(dl_whl)
                journal.advance(tx, "staged", {"wheel_path": str(dl_whl)})
                yield dl_whl
            else:
                # Sdist fallback only when explicitly enabled
                build_target = pkg.download_url or f"{pkg.name}=={pkg.version}"
                if parsed_url.scheme == "file":
                    local_sdist = Path(unquote(parsed_url.path))
                    if not local_sdist.is_file():
                        raise DependencyResolutionError(
                            f"Local sdist file does not exist for {pkg.name}=={pkg.version}: {local_sdist}"
                        )
                    if expected_sdist_sha and compute_sha256(local_sdist) != expected_sdist_sha:
                        raise WheelError(
                            f"SDist checksum mismatch for local archive {local_sdist.name}"
                        )
                    build_target = str(local_sdist)
                elif expected_sdist_sha:
                    sdist_dl_dir = work_dir / "sdist"
                    sdist_dl_dir.mkdir(parents=True, exist_ok=True)
                    os.chmod(sdist_dl_dir, 0o700)
                    dl_cmd = [
                        *pip_prefix,
                        "--python",
                        str(env_info.python_executable),
                        "download",
                        "--no-deps",
                        "--no-binary",
                        ":all:",
                        "--no-input",
                        "--disable-pip-version-check",
                        "--dest",
                        str(sdist_dl_dir),
                    ]
                    if no_index:
                        dl_cmd.append("--no-index")
                    if index_url:
                        dl_cmd.extend(["--index-url", index_url])
                    for extra in extra_index_urls or []:
                        dl_cmd.extend(["--extra-index-url", extra])
                    for fl in find_links or []:
                        dl_cmd.extend(["--find-links", fl])
                    dl_cmd.append(build_target)

                    dl_res = subprocess.run(dl_cmd, env=pip_env, capture_output=True, text=True, check=False)
                    if dl_res.returncode != 0:
                        raise DependencyResolutionError(
                            f"Failed to download sdist for {pkg.name}=={pkg.version}:\n"
                            f"{dl_res.stderr.strip() or dl_res.stdout.strip()}"
                        )
                    sdist_files = [p for p in sorted(sdist_dl_dir.iterdir()) if p.is_file() and not p.is_symlink()]
                    if len(sdist_files) != 1:
                        raise WheelError(
                            f"Expected 1 downloaded sdist for {pkg.name}=={pkg.version}, found {len(sdist_files)}"
                        )
                    dl_sdist = sdist_files[0]
                    if compute_sha256(dl_sdist) != expected_sdist_sha:
                        raise WheelError(
                            f"Downloaded sdist checksum mismatch for {dl_sdist.name}"
                        )
                    build_target = str(dl_sdist)

                cmd = [
                    *pip_prefix,
                    "--python",
                    str(env_info.python_executable),
                    "wheel",
                    "--no-deps",
                    "--no-input",
                    "--disable-pip-version-check",
                    "--wheel-dir",
                    str(work_dir),
                ]
                if no_index:
                    cmd.append("--no-index")
                if index_url:
                    cmd.extend(["--index-url", index_url])
                for extra in extra_index_urls or []:
                    cmd.extend(["--extra-index-url", extra])
                for fl in find_links or []:
                    cmd.extend(["--find-links", fl])
                cmd.append(build_target)

                res = subprocess.run(cmd, env=pip_env, capture_output=True, text=True, check=False)
                if res.returncode != 0:
                    raise DependencyResolutionError(
                        f"Failed to build wheel for {pkg.name}=={pkg.version}:\n"
                        f"{res.stderr.strip() or res.stdout.strip()}"
                    )
                built_wheels = list(work_dir.glob("*.whl"))
                if len(built_wheels) != 1:
                    raise WheelError(
                        f"Expected 1 built wheel for {pkg.name}=={pkg.version}, found {len(built_wheels)}"
                    )
                validate_wheel(built_wheels[0])
                journal.advance(tx, "staged", {"wheel_path": str(built_wheels[0])})
                yield built_wheels[0]
        finally:
            cleanup_err: OSError | None = None
            removed = False
            try:
                removed, _owned = remove_owned_tmp_path(
                    config.tmp_dir,
                    work_dir,
                    prefixes=acquire_temporary_wheel_dirs(),
                    ignore_errors=False,
                )
            except OSError as exc:
                cleanup_err = exc
            if removed:
                journal.commit_and_remove(tx)
            elif cleanup_err is not None:
                active_exc = sys.exc_info()[1]
                if active_exc is not None:
                    if hasattr(active_exc, "add_note"):
                        active_exc.add_note(
                            f"Temporary acquisition cleanup failed (journal preserved): {cleanup_err}"
                        )
                else:
                    raise WheelError(
                        f"Failed cleaning temporary acquisition directory '{work_dir}': {cleanup_err}"
                    ) from cleanup_err
