"""Store-aware backtracking dependency resolver and conflict explainer."""

from __future__ import annotations

import itertools
from dataclasses import dataclass, field
from pathlib import Path
from typing import Protocol, Sequence
from urllib.parse import unquote, urlparse

from packaging.requirements import Requirement
from packaging.specifiers import SpecifierSet
from packaging.utils import canonicalize_name
from packaging.version import Version

from pyshare.db import RegistryDB
from pyshare.exceptions import DependencyResolutionError
from pyshare.graph import DependencyGraph
from pyshare.metadata import (
    MetadataIndex,
    PackageMetadata,
    TargetEnvironment,
    evaluate_marker,
    is_python_compatible,
    is_wheel_compatible_with_env,
    parse_requirement_strict,
)
from pyshare.store import PackageStore


class PackageProvider(Protocol):
    """Provider of candidate PackageMetadata records for a normalized package name."""

    def get_candidates(self, name: str) -> list[PackageMetadata]:
        ...


class StoreArtifactProvider:
    """Provides verified package artifacts already stored in ~/.pyshare/store/."""

    def __init__(
        self,
        store: PackageStore,
        metadata_index: MetadataIndex | None = None,
        *,
        verify_entries: bool = True,
    ) -> None:
        self.store = store
        self.db: RegistryDB = store.db
        self.index = metadata_index or MetadataIndex(store.config.cache_dir / "metadata")
        self.verify_entries = verify_entries

    def get_candidates(self, name: str) -> list[PackageMetadata]:
        canon = canonicalize_name(name)
        records = self.db.find_store_candidates(canon)
        results: list[PackageMetadata] = []
        for rec in records:
            sp_dir = Path(rec.store_path)
            if not sp_dir.is_dir():
                continue
            if self.verify_entries:
                self.store.verify_entry(rec, verify_hashes=True, verify_permissions=True)
            results.append(self.index.get_store_metadata(rec))
        return results


class WheelhouseArtifactProvider:
    """Indexes local .whl artifacts in --find-links directories lazily by package name."""

    def __init__(
        self,
        find_links: Sequence[str],
        metadata_index: MetadataIndex | None = None,
    ) -> None:
        self.dirs: list[Path] = []
        for raw in find_links:
            parsed = urlparse(raw)
            if parsed.scheme == "file":
                p = Path(unquote(parsed.path))
            elif "://" not in raw:
                p = Path(raw)
            else:
                continue
            if p.is_dir():
                self.dirs.append(p.resolve())
        self.index = metadata_index or MetadataIndex()
        self._wheel_paths_by_pkg: dict[str, list[Path]] | None = None

    def _scan_dirs(self) -> None:
        by_pkg: dict[str, list[Path]] = {}
        for directory in self.dirs:
            for whl in sorted(directory.glob("*.whl")):
                parts = whl.name.split("-")
                if len(parts) < 5:
                    continue
                canon = canonicalize_name(parts[0])
                by_pkg.setdefault(canon, []).append(whl)
        self._wheel_paths_by_pkg = by_pkg

    def get_candidates(self, name: str) -> list[PackageMetadata]:
        if self._wheel_paths_by_pkg is None:
            self._scan_dirs()
        assert self._wheel_paths_by_pkg is not None
        canon = canonicalize_name(name)
        out: list[PackageMetadata] = []
        for whl in self._wheel_paths_by_pkg.get(canon, []):
            try:
                out.append(self.index.get_wheel_metadata(whl))
            except Exception:
                continue
        return out


class InMemoryArtifactProvider:
    """Synthetic PackageMetadata provider for unit tests and virtual graphs."""

    def __init__(self, packages: Sequence[PackageMetadata]) -> None:
        self._by_name: dict[str, list[PackageMetadata]] = {}
        for pkg in packages:
            canon = canonicalize_name(pkg.name)
            self._by_name.setdefault(canon, []).append(pkg)

    def get_candidates(self, name: str) -> list[PackageMetadata]:
        return list(self._by_name.get(canonicalize_name(name), []))


