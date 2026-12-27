"""Validated dependency graph representation and query utilities for PyShare."""

from __future__ import annotations

from collections import deque
from dataclasses import dataclass
from typing import Iterable, Sequence

from packaging.utils import canonicalize_name

from pyshare.db import RegistryDB
from pyshare.metadata import (
    PackageMetadata,
    TargetEnvironment,
    evaluate_marker,
    parse_requirement_strict,
)

ROOT_NODE = "__project__"


@dataclass(frozen=True)
class GraphNode:
    """Single resolved distribution node in a project's dependency graph."""

    name: str
    version: str
    tag_key: str
    wheel_sha256: str
    direct: bool
    requested_spec: str | None
    active_extras: tuple[str, ...]
    requires_python: str | None
    storage_mode: str = "shared"
    source: str = "store"


@dataclass(frozen=True)
class GraphEdge:
    """Directed dependency relationship from parent -> child."""

    parent: str
    child: str
    specifier: str
    raw_requirement: str
    extras: tuple[str, ...] = ()
    marker: str | None = None
    satisfied_version: str | None = None


class DependencyGraph:
    """Directed dependency graph derived strictly from validated package metadata."""

    def __init__(
        self,
        project_name: str,
        nodes: dict[str, GraphNode],
        edges: list[GraphEdge],
    ) -> None:
        self.project_name = project_name
        self.nodes: dict[str, GraphNode] = dict(sorted(nodes.items()))
        # Deduplicate and sort edges deterministically
        self.edges: list[GraphEdge] = sorted(
            set(edges),
            key=lambda e: (e.parent, e.child, e.specifier, e.raw_requirement),
        )
        self._outgoing: dict[str, list[GraphEdge]] = {}
        self._incoming: dict[str, list[GraphEdge]] = {}
        for edge in self.edges:
            self._outgoing.setdefault(edge.parent, []).append(edge)
            self._incoming.setdefault(edge.child, []).append(edge)

    @classmethod
    def from_resolved(
        cls,
        project_name: str,
        root_requirements: Sequence[str],
        packages: Sequence[PackageMetadata],
        target_env: TargetEnvironment,
        *,
        active_extras_map: dict[str, set[str] | frozenset[str] | tuple[str, ...]] | None = None,
        storage_modes: dict[str, str] | None = None,
    ) -> DependencyGraph:
        """Build a DependencyGraph from resolved metadata and root requirements."""
        by_name: dict[str, PackageMetadata] = {p.name: p for p in packages}
        extras_by_pkg: dict[str, set[str]] = {
            canonicalize_name(k): {canonicalize_name(e) for e in v}
            for k, v in (active_extras_map or {}).items()
        }
        direct_specs: dict[str, str] = {}
        edges: list[GraphEdge] = []

        for raw_req in root_requirements:
            req = parse_requirement_strict(raw_req)
            if not evaluate_marker(req.marker, target_env, active_extras=()):
                continue
            cname = canonicalize_name(req.name)
            direct_specs[cname] = raw_req.strip()
            ex_tuple = tuple(sorted(canonicalize_name(e) for e in req.extras))
            extras_by_pkg.setdefault(cname, set()).update(ex_tuple)
            target_pkg = by_name.get(cname)
            edges.append(
                GraphEdge(
                    parent=ROOT_NODE,
                    child=cname,
                    specifier=str(req.specifier),
                    raw_requirement=raw_req.strip(),
                    extras=ex_tuple,
                    marker=str(req.marker) if req.marker else None,
                    satisfied_version=target_pkg.version if target_pkg else None,
                )
            )

        # Ensure extras implied by transitive edges are recorded when not supplied pre-computed
        if active_extras_map is None:
            changed = True
            while changed:
                changed = False
                for pkg_name, pkg in by_name.items():
                    active = extras_by_pkg.get(pkg_name, set())
                    for raw_dep in pkg.requires_dist:
                        dep_req = parse_requirement_strict(raw_dep)
                        if not evaluate_marker(
                            dep_req.marker, target_env, active_extras=active
                        ):
                            continue
                        child = canonicalize_name(dep_req.name)
                        if child in by_name:
                            child_extras = extras_by_pkg.setdefault(child, set())
                            new_ex = {canonicalize_name(e) for e in dep_req.extras}
                            if not new_ex.issubset(child_extras):
                                child_extras.update(new_ex)
                                changed = True

        nodes: dict[str, GraphNode] = {}
        modes = {canonicalize_name(k): v for k, v in (storage_modes or {}).items()}
        for name, pkg in sorted(by_name.items()):
            active = tuple(sorted(extras_by_pkg.get(name, set())))
            nodes[name] = GraphNode(
                name=name,
                version=pkg.version,
                tag_key=pkg.tag_key,
                wheel_sha256=pkg.wheel_sha256,
                direct=name in direct_specs,
                requested_spec=direct_specs.get(name),
                active_extras=active,
                requires_python=pkg.requires_python,
                storage_mode=modes.get(name, "shared"),
                source=pkg.source,
            )
            for raw_dep in pkg.requires_dist:
                dep_req = parse_requirement_strict(raw_dep)
                if not evaluate_marker(dep_req.marker, target_env, active_extras=active):
                    continue
                child = canonicalize_name(dep_req.name)
                child_pkg = by_name.get(child)
                edges.append(
                    GraphEdge(
                        parent=name,
                        child=child,
                        specifier=str(dep_req.specifier),
                        raw_requirement=raw_dep.strip(),
                        extras=tuple(sorted(canonicalize_name(e) for e in dep_req.extras)),
                        marker=str(dep_req.marker) if dep_req.marker else None,
                        satisfied_version=child_pkg.version if child_pkg else None,
                    )
                )

        return cls(project_name=project_name, nodes=nodes, edges=edges)

    def direct_packages(self) -> list[str]:
        return [n.name for n in self.nodes.values() if n.direct]

    def transitive_packages(self) -> list[str]:
        return [n.name for n in self.nodes.values() if not n.direct]

    def dependencies_of(self, package_name: str) -> list[GraphEdge]:
        return list(self._outgoing.get(canonicalize_name(package_name), []))

    def dependents_of(self, package_name: str) -> list[GraphEdge]:
        return list(self._incoming.get(canonicalize_name(package_name), []))

    def explain_why(self, package_name: str, *, max_chains: int = 32) -> list[list[str]]:
        """Return deterministic simple dependency chains from project root to package_name."""
        target = canonicalize_name(package_name)
        if target not in self.nodes and target not in self._incoming:
            return []

        chains: list[list[str]] = []

        def dfs(curr: str, visited: set[str], acc: list[str]) -> None:
            if len(chains) >= max_chains:
                return
            incoming = self._incoming.get(curr, [])
            for edge in incoming:
                if edge.parent == ROOT_NODE:
                    chain = [self.project_name, edge.raw_requirement, *reversed(acc)]
                    chains.append(chain)
                    continue
                if edge.parent in visited:
                    continue
                parent_node = self.nodes.get(edge.parent)
                parent_label = (
                    f"{edge.parent}=={parent_node.version}"
                    if parent_node
                    else edge.parent
                )
                step_label = f"{parent_label} ({edge.raw_requirement})"
                visited.add(edge.parent)
                dfs(edge.parent, visited, [*acc, step_label])
                visited.remove(edge.parent)

        dfs(target, {target}, [])
        return chains

    def impact_of_change(self, package_name: str) -> list[str]:
        """Return sorted list of packages that depend (directly or transitively) on package_name."""
        target = canonicalize_name(package_name)
        seen: set[str] = set()
        queue: deque[str] = deque([target])
        while queue:
            curr = queue.popleft()
            for edge in self._incoming.get(curr, []):
                if edge.parent == ROOT_NODE:
                    continue
                if edge.parent not in seen and edge.parent != target:
                    seen.add(edge.parent)
                    queue.append(edge.parent)
        return sorted(seen)

    def orphaned_if_removed(self, remove_names: Iterable[str]) -> list[str]:
        """Return packages that become unreachable from project root if remove_names are dropped."""
        drop = {canonicalize_name(p) for p in remove_names}
        reachable: set[str] = set()
        queue: deque[str] = deque()
        for edge in self._outgoing.get(ROOT_NODE, []):
            if edge.child not in drop and edge.child in self.nodes:
                reachable.add(edge.child)
                queue.append(edge.child)

        while queue:
            curr = queue.popleft()
            for edge in self._outgoing.get(curr, []):
                if edge.child not in reachable and edge.child in self.nodes:
                    reachable.add(edge.child)
                    queue.append(edge.child)

        orphaned = [n for n in self.nodes if n not in reachable]
        return sorted(orphaned)

    def detect_cycles(self) -> list[list[str]]:
        """Detect elementary directed cycles cleanly without infinite recursion."""
        state: dict[str, int] = {}  # 0=unvisited, 1=visiting, 2=done
        stack: list[str] = []
        cycles: list[list[str]] = []
        seen_signatures: set[tuple[str, ...]] = set()

        def dfs(node: str) -> None:
            state[node] = 1
            stack.append(node)
            for edge in self._outgoing.get(node, []):
                nxt = edge.child
                if nxt == ROOT_NODE or nxt not in self.nodes:
                    continue
                nxt_state = state.get(nxt, 0)
                if nxt_state == 0:
                    dfs(nxt)
                elif nxt_state == 1:
                    idx = stack.index(nxt)
                    cyc = stack[idx:] + [nxt]
                    sig = tuple(sorted(stack[idx:]))
                    if sig not in seen_signatures:
                        seen_signatures.add(sig)
                        cycles.append(cyc)
            stack.pop()
            state[node] = 2

        for name in sorted(self.nodes):
            if state.get(name, 0) == 0:
                dfs(name)
        return cycles

    def shared_with_other_projects(self, db: RegistryDB) -> dict[str, list[str]]:
        """Return packages in this graph that are shared with other projects in RegistryDB."""
        dependents_map = db.get_all_store_dependents()
        shared: dict[str, list[str]] = {}
        for name, node in sorted(self.nodes.items()):
            sp = db.get_store_package(name, node.version, node.tag_key)
            if sp is None:
                continue
            others = [
                proj
                for proj in dependents_map.get(sp.id, [])
                if proj != self.project_name
            ]
            if others:
                shared[name] = sorted(others)
        return shared

    def format_tree(self) -> str:
        """Render a deterministic human-readable ASCII dependency tree."""
        lines: list[str] = [self.project_name]
        roots = [e for e in self._outgoing.get(ROOT_NODE, []) if e.child in self.nodes]

        def render_child(
            edge: GraphEdge,
            prefix: str,
            is_last: bool,
            path_seen: set[str],
            already_printed: set[str],
        ) -> None:
            branch = "└── " if is_last else "├── "
            node = self.nodes.get(edge.child)
            if node is None:
                lines.append(f"{prefix}{branch}{edge.child} (unresolved)")
                return
            badges: list[str] = []
            if node.active_extras:
                badges.append(f"extras={','.join(node.active_extras)}")
            if node.storage_mode == "local":
                badges.append("local")
            badge_str = f" [{' '.join(badges)}]" if badges else ""
            spec_str = f" ({edge.specifier})" if edge.specifier else ""

            if edge.child in path_seen:
                lines.append(f"{prefix}{branch}{node.name}=={node.version}{spec_str} [cycle]")
                return
            if edge.child in already_printed:
                lines.append(f"{prefix}{branch}{node.name}=={node.version}{spec_str} (*)")
                return

            lines.append(f"{prefix}{branch}{node.name}=={node.version}{spec_str}{badge_str}")
            already_printed.add(edge.child)
            next_seen = set(path_seen)
            next_seen.add(edge.child)
            children = [
                e for e in self._outgoing.get(edge.child, []) if e.child in self.nodes
            ]
            ext = "    " if is_last else "│   "
            for idx, child_edge in enumerate(children):
                render_child(
                    child_edge,
                    prefix + ext,
                    idx == len(children) - 1,
                    next_seen,
                    already_printed,
                )

        printed: set[str] = set()
        for idx, edge in enumerate(roots):
            render_child(edge, "", idx == len(roots) - 1, set(), printed)
        return "\n".join(lines)

    def to_dict(self) -> dict:
        """Serialize graph nodes, edges, and detected cycles deterministically."""
        return {
            "project": self.project_name,
            "nodes": [
                {
                    "name": n.name,
                    "version": n.version,
                    "tag_key": n.tag_key,
                    "wheel_sha256": n.wheel_sha256,
                    "direct": n.direct,
                    "requested_spec": n.requested_spec,
                    "active_extras": list(n.active_extras),
                    "requires_python": n.requires_python,
                    "storage_mode": n.storage_mode,
                    "source": n.source,
                }
                for n in self.nodes.values()
            ],
            "edges": [
                {
                    "parent": e.parent,
                    "child": e.child,
                    "specifier": e.specifier,
                    "raw_requirement": e.raw_requirement,
                    "extras": list(e.extras),
                    "marker": e.marker,
                    "satisfied_version": e.satisfied_version,
                }
                for e in self.edges
            ],
            "cycles": self.detect_cycles(),
        }