class CompositeArtifactProvider:
    """Combines multiple providers cleanly, deduplicating (version, tag_key) store-first."""

    def __init__(self, providers: Sequence[PackageProvider]) -> None:
        self.providers = list(providers)
        self._cache: dict[str, list[PackageMetadata]] = {}

    def get_candidates(self, name: str) -> list[PackageMetadata]:
        canon = canonicalize_name(name)
        cached = self._cache.get(canon)
        if cached is not None:
            return cached

        seen: dict[tuple[str, str], PackageMetadata] = {}
        # Providers checked in order; central store entries win for matching (version, tag_key)
        # ONLY when digests match (or are absent). Differing explicit wheel digests must remain
        # visible so Store-first hash integrity raises StoreError instead of silently reusing.
        for provider in self.providers:
            for cand in provider.get_candidates(canon):
                key = (cand.version, cand.tag_key)
                existing = seen.get(key)
                if existing is None:
                    seen[key] = cand
                elif existing.source != "store" and cand.source == "store":
                    if (
                        not existing.wheel_sha256
                        or not cand.wheel_sha256
                        or existing.wheel_sha256.lower() == cand.wheel_sha256.lower()
                    ):
                        seen[key] = cand
                elif existing.source == "store" and cand.source != "store":
                    if (
                        existing.wheel_sha256
                        and cand.wheel_sha256
                        and existing.wheel_sha256.lower() != cand.wheel_sha256.lower()
                    ):
                        seen[key] = cand

        deduped = list(seen.values())
        self._cache[canon] = deduped
        return deduped


@dataclass(frozen=True)
class ConstraintOrigin:
    """Provenance of a single requirement constraint in the graph."""

    chain: tuple[str, ...]
    raw_requirement: str
    specifier: SpecifierSet
    extras: frozenset[str] = frozenset()

    def format_chain(self) -> str:
        return " -> ".join([*self.chain, self.raw_requirement])


@dataclass(frozen=True)
class ConflictDetail:
    """Human-interpretable explanation for an unsatisfiable dependency constraint."""

    package: str
    reason_kind: str  # version_conflict | requires_python | tag_incompatible | missing_package | missing_extra
    chains: tuple[str, ...]
    message: str


class ResolutionConflictError(DependencyResolutionError):
    """Raised when dependency resolution fails, with structured conflict chains."""

    def __init__(
        self,
        message: str,
        *,
        conflicts: Sequence[ConflictDetail] = (),
        missing_packages: Sequence[str] = (),
    ) -> None:
        super().__init__(message)
        self.conflicts = list(conflicts)
        self.missing_packages = list(missing_packages)


@dataclass(frozen=True)
class ResolutionPlan:
    """Complete deterministic output of dependency resolution before installation."""

    project_name: str
    target_env: TargetEnvironment
    root_requirements: tuple[str, ...]
    packages: tuple[PackageMetadata, ...]
    graph: DependencyGraph
    active_extras: dict[str, tuple[str, ...]]
    reused_from_store: tuple[PackageMetadata, ...]
    to_acquire: tuple[PackageMetadata, ...]
    missing_from_local: tuple[str, ...] = ()
    warnings: tuple[str, ...] = ()


@dataclass
class _SolverState:
    selected: dict[str, PackageMetadata] = field(default_factory=dict)
    extras: dict[str, frozenset[str]] = field(default_factory=dict)
    constraints: dict[str, list[ConstraintOrigin]] = field(default_factory=dict)
    expanded: set[tuple[str, str, frozenset[str]]] = field(default_factory=set)

    def copy(self) -> _SolverState:
        return _SolverState(
            selected=dict(self.selected),
            extras=dict(self.extras),
            constraints={k: list(v) for k, v in self.constraints.items()},
            expanded=set(self.expanded),
        )


def resolve_with_backtracking(
    project_name: str,
    root_requirements: Sequence[str],
    provider: PackageProvider,
    target_env: TargetEnvironment,
    *,
    allow_prereleases: bool = False,
    direct_urls: dict[str, PackageMetadata] | None = None,
    max_steps: int = 20000,
) -> ResolutionPlan:
    """Solve dependencies deterministically via backtracking, reporting exact conflict chains."""
    parsed_roots: list[Requirement] = [
        parse_requirement_strict(r) for r in root_requirements if r.strip()
    ]
    url_overrides = {
        canonicalize_name(k): v for k, v in (direct_urls or {}).items()
    }

    init_state = _SolverState()
    for req in parsed_roots:
        if not evaluate_marker(req.marker, target_env, active_extras=()):
            continue
        cname = canonicalize_name(req.name)
        extras = frozenset(canonicalize_name(e) for e in req.extras)
        init_state.extras[cname] = init_state.extras.get(cname, frozenset()) | extras
        init_state.constraints.setdefault(cname, []).append(
            ConstraintOrigin(
                chain=(project_name,),
                raw_requirement=str(req),
                specifier=req.specifier,
                extras=extras,
            )
        )

    steps = 0
    conflict_log: list[ConflictDetail] = []
    missing_log: set[str] = set()

    def filter_candidates(
        pkg_name: str,
        origins: Sequence[ConstraintOrigin],
        req_extras: frozenset[str],
    ) -> tuple[list[tuple[PackageMetadata, int]], list[ConflictDetail]]:
        if pkg_name in url_overrides:
            raw_cands = [url_overrides[pkg_name]]
        else:
            raw_cands = provider.get_candidates(pkg_name)

        if not raw_cands:
            missing_log.add(pkg_name)
            chains = tuple(dict.fromkeys(o.format_chain() for o in origins))
            return [], [
                ConflictDetail(
                    package=pkg_name,
                    reason_kind="missing_package",
                    chains=chains,
                    message=f"No artifacts found for '{pkg_name}' required by: {'; '.join(chains)}",
                )
            ]

        specs = [o.specifier for o in origins]
        allow_pre = allow_prereleases or any(bool(sp.prereleases) for sp in specs)

        accepted: list[tuple[PackageMetadata, int]] = []
        python_rejected: list[tuple[PackageMetadata, str]] = []
        tag_rejected: list[PackageMetadata] = []
        extra_rejected: list[tuple[PackageMetadata, set[str]]] = []
        version_rejected: list[tuple[PackageMetadata, list[ConstraintOrigin]]] = []

        for cand in raw_cands:
            if not is_python_compatible(
                cand.requires_python, target_env.python_version, allow_prereleases=allow_pre
            ):
                python_rejected.append((cand, cand.requires_python or ""))
                continue

            tag_rank = is_wheel_compatible_with_env(cand.wheel_tags, target_env)
            if tag_rank is None:
                tag_rejected.append(cand)
                continue

            if req_extras:
                declared = cand.declared_extras()
                if declared and not req_extras.issubset(declared):
                    extra_rejected.append((cand, set(req_extras - declared)))
                    continue

            ver = cand.parsed_version
            violators = [
                o for o in origins if not o.specifier.contains(ver, prereleases=allow_pre)
            ]
            if violators:
                version_rejected.append((cand, violators))
                continue

            accepted.append((cand, tag_rank))

        # Order highest version first, then store-resident first, then best tag specificity rank
        accepted.sort(
            key=lambda item: (
                item[0].parsed_version,
                1 if item[0].source == "store" else 0,
                -item[1],
            ),
            reverse=True,
        )

        if accepted:
            return accepted, []

        issues: list[ConflictDetail] = []
        if version_rejected:
            # Build clean pairwise chain explanation showing why candidate versions failed
            chains = tuple(dict.fromkeys(o.format_chain() for o in origins))
            if len(chains) >= 2:
                msg = (
                    f"Incompatible version constraints for '{pkg_name}':\n  "
                    + "\n  conflicts with:\n  ".join(chains[:4])
                )
            else:
                msg = (
                    f"No version of '{pkg_name}' satisfies constraint "
                    f"{chains[0] if chains else pkg_name} "
                    f"(available: {', '.join(sorted({c.version for c, _ in version_rejected}))})"
                )
            issues.append(
                ConflictDetail(
                    package=pkg_name,
                    reason_kind="version_conflict",
                    chains=chains,
                    message=msg,
                )
            )
        if python_rejected and not accepted:
            chains = tuple(dict.fromkeys(o.format_chain() for o in origins))
            req_pys = ", ".join(
                sorted({f"{c.name}=={c.version} (Requires-Python: {rp})" for c, rp in python_rejected})
            )
            issues.append(
                ConflictDetail(
                    package=pkg_name,
                    reason_kind="requires_python",
                    chains=chains,
                    message=f"'{pkg_name}' incompatible with target Python {target_env.python_version}: {req_pys}",
                )
            )
        if tag_rejected and not accepted:
            chains = tuple(dict.fromkeys(o.format_chain() for o in origins))
            tags_desc = ", ".join(sorted({c.tag_key for c in tag_rejected}))
            issues.append(
                ConflictDetail(
                    package=pkg_name,
                    reason_kind="tag_incompatible",
                    chains=chains,
                    message=(
                        f"'{pkg_name}' wheel tags [{tags_desc}] are incompatible with "
                        f"target environment Python {target_env.python_version}"
                    ),
                )
            )
        if extra_rejected and not accepted:
            chains = tuple(dict.fromkeys(o.format_chain() for o in origins))
            missing_ex = sorted({ex for _, exs in extra_rejected for ex in exs})
            issues.append(
                ConflictDetail(
                    package=pkg_name,
                    reason_kind="missing_extra",
                    chains=chains,
                    message=f"'{pkg_name}' does not provide requested extra(s): {', '.join(missing_ex)}",
                )
            )
        return [], issues

    def expand_selected(state: _SolverState, pkg_name: str) -> ConflictDetail | None:
        pkg = state.selected[pkg_name]
        ex = state.extras.get(pkg_name, frozenset())
        exp_key = (pkg.name, pkg.version, ex)
        if exp_key in state.expanded:
            return None
        state.expanded.add(exp_key)

        parent_origins = state.constraints.get(pkg_name, [])
        base_chain = (
            (*parent_origins[0].chain, f"{pkg.name}=={pkg.version}")
            if parent_origins
            else (project_name, f"{pkg.name}=={pkg.version}")
        )

        for raw_dep in pkg.requires_dist:
            dep_req = parse_requirement_strict(raw_dep)
            if not evaluate_marker(dep_req.marker, target_env, active_extras=ex):
                continue
            child = canonicalize_name(dep_req.name)
            child_extras = frozenset(canonicalize_name(e) for e in dep_req.extras)
            new_origin = ConstraintOrigin(
                chain=base_chain,
                raw_requirement=str(dep_req),
                specifier=dep_req.specifier,
                extras=child_extras,
            )
            state.constraints.setdefault(child, []).append(new_origin)
            state.extras[child] = state.extras.get(child, frozenset()) | child_extras

            # Cycle/already-selected check: verify already selected version and extra validity!
            if child in state.selected:
                chosen = state.selected[child]
                child_origins = state.constraints[child]
                allow_pre = allow_prereleases or any(
                    bool(o.specifier.prereleases) for o in child_origins
                )
                if not dep_req.specifier.contains(chosen.parsed_version, prereleases=allow_pre):
                    chains = tuple(dict.fromkeys(o.format_chain() for o in child_origins))
                    return ConflictDetail(
                        package=child,
                        reason_kind="version_conflict",
                        chains=chains,
                        message=(
                            f"Constraint conflict on already-selected '{child}=={chosen.version}':\n  "
                            + "\n  conflicts with:\n  ".join(chains[:4])
                        ),
                    )
                if child_extras:
                    declared = chosen.declared_extras()
                    if declared and not child_extras.issubset(declared):
                        missing_ex = sorted(child_extras - declared)
                        chains = tuple(dict.fromkeys(o.format_chain() for o in child_origins))
                        return ConflictDetail(
                            package=child,
                            reason_kind="missing_extra",
                            chains=chains,
                            message=(
                                f"'{child}=={chosen.version}' does not support requested extra(s): "
                                f"{', '.join(missing_ex)}"
                            ),
                        )
                # Newly activated extras on an already selected package must expand cleanly
                sub_err = expand_selected(state, child)
                if sub_err is not None:
                    return sub_err
        return None

    def solve(state: _SolverState) -> _SolverState | None:
        nonlocal steps
        steps += 1
        if steps > max_steps:
            conflict_log.append(
                ConflictDetail(
                    package="*",
                    reason_kind="version_conflict",
                    chains=(),
                    message=f"Resolver exceeded backtracking budget ({max_steps} states).",
                )
            )
            return None

        # 1. Expand any selected package that has unexpanded extras
        for name in sorted(state.selected):
            pkg = state.selected[name]
            ex = state.extras.get(name, frozenset())
            if (pkg.name, pkg.version, ex) not in state.expanded:
                err = expand_selected(state, name)
                if err is not None:
                    conflict_log.append(err)
                    return None

        # 2. Find unselected packages that already have constraints
        unassigned = [name for name in sorted(state.constraints) if name not in state.selected]
        if not unassigned:
            return state

        # 3. Minimum Remaining Values (MRV): pick constrained package with fewest valid candidates
        ranked_choices: list[tuple[int, str, list[tuple[PackageMetadata, int]]]] = []
        for name in unassigned:
            cands, issues = filter_candidates(
                name,
                state.constraints[name],
                state.extras.get(name, frozenset()),
            )
            if not cands:
                conflict_log.extend(issues)
                return None
            ranked_choices.append((len(cands), name, cands))

        ranked_choices.sort(key=lambda item: (item[0], item[1]))
        _count, next_pkg, cands = ranked_choices[0]

        for cand, _rank in cands:
            nxt = state.copy()
            nxt.selected[next_pkg] = cand
            err = expand_selected(nxt, next_pkg)
            if err is not None:
                conflict_log.append(err)
                continue
            solved = solve(nxt)
            if solved is not None:
                return solved

        return None

    final_state = solve(init_state)
    if final_state is None:
        # Deduplicate conflict explanations preserving most informative first
        unique_msgs: list[str] = []
        seen_msgs: set[str] = set()
        dedup_conflicts: list[ConflictDetail] = []
        seen_keys: set[tuple[str, str, str]] = set()
        for c in conflict_log:
            k = (c.package, c.reason_kind, c.message)
            if k not in seen_keys:
                seen_keys.add(k)
                dedup_conflicts.append(c)
            if c.message not in seen_msgs:
                seen_msgs.add(c.message)
                unique_msgs.append(c.message)
        summary = "Dependency resolution failed:\n" + "\n\n".join(unique_msgs[:6])
        raise ResolutionConflictError(
            summary,
            conflicts=dedup_conflicts,
            missing_packages=sorted(missing_log),
        )

    ordered_pkgs = tuple(
        final_state.selected[name] for name in sorted(final_state.selected)
    )
    active_extras_tuple = {
        name: tuple(sorted(final_state.extras.get(name, frozenset())))
        for name in sorted(final_state.selected)
    }
    graph = DependencyGraph.from_resolved(
        project_name=project_name,
        root_requirements=root_requirements,
        packages=ordered_pkgs,
        target_env=target_env,
        active_extras_map=final_state.extras,
    )
    reused = tuple(p for p in ordered_pkgs if p.source == "store")
    to_acquire = tuple(p for p in ordered_pkgs if p.source != "store")

    return ResolutionPlan(
        project_name=project_name,
        target_env=target_env,
        root_requirements=tuple(r.strip() for r in root_requirements if r.strip()),
        packages=ordered_pkgs,
        graph=graph,
        active_extras=active_extras_tuple,
        reused_from_store=reused,
        to_acquire=to_acquire,
    )
