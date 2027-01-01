"""Command-line interface for PyShare."""

from __future__ import annotations

import argparse
import json
import os
import subprocess
import sys
from pathlib import Path
from typing import Sequence

from pyshare import __version__
from pyshare.adopt import migrate_venv, scan_venvs
from pyshare.build_engine import BuildEngine, BuildResult
from pyshare.config import PyShareConfig, get_config
from pyshare.db import RegistryDB
from pyshare.env import EnvInfo, inspect_python_env
from pyshare.exceptions import ConfigError, ProjectNotFoundError, PyShareError
from pyshare.gc import run_gc
from pyshare.integrity import check_integrity
from pyshare.journal import recover_pending_transactions
from pyshare.project import ProjectManager
from pyshare.python_manager import PythonManager, find_python_version_file, read_python_version_file
from pyshare.stats import compute_storage_stats, format_bytes


def _print_table(headers: list[str], rows: list[list[str]]) -> None:
    """Print a cleanly aligned text table."""
    if not rows:
        return
    widths = [len(h) for h in headers]
    for row in rows:
        for i, cell in enumerate(row):
            widths[i] = max(widths[i], len(cell))

    header_line = "  ".join(h.ljust(widths[i]) for i, h in enumerate(headers))
    sep_line = "  ".join("-" * widths[i] for i in range(len(headers)))
    print(header_line)
    print(sep_line)
    for row in rows:
        print("  ".join(cell.ljust(widths[i]) for i, cell in enumerate(row)))


def _cmd_create(args: argparse.Namespace, config: PyShareConfig) -> int:
    mgr = ProjectManager(config)
    proj_dir = Path(args.dir) if args.dir else None
    rec = mgr.create_project(
        args.name,
        project_dir=proj_dir,
        python=args.python,
        init_existing=False,
    )
    print(f"Created project '{rec.name}'")
    print(f"  Project dir : {rec.project_dir}")
    print(f"  Environment : {rec.env_path}")
    print(f"  Python      : {rec.python_version} ({rec.python_executable})")
    return 0


def _cmd_init(args: argparse.Namespace, config: PyShareConfig) -> int:
    mgr = ProjectManager(config)
    cwd = Path.cwd().resolve()
    name = args.name or cwd.name
    rec = mgr.create_project(
        name,
        project_dir=cwd,
        python=args.python,
        init_existing=True,
    )
    print(f"Initialized project '{rec.name}' in {rec.project_dir}")
    print(f"  Environment : {rec.env_path}")
    print(f"  Python      : {rec.python_version}")
    return 0


def _cmd_install(args: argparse.Namespace, config: PyShareConfig) -> int:
    mgr = ProjectManager(config)
    project = mgr.resolve_project(project_name=args.project)
    req_files = [Path(p) for p in (args.requirement or [])]

    result = mgr.install(
        project,
        specs=args.packages,
        requirements_files=req_files,
        locked=args.locked,
        find_links=args.find_links,
        no_index=args.no_index,
        index_url=args.index_url,
        extra_index_urls=args.extra_index_url,
        allow_sdist=args.allow_sdist,
        resolver=args.resolver,
        local_packages=args.local,
    )

    print(
        f"Resolved {result.total_packages} package(s) for '{result.project.name}' "
        f"({result.stored_count} stored centrally, {result.reused_count} reused from store):"
    )
    rows = [
        [
            act.name,
            act.version,
            act.tag_key,
            "direct" if act.is_direct else "transitive",
            act.store_action,
        ]
        for act in result.actions
    ]
    _print_table(["Package", "Version", "Tag", "Kind", "Store"], rows)
    if result.removed:
        print(
            "Unlinked superseded/removed packages: "
            + ", ".join(f"{n}=={v}" for n, v in result.removed)
        )
    return 0


def _cmd_uninstall(args: argparse.Namespace, config: PyShareConfig) -> int:
    mgr = ProjectManager(config)
    project = mgr.resolve_project(project_name=args.project)
    result = mgr.uninstall(
        project,
        package_names=args.packages,
        find_links=args.find_links,
        no_index=args.no_index,
        index_url=args.index_url,
        resolver=args.resolver,
    )
    if result.removed:
        print(
            f"Unlinked from '{result.project.name}': "
            + ", ".join(f"{n}=={v}" for n, v in result.removed)
        )
    print(f"Remaining packages: {result.total_packages}")
    return 0


def _cmd_list(args: argparse.Namespace, config: PyShareConfig) -> int:
    mgr = ProjectManager(config)
    project = mgr.resolve_project(project_name=args.project)
    pkgs = mgr.db.get_project_packages(project.id)

    if args.json:
        payload = {
            "project": project.name,
            "python_version": project.python_version,
            "env_path": project.env_path,
            "packages": [
                {
                    "name": p.store_package.name,
                    "version": p.store_package.version,
                    "tag": p.store_package.tag_key,
                    "direct": p.is_direct,
                    "spec": p.requested_spec,
                    "size_bytes": p.store_package.total_bytes,
                    "store_path": p.store_package.store_path,
                }
                for p in pkgs
            ],
        }
        print(json.dumps(payload, indent=2))
        return 0

    print(f"Project '{project.name}' (Python {project.python_version})")
    if not pkgs:
        print("No packages installed.")
        return 0

    rows = [
        [
            p.store_package.name,
            p.store_package.version,
            p.store_package.tag_key,
            "direct" if p.is_direct else "transitive",
            format_bytes(p.store_package.total_bytes),
        ]
        for p in pkgs
    ]
    _print_table(["Package", "Version", "Tag", "Kind", "Size"], rows)
    return 0


def _cmd_projects(args: argparse.Namespace, config: PyShareConfig) -> int:
    db = RegistryDB(config)
    projects = db.list_projects()
    if args.json:
        payload = [
            {
                "name": p.name,
                "project_dir": p.project_dir,
                "env_path": p.env_path,
                "python_version": p.python_version,
                "package_count": len(db.get_project_packages(p.id)),
            }
            for p in projects
        ]
        print(json.dumps(payload, indent=2))
        return 0

    if not projects:
        print("No projects registered.")
        return 0

    rows = [
        [
            p.name,
            p.python_version,
            str(len(db.get_project_packages(p.id))),
            p.project_dir,
        ]
        for p in projects
    ]
    _print_table(["Project", "Python", "Packages", "Directory"], rows)
    return 0


def _cmd_store(args: argparse.Namespace, config: PyShareConfig) -> int:
    db = RegistryDB(config)
    store_pkgs = db.list_store_packages()
    dependents_map = db.get_all_store_dependents()

    if args.json:
        payload = [
            {
                "name": sp.name,
                "version": sp.version,
                "tag": sp.tag_key,
                "size_bytes": sp.total_bytes,
                "file_count": sp.file_count,
                "dependents": dependents_map.get(sp.id, []),
                "store_path": sp.store_path,
            }
            for sp in store_pkgs
        ]
        print(json.dumps(payload, indent=2))
        return 0

    if not store_pkgs:
        print(f"Central store is empty ({config.store_dir}).")
        return 0

    print(f"Central store ({config.store_dir}):")
    rows = []
    for sp in store_pkgs:
        deps = dependents_map.get(sp.id, [])
        rows.append(
            [
                sp.name,
                sp.version,
                sp.tag_key,
                str(len(deps)),
                ", ".join(deps) if deps else "(unused)",
                format_bytes(sp.total_bytes),
            ]
        )
    _print_table(["Package", "Version", "Tag", "Refs", "Projects", "Size"], rows)
    return 0


def _cmd_stats(args: argparse.Namespace, config: PyShareConfig) -> int:
    db = RegistryDB(config)
    st = compute_storage_stats(config, db)

    if args.json:
        payload = {
            "projects": st.project_count,
            "store_packages": st.store_package_count,
            "shared_packages": st.shared_package_count,
            "unused_packages": st.unused_package_count,
            "physical_bytes": st.physical_bytes,
            "physical_disk_bytes": st.physical_disk_bytes,
            "virtual_bytes": st.virtual_bytes,
            "saved_bytes": st.saved_bytes,
            "savings_percent": round(st.savings_percent, 2),
            "reclaimable_bytes": st.reclaimable_bytes,
            "cache_bytes": st.cache_bytes,
            "packages": [
                {
                    "name": p.name,
                    "version": p.version,
                    "tag": p.tag_key,
                    "refs": p.ref_count,
                    "dependents": p.dependents,
                    "physical_bytes": p.physical_bytes,
                    "virtual_bytes": p.virtual_bytes,
                    "saved_bytes": p.saved_bytes,
                }
                for p in st.packages
            ],
        }
        print(json.dumps(payload, indent=2))
        return 0

    print("PyShare Storage Analyzer")
    print(f"  Home directory     : {config.home}")
    print(f"  Projects           : {st.project_count}")
    print(
        f"  Store packages     : {st.store_package_count} "
        f"({st.shared_package_count} shared, {st.unused_package_count} unused)"
    )
    print(f"  Physical store     : {format_bytes(st.physical_bytes)}")
    print(f"  Without PyShare    : {format_bytes(st.virtual_bytes)}")
    print(
        f"  Disk space saved   : {format_bytes(st.saved_bytes)} "
        f"({st.savings_percent:.1f}%)"
    )
    if st.reclaimable_bytes > 0:
        print(
            f"  Reclaimable (gc)   : {format_bytes(st.reclaimable_bytes)}"
        )
    print(f"  Metadata/tmp cache : {format_bytes(st.cache_bytes)}")

    shared = [p for p in st.packages if p.saved_bytes > 0]
    if shared:
        print("\nShared package savings:")
        rows = [
            [
                p.name,
                p.version,
                str(p.ref_count),
                format_bytes(p.physical_bytes),
                format_bytes(p.virtual_bytes),
                format_bytes(p.saved_bytes),
            ]
            for p in sorted(shared, key=lambda x: x.saved_bytes, reverse=True)
        ]
        _print_table(
            ["Package", "Version", "Projects", "Physical", "Virtual", "Saved"], rows
        )
    return 0


def _cmd_check(args: argparse.Namespace, config: PyShareConfig) -> int:
    db = RegistryDB(config)
    report = check_integrity(
        config, db, project_name=args.project, repair=args.repair
    )

    if args.json:
        payload = {
            "ok": report.ok,
            "checked_store_packages": report.checked_store_packages,
            "checked_projects": report.checked_projects,
            "repaired_count": report.repaired_count,
            "issues": [
                {
                    "scope": i.scope,
                    "target": i.target,
                    "kind": i.kind,
                    "detail": i.detail,
                    "repairable": i.repairable,
                }
                for i in report.issues
            ],
        }
        print(json.dumps(payload, indent=2))
        return 0 if report.ok else 1

    print(
        f"Checked {report.checked_store_packages} store package(s) and "
        f"{report.checked_projects} project(s)."
    )
    if args.repair and report.repaired_count > 0:
        print(f"Repaired {report.repaired_count} project package link(s).")
    if report.ok:
        print("Integrity check passed: no issues found.")
        return 0

    print(f"Found {len(report.issues)} integrity issue(s):")
    for issue in report.issues:
        print(f"  [{issue.scope}:{issue.kind}] {issue.target}: {issue.detail}")
    return 1


def _cmd_gc(args: argparse.Namespace, config: PyShareConfig) -> int:
    db = RegistryDB(config)
    report = run_gc(
        config, db, dry_run=args.dry_run, include_cache=args.cache
    )

    if args.json:
        payload = {
            "dry_run": report.dry_run,
            "removed_packages": [
                {
                    "name": p.name,
                    "version": p.version,
                    "tag": p.tag_key,
                    "bytes": p.total_bytes,
                }
                for p in report.removed_packages
            ],
            "orphaned_dirs": list(report.orphaned_dirs),
            "reclaimed_store_bytes": report.reclaimed_store_bytes,
            "reclaimed_cache_bytes": report.reclaimed_cache_bytes,
            "total_reclaimed_bytes": report.total_reclaimed_bytes,
            "errors": list(report.errors),
        }
        print(json.dumps(payload, indent=2))
        return 1 if report.errors else 0

    prefix = "[dry-run] Would remove" if report.dry_run else "Removed"
    if (
        not report.removed_packages
        and not report.orphaned_dirs
        and report.reclaimed_cache_bytes == 0
        and not report.errors
    ):
        print("Nothing to clean: all store packages are currently in use.")
        return 0

    if report.removed_packages:
        print(f"{prefix} {len(report.removed_packages)} unused store package(s):")
        for pkg in report.removed_packages:
            print(
                f"  - {pkg.name}=={pkg.version} ({pkg.tag_key}) "
                f"[{format_bytes(pkg.total_bytes)}]"
            )
    if report.orphaned_dirs:
        print(f"{prefix} {len(report.orphaned_dirs)} orphaned store directory(ies):")
        for od in report.orphaned_dirs:
            print(f"  - {od}")
    if report.reclaimed_cache_bytes > 0:
        print(
            f"{prefix} {report.removed_cache_files} cache item(s) "
            f"[{format_bytes(report.reclaimed_cache_bytes)}]"
        )
    print(f"Total reclaimed: {format_bytes(report.total_reclaimed_bytes)}")
    for err in report.errors:
        print(f"Warning: {err}", file=sys.stderr)
    return 1 if report.errors else 0


def _cmd_recover(args: argparse.Namespace, config: PyShareConfig) -> int:
    db = RegistryDB(config)
    report = recover_pending_transactions(config, db, force=args.force)

    if args.json:
        print(
            json.dumps(
                {
                    "ok": report.ok,
                    "stale_locks_cleared": report.stale_locks_cleared,
                    "actions": [
                        {
                            "tx_id": a.tx_id,
                            "kind": a.kind,
                            "outcome": a.outcome,
                            "detail": a.detail,
                        }
                        for a in report.actions
                    ],
                    "errors": report.errors,
                },
                indent=2,
            )
        )
        return 0 if report.ok else 1

    if not report.actions and not report.stale_locks_cleared and not report.errors:
        print("No interrupted transactions or stale locks found.")
        return 0

    if report.stale_locks_cleared:
        print(f"Cleared stale lock(s): {', '.join(report.stale_locks_cleared)}")
    for act in report.actions:
        print(f"[{act.outcome}] {act.tx_id} ({act.kind}): {act.detail}")
    for err in report.errors:
        print(f"Recovery error: {err}", file=sys.stderr)
    return 0 if report.ok else 1


def _cmd_remove(args: argparse.Namespace, config: PyShareConfig) -> int:
    mgr = ProjectManager(config)
    project, unused_count = mgr.remove_project(
        args.name, delete_dir=args.delete_dir
    )
    print(f"Removed project '{project.name}' and its environment ({project.env_path}).")
    if args.delete_dir:
        print(f"Deleted project directory: {project.project_dir}")
    if unused_count > 0:
        print(
            f"{unused_count} central store package(s) are now unused. Run `pyshare gc` to reclaim space."
        )
    return 0


def _cmd_relocate(args: argparse.Namespace, config: PyShareConfig) -> int:
    mgr = ProjectManager(config)
    updated = mgr.relocate_project(args.name, Path(args.dir))
    print(f"Relocated project '{updated.name}' -> {updated.project_dir}")
    return 0


def _resolve_target_project(mgr: ProjectManager, args: argparse.Namespace):
    explicit = getattr(args, "project_pos", None) or getattr(args, "project", None)
    return mgr.resolve_project(project_name=explicit)


def _cmd_resolve(args: argparse.Namespace, config: PyShareConfig) -> int:
    mgr = ProjectManager(config)
    project = _resolve_target_project(mgr, args)
    plan = mgr.plan_resolution(
        project,
        find_links=args.find_links,
        no_index=args.no_index,
        index_url=args.index_url,
        extra_index_urls=args.extra_index_url,
        resolver=args.resolver,
        allow_prereleases=args.pre,
    )
    if args.json:
        print(
            json.dumps(
                {
                    "project": plan.project_name,
                    "python_version": plan.target_env.python_version,
                    "total_packages": len(plan.packages),
                    "reused_from_store": len(plan.reused_from_store),
                    "to_acquire": len(plan.to_acquire),
                    "packages": [
                        {
                            "name": p.name,
                            "version": p.version,
                            "tag_key": p.tag_key,
                            "wheel_sha256": p.wheel_sha256,
                            "source": p.source,
                            "direct": plan.graph.nodes[p.name].direct
                            if p.name in plan.graph.nodes
                            else False,
                            "extras": list(plan.active_extras.get(p.name, ())),
                        }
                        for p in plan.packages
                    ],
                },
                indent=2,
            )
        )
        return 0

    print(
        f"Resolved {len(plan.packages)} package(s) for '{plan.project_name}' "
        f"(Python {plan.target_env.python_version}): "
        f"{len(plan.reused_from_store)} in central store, {len(plan.to_acquire)} to acquire"
    )
    rows = [
        [
            p.name,
            p.version,
            p.tag_key,
            "direct"
            if (p.name in plan.graph.nodes and plan.graph.nodes[p.name].direct)
            else "transitive",
            p.source,
        ]
        for p in plan.packages
    ]
    _print_table(["Package", "Version", "Tag", "Kind", "Source"], rows)
    return 0


def _cmd_conflicts(args: argparse.Namespace, config: PyShareConfig) -> int:
    mgr = ProjectManager(config)
    project = _resolve_target_project(mgr, args)
    conflicts = mgr.inspect_conflicts(
        project,
        find_links=args.find_links,
        no_index=args.no_index,
        index_url=args.index_url,
        extra_index_urls=args.extra_index_url,
        resolver=args.resolver,
        allow_prereleases=args.pre,
    )
    if args.json:
        print(
            json.dumps(
                {
                    "project": project.name,
                    "ok": len(conflicts) == 0,
                    "conflicts": [
                        {
                            "package": c.package,
                            "reason_kind": c.reason_kind,
                            "chains": list(c.chains),
                            "message": c.message,
                        }
                        for c in conflicts
                    ],
                },
                indent=2,
            )
        )
        return 0 if not conflicts else 1

    if not conflicts:
        print(f"No dependency conflicts detected for '{project.name}'.")
        return 0

    print(f"Detected {len(conflicts)} conflict(s) for '{project.name}':")
    for c in conflicts:
        print(f"\n[{c.reason_kind}] {c.package}:\n{c.message}")
    return 1


def _cmd_graph(args: argparse.Namespace, config: PyShareConfig) -> int:
    mgr = ProjectManager(config)
    project = _resolve_target_project(mgr, args)
    graph = mgr.build_project_graph(
        project,
        from_resolved=args.resolved,
        find_links=args.find_links,
        no_index=args.no_index,
        resolver=args.resolver,
    )
    if args.json:
        payload = graph.to_dict()
        payload["shared_with_projects"] = graph.shared_with_other_projects(mgr.db)
        print(json.dumps(payload, indent=2))
        return 0

    print(graph.format_tree())
    cycles = graph.detect_cycles()
    if cycles:
        print("\nDetected cycles:")
        for cyc in cycles:
            print("  - " + " -> ".join(cyc))
    return 0


def _cmd_why(args: argparse.Namespace, config: PyShareConfig) -> int:
    mgr = ProjectManager(config)
    if args.package is not None:
        proj_name = args.project or args.target
        pkg_name = args.package
    else:
        proj_name = args.project
        pkg_name = args.target

    project = mgr.resolve_project(project_name=proj_name)
    chains = mgr.explain_package_why(
        project,
        pkg_name,
        from_resolved=args.resolved,
        find_links=args.find_links,
        no_index=args.no_index,
        resolver=args.resolver,
    )
    if args.json:
        print(
            json.dumps(
                {
                    "project": project.name,
                    "package": pkg_name,
                    "required": len(chains) > 0,
                    "chains": chains,
                },
                indent=2,
            )
        )
        return 0 if chains else 1

    if not chains:
        print(f"Package '{pkg_name}' is not required by '{project.name}'.")
        return 1

    print(f"Why '{pkg_name}' is required by '{project.name}':")
    for chain in chains:
        print("  " + " -> ".join(chain))
    return 0


def _cmd_lock(args: argparse.Namespace, config: PyShareConfig) -> int:
    mgr = ProjectManager(config)
    project = _resolve_target_project(mgr, args)

    if args.migrate:
        if args.check:
            print("Cannot combine --check and --migrate.", file=sys.stderr)
            return 2
        migrated, payload = mgr.migrate_project_lockfile(project)
        if args.json:
            print(
                json.dumps(
                    {
                        "project": project.name,
                        "migrated": migrated,
                        "schema_version": payload.get("schema_version"),
                        "lock_sha256": payload.get("lock_sha256"),
                        "packages": len(payload.get("packages", [])),
                    },
                    indent=2,
                )
            )
            return 0
        if migrated:
            print(
                f"Migrated lockfile for '{project.name}' to v2 "
                f"({len(payload['packages'])} pkg(s), sha256={payload['lock_sha256'][:12]})."
            )
        else:
            print(
                f"Lockfile for '{project.name}' is already v2 "
                f"({len(payload['packages'])} pkg(s), sha256={payload['lock_sha256'][:12]})."
            )
        return 0

    if args.check:
        status = mgr.check_lockfile_status(
            project,
            find_links=args.find_links,
            no_index=args.no_index,
            index_url=args.index_url,
            extra_index_urls=args.extra_index_url,
            resolver=args.resolver,
            allow_prereleases=args.pre,
            strict_v2=args.require_v2,
        )
        if args.json:
            print(
                json.dumps(
                    {
                        "project": project.name,
                        "check": True,
                        "ok": status.ok,
                        "schema_version": status.schema_version,
                        "diffs": status.diffs,
                        "warnings": list(status.warnings),
                        "lock_sha256": status.expected_v2_payload.get("lock_sha256")
                        if status.schema_version == 2
                        else None,
                        "packages": status.package_count,
                    },
                    indent=2,
                )
            )
            return 0 if status.ok else 1

        if status.ok:
            print(
                f"Lockfile for '{project.name}' is up to date "
                f"(schema v{status.schema_version}, {status.package_count} pkg(s))."
            )
            for warn in status.warnings:
                print(f"  warning: {warn}")
            return 0
        print(f"Lockfile for '{project.name}' is out of date or invalid:")
        for d in status.diffs:
            print(f"  - {d}")
        return 1

    ok, diffs, payload = mgr.generate_or_check_lockfile(
        project,
        check_only=False,
        find_links=args.find_links,
        no_index=args.no_index,
        index_url=args.index_url,
        extra_index_urls=args.extra_index_url,
        resolver=args.resolver,
        allow_prereleases=args.pre,
    )
    if args.json:
        print(
            json.dumps(
                {
                    "project": project.name,
                    "check": False,
                    "ok": ok,
                    "diffs": diffs,
                    "schema_version": payload.get("schema_version"),
                    "lock_sha256": payload.get("lock_sha256"),
                    "packages": len(payload.get("packages", [])),
                },
                indent=2,
            )
        )
        return 0 if ok else 1

    print(
        f"Updated deterministic lockfile for '{project.name}' "
        f"({len(payload['packages'])} pkg(s), sha256={payload['lock_sha256'][:12]})."
    )
    return 0


def _cmd_python_list(args: argparse.Namespace, config: PyShareConfig) -> int:
    db = RegistryDB(config)
    pmgr = PythonManager(config, db)
    interps, stale = pmgr.list_interpreters(refresh=args.refresh)
    if args.json:
        print(
            json.dumps(
                {
                    "interpreters": [
                        {
                            "version": i.version,
                            "major_minor": i.major_minor,
                            "implementation": i.implementation,
                            "architecture": i.architecture,
                            "soabi": i.soabi,
                            "platform_tag": i.platform_tag,
                            "source": i.source,
                            "canonical_path": i.canonical_path,
                            "executable_path": i.executable_path,
                        }
                        for i in interps
                    ],
                    "stale_removed": stale,
                },
                indent=2,
            )
        )
        return 0

    if not interps:
        print("No compatible Python (>=3.10) interpreters found.")
        return 0
    rows = [
        [i.version, i.implementation, i.architecture, i.soabi, i.source, i.canonical_path]
        for i in interps
    ]
    _print_table(["Version", "Impl", "Arch", "SOABI", "Source", "Canonical Path"], rows)
    if stale:
        print(f"Pruned {len(stale)} stale interpreter entry(ies).")
    return 0


def _cmd_python_discover(args: argparse.Namespace, config: PyShareConfig) -> int:
    db = RegistryDB(config)
    pmgr = PythonManager(config, db)
    interps = pmgr.discover_interpreters(persist=True)
    if args.json:
        print(
            json.dumps(
                {
                    "discovered": len(interps),
                    "interpreters": [
                        {
                            "version": i.version,
                            "implementation": i.implementation,
                            "architecture": i.architecture,
                            "soabi": i.soabi,
                            "platform_tag": i.platform_tag,
                            "source": i.source,
                            "canonical_path": i.canonical_path,
                        }
                        for i in interps
                    ],
                },
                indent=2,
            )
        )
        return 0
    print(f"Discovered and verified {len(interps)} Python interpreter(s):")
    rows = [
        [i.version, i.implementation, i.architecture, i.soabi, i.source, i.canonical_path]
        for i in interps
    ]
    _print_table(["Version", "Impl", "Arch", "SOABI", "Source", "Canonical Path"], rows)
    return 0


def _cmd_python_inspect(args: argparse.Namespace, config: PyShareConfig) -> int:
    db = RegistryDB(config)
    pmgr = PythonManager(config, db)
    interp = pmgr.inspect_interpreter(args.path, register=args.register)
    if args.json:
        print(
            json.dumps(
                {
                    "version": interp.version,
                    "major_minor": interp.major_minor,
                    "implementation": interp.implementation,
                    "architecture": interp.architecture,
                    "soabi": interp.soabi,
                    "platform_tag": interp.platform_tag,
                    "source": interp.source,
                    "canonical_path": interp.canonical_path,
                    "executable_path": interp.executable_path,
                    "top_abi_tags": list(interp.abi_tags[:10]),
                },
                indent=2,
            )
        )
        return 0
    print(f"Python {interp.version} ({interp.implementation})")
    print(f"  Canonical path : {interp.canonical_path}")
    print(f"  Architecture   : {interp.architecture}")
    print(f"  SOABI          : {interp.soabi or '(none)'}")
    print(f"  Platform       : {interp.platform_tag}")
    print(f"  Top ABI tag    : {interp.abi_tags[0] if interp.abi_tags else '(none)'}")
    return 0


def _cmd_python_show(args: argparse.Namespace, config: PyShareConfig) -> int:
    mgr = ProjectManager(config)
    project = _resolve_target_project(mgr, args)
    project_dir = Path(project.project_dir)
    pv_file = find_python_version_file(project_dir if project_dir.is_dir() else None)
    pin_spec = read_python_version_file(pv_file) if pv_file is not None else None
    links = mgr.db.get_project_packages(project.id)
    native_count = sum(1 for pp in links if "none-any" not in pp.store_package.tag_key)
    try:
        resolved_base = str(Path(project.python_executable).resolve())
    except OSError:
        resolved_base = project.python_executable

    if args.json:
        print(
            json.dumps(
                {
                    "project": project.name,
                    "python_version": project.python_version,
                    "python_executable": project.python_executable,
                    "resolved_base_executable": resolved_base,
                    "env_path": project.env_path,
                    "pinned_version_file": str(pv_file) if pv_file else None,
                    "pinned_spec": pin_spec,
                    "installed_packages": len(links),
                    "native_abi_packages": native_count,
                    "top_abi_tags": list(project.abi_tags[:5]),
                },
                indent=2,
            )
        )
        return 0
    print(f"Project        : {project.name}")
    print(f"Python version : {project.python_version}")
    print(f"Venv Python    : {project.python_executable}")
    print(f"Base Python    : {resolved_base}")
    print(f".python-version: {pin_spec} ({pv_file})" if pin_spec else ".python-version: (none)")
    print(f"Packages       : {len(links)} total ({native_count} native ABI)")
    return 0


def _cmd_python_pin(args: argparse.Namespace, config: PyShareConfig) -> int:
    mgr = ProjectManager(config)
    if args.spec is not None:
        proj_name = args.project or args.target
        spec = args.spec
    else:
        proj_name = args.project
        spec = args.target
    project = mgr.resolve_project(project_name=proj_name)
    interp, pin_path = mgr.pin_project_python(project, spec)
    if args.json:
        print(
            json.dumps(
                {
                    "project": project.name,
                    "pin_file": str(pin_path),
                    "spec": spec,
                    "resolved_version": interp.version,
                    "canonical_path": interp.canonical_path,
                },
                indent=2,
            )
        )
        return 0
    print(
        f"Pinned '{project.name}' to Python {interp.version} ({interp.canonical_path}) in {pin_path}"
    )
    return 0


def _cmd_python_switch(args: argparse.Namespace, config: PyShareConfig) -> int:
    mgr = ProjectManager(config)
    if args.spec is not None:
        proj_name = args.project or args.target
        spec = args.spec
    else:
        proj_name = args.project
        spec = args.target
    project = mgr.resolve_project(project_name=proj_name)
    res = mgr.switch_project_python(project, spec, pin=args.pin)
    if args.json:
        print(
            json.dumps(
                {
                    "project": res.project.name,
                    "switched": res.switched,
                    "previous_version": res.previous_version,
                    "new_version": res.new_interpreter.version,
                    "canonical_path": res.new_interpreter.canonical_path,
                    "relinked_packages": res.relinked_packages,
                    "retargeted_store_entries": res.retargeted_store_entries,
                },
                indent=2,
            )
        )
        return 0
    if not res.switched:
        print(
            f"Project '{res.project.name}' already uses Python {res.new_interpreter.version} ({res.new_interpreter.canonical_path})."
        )
        return 0
    print(
        f"Switched '{res.project.name}' from Python {res.previous_version} -> {res.new_interpreter.version} "
        f"({res.relinked_packages} pkg(s) verified & relinked, {res.retargeted_store_entries} ABI-retargeted)."
    )
    return 0


def _cmd_run(args: argparse.Namespace, config: PyShareConfig) -> int:
    mgr = ProjectManager(config)
    project = mgr.resolve_project(project_name=args.project)
    cmd = list(args.cmd)
    if cmd and cmd[0] == "--":
        cmd = cmd[1:]
    if not cmd:
        print("No command provided to run.", file=sys.stderr)
        return 2

    env = os.environ.copy()
    bin_dir = str(Path(project.env_path) / "bin")
    env["VIRTUAL_ENV"] = project.env_path
    env["PATH"] = f"{bin_dir}:{env.get('PATH', '')}"
    env.pop("PYTHONHOME", None)

    proc = subprocess.run(cmd, env=env, check=False)
    return proc.returncode


def _cmd_env(args: argparse.Namespace, config: PyShareConfig) -> int:
    mgr = ProjectManager(config)
    project = mgr.resolve_project(project_name=args.project)
    print(f"Project     : {project.name}")
    print(f"Project dir : {project.project_dir}")
    print(f"Environment : {project.env_path}")
    print(f"Python      : {project.python_executable} ({project.python_version})")
    print(f"Activate    : source {project.env_path}/bin/activate")
    return 0


def _cmd_scan(args: argparse.Namespace, config: PyShareConfig) -> int:
    root = Path(args.root).expanduser() if args.root else Path.home()
    venvs = scan_venvs(root, include_tools=args.include_tools, config=config)

    if args.json:
        payload = [
            {
                "venv_path": str(v.venv_path),
                "project_dir": str(v.project_dir),
                "python_minor": v.python_minor,
                "dist_count": v.dist_count,
                "total_bytes": v.total_bytes,
            }
            for v in venvs
        ]
        print(json.dumps(payload, indent=2))
        return 0

    if not venvs:
        print(f"No virtual environments found under {root}.")
        return 0

    total_bytes = sum(v.total_bytes for v in venvs)
    print(f"Discovered {len(venvs)} virtual environment(s) under {root} ({format_bytes(total_bytes)} total):")
    rows = [
        [
            v.project_dir.name,
            v.python_minor,
            str(v.dist_count),
            format_bytes(v.total_bytes),
            str(v.venv_path),
        ]
        for v in venvs
    ]
    _print_table(["Project", "Python", "Packages", "Size", "Venv Path"], rows)
    return 0


def _cmd_migrate(args: argparse.Namespace, config: PyShareConfig) -> int:
    if args.scan:
        root = Path(args.target).expanduser() if args.target else Path.home()
        targets = [
            v.venv_path
            for v in scan_venvs(root, include_tools=args.include_tools, config=config)
        ]
    else:
        if not args.target:
            print("Provide a venv path or pass --scan to migrate all discovered venvs.", file=sys.stderr)
            return 2
        targets = [Path(args.target).expanduser()]

    if not targets:
        print("No virtual environments found to migrate.")
        return 0

    if args.dry_run:
        print(f"[dry-run] Would migrate {len(targets)} virtual environment(s):")
        for t in targets:
            print(f"  - {t} (delete_old={args.delete_old})")
        return 0

    results = []
    errors = []
    for venv_path in targets:
        try:
            res = migrate_venv(
                config,
                venv_path,
                project_name=args.name if not args.scan else None,
                python=args.python,
                delete_old=args.delete_old,
            )
            results.append(res)
            status = "deleted old venv" if res.deleted_old else "kept old venv"
            print(
                f"Migrated '{res.project.name}' ({res.adopted_packages} pkgs: "
                f"{res.stored_count} stored, {res.reused_count} reused; "
                f"source {format_bytes(res.source_bytes)}; {status})"
            )
            for warn in res.warnings:
                print(f"  warning: {warn}")
        except Exception as exc:
            errors.append((venv_path, str(exc)))
            print(f"Failed migrating {venv_path}: {exc}", file=sys.stderr)

    if args.json:
        print(
            json.dumps(
                {
                    "migrated": len(results),
                    "failed": len(errors),
                    "projects": [
                        {
                            "name": r.project.name,
                            "source_venv": str(r.source_venv),
                            "env_path": r.project.env_path,
                            "adopted_packages": r.adopted_packages,
                            "stored_count": r.stored_count,
                            "reused_count": r.reused_count,
                            "deleted_old": r.deleted_old,
                        }
                        for r in results
                    ],
                },
                indent=2,
            )
        )
    return 1 if errors else 0


def parse_config_settings(items: Sequence[str] | None) -> dict[str, str | list[str]] | None:
    """Parse repeatable PEP 517 `-C/--config-setting KEY=VALUE` CLI flags."""
    if not items:
        return None
    settings: dict[str, str | list[str]] = {}
    for raw in items:
        if "=" not in raw:
            raise ConfigError(
                f"Invalid --config-setting {raw!r}; expected KEY=VALUE format."
            )
        key, value = raw.split("=", 1)
        if not key or not key.strip() or key != key.strip():
            raise ConfigError(
                f"Invalid key in --config-setting {raw!r}; key must be a non-empty identifier."
            )
        existing = settings.get(key)
        if existing is None:
            settings[key] = value
        elif isinstance(existing, list):
            existing.append(value)
        else:
            settings[key] = [existing, value]
    return settings


def _resolve_build_target(
    args: argparse.Namespace,
    config: PyShareConfig,
    source_path: Path,
) -> tuple[Path | None, EnvInfo | None]:
    """Resolve target interpreter using precedence: --python > --project > local config > active Python."""
    if args.python and args.project:
        raise ConfigError("Cannot specify both '--python' and '-p/--project'.")
    if args.no_index and (args.index_url or args.extra_index_url):
        raise ConfigError(
            "Cannot combine '--no-index' with '--index-url' or '--extra-index-url'."
        )

    if args.python:
        pm = PythonManager(config, RegistryDB(config))
        interp = pm.resolve_interpreter_spec(args.python, register=False)
        return Path(interp.canonical_path), None

    if args.project:
        mgr = ProjectManager(config)
        project = mgr.resolve_project(project_name=args.project)
        return None, inspect_python_env(Path(project.env_path))

    search_dir = source_path if source_path.is_dir() else source_path.parent
    pv_file = find_python_version_file(search_dir)
    if pv_file is not None:
        spec = read_python_version_file(pv_file)
        pm = PythonManager(config, RegistryDB(config))
        interp = pm.resolve_interpreter_spec(spec, register=False)
        return Path(interp.canonical_path), None

    mgr = ProjectManager(config)
    try:
        project = mgr.resolve_project(cwd=search_dir)
        return None, inspect_python_env(Path(project.env_path))
    except ProjectNotFoundError:
        pass

    return None, None


def _build_result_to_dict(res: BuildResult) -> dict[str, object]:
    return {
        "kind": res.artifact_kind,
        "filename": res.artifact_filename,
        "path": str(res.artifact_path),
        "sha256": res.artifact_sha256,
        "isolated": res.isolated,
        "build_backend": res.build_system.build_backend,
        "build_requires": list(res.build_system.requires),
        "dynamic_requires": list(res.dynamic_requires),
        "build_deps": [f"{d.name}=={d.version}" for d in res.build_deps],
        "reused_build_deps": list(res.reused_build_deps),
        "stored_build_deps": list(res.stored_build_deps),
        "config_settings": res.config_settings,
    }


def _cmd_build(args: argparse.Namespace, config: PyShareConfig) -> int:
    if getattr(args, "no_cache", False):
        print(
            "Note: --no-cache is deprecated and has no effect; "
            "PyShare does not maintain a persistent build cache.",
            file=sys.stderr,
        )

    source_path = Path(args.source or ".").expanduser().resolve()
    config_settings = parse_config_settings(args.config_setting)
    target_python, target_env_info = _resolve_build_target(args, config, source_path)

    want_sdist = bool(args.sdist)
    want_wheel = bool(args.wheel or not args.sdist)

    out_dir = Path(args.out_dir).expanduser().resolve() if args.out_dir else None
    engine = BuildEngine(config)
    results: list[BuildResult] = []

    if want_sdist:
        sdist_res = engine.build(
            source_path,
            out_dir=out_dir,
            target_env_info=target_env_info,
            target_python=target_python,
            artifact_kind="sdist",
            isolated=not args.no_isolation,
            config_settings=config_settings,
            find_links=args.find_links,
            no_index=args.no_index,
            index_url=args.index_url,
            extra_index_urls=args.extra_index_url,
            resolver=args.resolver,
        )
        results.append(sdist_res)

    if want_wheel:
        wheel_source = results[0].artifact_path if (want_sdist and results) else source_path
        wheel_out = (
            out_dir
            if out_dir is not None
            else (source_path.parent if source_path.is_file() else source_path) / "dist"
        )
        wheel_res = engine.build(
            wheel_source,
            out_dir=wheel_out,
            target_env_info=target_env_info,
            target_python=target_python,
            artifact_kind="wheel",
            isolated=not args.no_isolation,
            config_settings=config_settings,
            find_links=args.find_links,
            no_index=args.no_index,
            index_url=args.index_url,
            extra_index_urls=args.extra_index_url,
            resolver=args.resolver,
        )
        results.append(wheel_res)

    if args.json:
        print(
            json.dumps(
                {
                    "ok": True,
                    "source": str(source_path),
                    "isolated": not args.no_isolation,
                    "artifacts": [_build_result_to_dict(r) for r in results],
                },
                indent=2,
            )
        )
        return 0

    for res in results:
        if args.verbose:
            if res.stdout:
                print(res.stdout, end="" if res.stdout.endswith("\n") else "\n")
            if res.stderr:
                print(
                    res.stderr,
                    end="" if res.stderr.endswith("\n") else "\n",
                    file=sys.stderr,
                )
        mode_note = "isolated" if res.isolated else "no-isolation"
        print(
            f"Built {res.artifact_kind}: {res.artifact_path} "
            f"[{mode_note}, sha256={res.artifact_sha256[:12]}]"
        )
    return 0


def build_parser() -> argparse.ArgumentParser:
    parser = argparse.ArgumentParser(
        prog="pyshare",
        description="PyShare: Centralized Python package storage manager.",
    )
    parser.add_argument(
        "--home",
        help="Override PyShare home directory (default: $PYSHARE_HOME or ~/.pyshare)",
    )
    parser.add_argument(
        "--version",
        action="version",
        version=f"%(prog)s {__version__}",
    )

    sub = parser.add_subparsers(dest="command", required=True)

    # create
    p_create = sub.add_parser("create", help="Create a new isolated PyShare project")
    p_create.add_argument("name", help="Project name")
    p_create.add_argument("--dir", help="Project directory (defaults to ./<name>)")
    p_create.add_argument("--python", help="Base Python interpreter path or command")
    p_create.set_defaults(func=_cmd_create)

    # init
    p_init = sub.add_parser("init", help="Initialize current directory as a PyShare project")
    p_init.add_argument("name", nargs="?", help="Project name (defaults to directory name)")
    p_init.add_argument("--python", help="Base Python interpreter path or command")
    p_init.set_defaults(func=_cmd_init)

    # install
    p_inst = sub.add_parser("install", help="Resolve and link packages into a project")
    p_inst.add_argument("packages", nargs="*", help="Package requirements (e.g. requests==2.32.4)")
    p_inst.add_argument("-r", "--requirement", action="append", help="Install from requirements file")
    p_inst.add_argument("-p", "--project", help="Target project name (defaults to nearest pyshare.json)")
    p_inst.add_argument("--locked", action="store_true", help="Install exact versions from pyshare.lock")
    p_inst.add_argument("-f", "--find-links", action="append", help="Local directory or URL to look for wheels")
    p_inst.add_argument("--no-index", action="store_true", help="Ignore PyPI index (use --find-links only)")
    p_inst.add_argument("-i", "--index-url", help="Base URL of Python Package Index")
    p_inst.add_argument("--extra-index-url", action="append", help="Extra package index URL")
    p_inst.add_argument("--allow-sdist", action="store_true", help="Allow building wheels from source distributions")
    p_inst.add_argument(
        "--local",
        action="append",
        help="Install named package as a project-local writable copy instead of shared symlinks",
    )
    p_inst.add_argument(
        "--resolver",
        choices=("pip", "uv", "native", "auto"),
        default=os.environ.get("PYSHARE_RESOLVER", "pip"),
        help="Dependency resolver backend (default: pip)",
    )
    p_inst.set_defaults(func=_cmd_install)

    # uninstall
    p_uninst = sub.add_parser("uninstall", help="Remove packages from a project")
    p_uninst.add_argument("packages", nargs="+", help="Package name(s) to remove")
    p_uninst.add_argument("-p", "--project", help="Target project name")
    p_uninst.add_argument("-f", "--find-links", action="append", help="Local wheel directory")
    p_uninst.add_argument("--no-index", action="store_true", help="Ignore PyPI index")
    p_uninst.add_argument("-i", "--index-url", help="Base URL of Python Package Index")
    p_uninst.add_argument(
        "--resolver",
        choices=("pip", "uv", "native", "auto"),
        default=os.environ.get("PYSHARE_RESOLVER", "pip"),
    )
    p_uninst.set_defaults(func=_cmd_uninstall)

    # list
    p_list = sub.add_parser("list", help="Show installed packages in a project")
    p_list.add_argument("-p", "--project", help="Target project name")
    p_list.add_argument("--json", action="store_true", help="Output JSON")
    p_list.set_defaults(func=_cmd_list)

    # projects
    p_projs = sub.add_parser("projects", help="List all registered projects")
    p_projs.add_argument("--json", action="store_true", help="Output JSON")
    p_projs.set_defaults(func=_cmd_projects)

    # store
    p_store = sub.add_parser("store", help="Show packages in central storage")
    p_store.add_argument("--json", action="store_true", help="Output JSON")
    p_store.set_defaults(func=_cmd_store)

    # stats
    p_stats = sub.add_parser("stats", help="Show storage usage and disk savings")
    p_stats.add_argument("--json", action="store_true", help="Output JSON")
    p_stats.set_defaults(func=_cmd_stats)

    # check
    p_check = sub.add_parser("check", help="Verify store integrity and project symlinks")
    p_check.add_argument("-p", "--project", help="Check only a specific project")
    p_check.add_argument("--repair", action="store_true", help="Repair broken symlinks or permissions")
    p_check.add_argument("--json", action="store_true", help="Output JSON")
    p_check.set_defaults(func=_cmd_check)

    # gc
    p_gc = sub.add_parser("gc", help="Remove unused packages from central storage")
    p_gc.add_argument("--dry-run", action="store_true", help="Show what would be removed without deleting")
    p_gc.add_argument("--cache", action="store_true", help="Also clear metadata cache")
    p_gc.add_argument("--json", action="store_true", help="Output JSON")
    p_gc.set_defaults(func=_cmd_gc)

    # recover
    p_rec = sub.add_parser("recover", help="Recover interrupted transactions and stale locks")
    p_rec.add_argument("--force", action="store_true", help="Force recovery even if PID check matches")
    p_rec.add_argument("--json", action="store_true", help="Output JSON")
    p_rec.set_defaults(func=_cmd_recover)

    # remove
    p_rem = sub.add_parser("remove", help="Remove a project and its isolated environment")
    p_rem.add_argument("name", help="Project name to remove")
    p_rem.add_argument("--delete-dir", action="store_true", help="Also delete the project directory")
    p_rem.set_defaults(func=_cmd_remove)

    # relocate
    p_rel = sub.add_parser("relocate", help="Update registered directory for a moved project")
    p_rel.add_argument("name", help="Registered project name")
    p_rel.add_argument("dir", help="New project directory containing pyshare.json")
    p_rel.set_defaults(func=_cmd_relocate)

    # run
    p_run = sub.add_parser("run", help="Run a command inside a project's virtual environment")
    p_run.add_argument("-p", "--project", help="Target project name")
    p_run.add_argument("cmd", nargs=argparse.REMAINDER, help="Command and arguments to execute")
    p_run.set_defaults(func=_cmd_run)

    # env
    p_env = sub.add_parser("env", help="Show environment paths and activation command")
    p_env.add_argument("-p", "--project", help="Target project name")
    p_env.set_defaults(func=_cmd_env)

    # scan
    p_scan = sub.add_parser("scan", help="Scan directory tree for existing virtual environments")
    p_scan.add_argument("root", nargs="?", help="Directory to scan (defaults to ~)")
    p_scan.add_argument("--include-tools", action="store_true", help="Include ~/.local and ~/.hf-cli tool venvs")
    p_scan.add_argument("--json", action="store_true", help="Output JSON")
    p_scan.set_defaults(func=_cmd_scan)

    # migrate
    p_mig = sub.add_parser("migrate", help="Adopt existing venv(s) into PyShare central storage")
    p_mig.add_argument("target", nargs="?", help="Path to venv (or root dir when --scan is set)")
    p_mig.add_argument("--scan", action="store_true", help="Scan target (or ~) and migrate all discovered venvs")
    p_mig.add_argument("--name", help="Project name (for single-venv migration)")
    p_mig.add_argument("--python", help="Override target Python interpreter")
    p_mig.add_argument("--delete-old", action="store_true", help="Delete the old venv directory after verified migration")
    p_mig.add_argument("--include-tools", action="store_true", help="Include ~/.local and ~/.hf-cli tool venvs when scanning")
    p_mig.add_argument("--dry-run", action="store_true", help="Show discovered venvs without modifying anything")
    p_mig.add_argument("--json", action="store_true", help="Output JSON summary")
    p_mig.set_defaults(func=_cmd_migrate)

    def _add_resolution_flags(p: argparse.ArgumentParser) -> None:
        p.add_argument("-f", "--find-links", action="append", help="Local wheel directory")
        p.add_argument("--no-index", action="store_true", help="Ignore remote PyPI index")
        p.add_argument("-i", "--index-url", help="Base URL of Python Package Index")
        p.add_argument("--extra-index-url", action="append", help="Extra package index URL")
        p.add_argument(
            "--resolver",
            choices=("auto", "native", "pip", "uv"),
            default="auto",
            help="Resolver backend (default: auto)",
        )
        p.add_argument("--pre", action="store_true", help="Allow prerelease package versions")
        p.add_argument("--json", action="store_true", help="Output JSON")

    # resolve
    p_res = sub.add_parser("resolve", help="Resolve project dependencies read-only")
    p_res.add_argument("project_pos", nargs="?", metavar="project", help="Target project name")
    p_res.add_argument("-p", "--project", help="Target project name")
    _add_resolution_flags(p_res)
    p_res.set_defaults(func=_cmd_resolve)

    # conflicts
    p_conf = sub.add_parser("conflicts", help="Explain detected dependency conflicts read-only")
    p_conf.add_argument("project_pos", nargs="?", metavar="project", help="Target project name")
    p_conf.add_argument("-p", "--project", help="Target project name")
    _add_resolution_flags(p_conf)
    p_conf.set_defaults(func=_cmd_conflicts)

    # graph
    p_graph = sub.add_parser("graph", help="Display a project's dependency graph read-only")
    p_graph.add_argument("project_pos", nargs="?", metavar="project", help="Target project name")
    p_graph.add_argument("-p", "--project", help="Target project name")
    p_graph.add_argument("--resolved", action="store_true", help="Resolve manifest dependencies instead of reading installed links")
    p_graph.add_argument("-f", "--find-links", action="append", help="Local wheel directory (with --resolved)")
    p_graph.add_argument("--no-index", action="store_true", help="Ignore PyPI index (with --resolved)")
    p_graph.add_argument("--resolver", choices=("auto", "native", "pip", "uv"), default="auto")
    p_graph.add_argument("--json", action="store_true", help="Output JSON")
    p_graph.set_defaults(func=_cmd_graph)

    # why
    p_why = sub.add_parser("why", help="Explain why a package is required by a project")
    p_why.add_argument("target", help="Project name (when followed by package) or package name")
    p_why.add_argument("package", nargs="?", help="Package name")
    p_why.add_argument("-p", "--project", help="Target project name")
    p_why.add_argument("--resolved", action="store_true", help="Resolve manifest dependencies read-only")
    p_why.add_argument("-f", "--find-links", action="append", help="Local wheel directory")
    p_why.add_argument("--no-index", action="store_true", help="Ignore PyPI index")
    p_why.add_argument("--resolver", choices=("auto", "native", "pip", "uv"), default="auto")
    p_why.add_argument("--json", action="store_true", help="Output JSON")
    p_why.set_defaults(func=_cmd_why)

    # lock
    p_lock = sub.add_parser("lock", help="Generate, verify, or migrate pyshare.lock")
    p_lock.add_argument("project_pos", nargs="?", metavar="project", help="Target project name")
    p_lock.add_argument("-p", "--project", help="Target project name")
    p_lock.add_argument("--check", action="store_true", help="Verify existing v1 or v2 lockfile matches current resolution")
    p_lock.add_argument("--require-v2", action="store_true", help="Fail --check if lockfile still uses legacy v1 schema")
    p_lock.add_argument("--migrate", action="store_true", help="Explicitly migrate a validated v1 lockfile to deterministic v2")
    _add_resolution_flags(p_lock)
    p_lock.set_defaults(func=_cmd_lock)

    # python
    p_py = sub.add_parser("python", help="Discover, inspect, pin, and safely switch Python interpreters")
    py_sub = p_py.add_subparsers(dest="python_command", required=True)

    p_py_list = py_sub.add_parser("list", help="List known compatible Python interpreters")
    p_py_list.add_argument("--refresh", action="store_true", help="Re-scan standard locations and PATH")
    p_py_list.add_argument("--json", action="store_true", help="Output JSON")
    p_py_list.set_defaults(func=_cmd_python_list)

    p_py_disc = py_sub.add_parser("discover", help="Discover and register local Python interpreters")
    p_py_disc.add_argument("--json", action="store_true", help="Output JSON")
    p_py_disc.set_defaults(func=_cmd_python_discover)

    p_py_insp = py_sub.add_parser("inspect", help="Validate and inspect an explicit Python executable")
    p_py_insp.add_argument("path", help="Path to python executable")
    p_py_insp.add_argument("--register", action="store_true", help="Register inspected interpreter in SQLite")
    p_py_insp.add_argument("--json", action="store_true", help="Output JSON")
    p_py_insp.set_defaults(func=_cmd_python_inspect)

    p_py_show = py_sub.add_parser("show", help="Show Python interpreter details for a project")
    p_py_show.add_argument("project_pos", nargs="?", metavar="project", help="Target project name")
    p_py_show.add_argument("-p", "--project", help="Target project name")
    p_py_show.add_argument("--json", action="store_true", help="Output JSON")
    p_py_show.set_defaults(func=_cmd_python_show)

    p_py_pin = py_sub.add_parser("pin", help="Pin a compatible Python version in .python-version")
    p_py_pin.add_argument("target", help="Project name (if followed by version/path) or version/path spec")
    p_py_pin.add_argument("spec", nargs="?", help="Python version, PEP 440 range, or executable path")
    p_py_pin.add_argument("-p", "--project", help="Target project name")
    p_py_pin.add_argument("--json", action="store_true", help="Output JSON")
    p_py_pin.set_defaults(func=_cmd_python_pin)

    p_py_sw = py_sub.add_parser("switch", help="Transactionally switch a project's Python interpreter with ABI validation")
    p_py_sw.add_argument("target", help="Project name (if followed by version/path) or version/path spec")
    p_py_sw.add_argument("spec", nargs="?", help="Target Python version, PEP 440 range, or executable path")
    p_py_sw.add_argument("-p", "--project", help="Target project name")
    p_py_sw.add_argument("--pin", action="store_true", help="Also write .python-version after successful switch")
    p_py_sw.add_argument("--json", action="store_true", help="Output JSON")
    p_py_sw.set_defaults(func=_cmd_python_switch)

    # build
    p_build = sub.add_parser("build", help="Build wheel and/or sdist artifacts using PEP 517/518")
    p_build.add_argument("source", nargs="?", default=".", help="Source directory or sdist archive (default: .)")
    p_build.add_argument("--wheel", action="store_true", help="Build a wheel (default when --sdist is not set)")
    p_build.add_argument("--sdist", action="store_true", help="Build a source distribution (.tar.gz)")
    p_build.add_argument("-o", "--out-dir", help="Output directory (default: <source>/dist)")
    p_build.add_argument("-p", "--project", help="Target registered project environment")
    p_build.add_argument("--python", help="Target Python version, specifier, or executable path")
    p_build.add_argument("--no-isolation", action="store_true", help="Disable isolated build environment")
    p_build.add_argument("-C", "--config-setting", action="append", help="PEP 517 config setting KEY=VALUE (repeatable)")
    p_build.add_argument("--no-cache", action="store_true", help=argparse.SUPPRESS)
    p_build.add_argument("-f", "--find-links", action="append", help="Local wheel directory for build dependencies")
    p_build.add_argument("--no-index", action="store_true", help="Resolve build dependencies offline without PyPI")
    p_build.add_argument("-i", "--index-url", help="Base URL of Python Package Index for build dependencies")
    p_build.add_argument("--extra-index-url", action="append", help="Extra package index URL for build dependencies")
    p_build.add_argument(
        "--resolver",
        choices=("auto", "native", "pip", "uv"),
        default=os.environ.get("PYSHARE_RESOLVER", "auto"),
        help="Resolver backend for build dependencies (default: auto)",
    )
    p_build.add_argument("-v", "--verbose", action="store_true", help="Print captured backend stdout/stderr logs")
    p_build.add_argument("--json", action="store_true", help="Output JSON summary")
    p_build.set_defaults(func=_cmd_build)

    return parser


def _silence_broken_pipe() -> None:
    """Redirect stdout fd to devnull after BrokenPipeError so interpreter teardown stays quiet."""
    try:
        devnull_fd = os.open(os.devnull, os.O_WRONLY)
        try:
            os.dup2(devnull_fd, sys.stdout.fileno())
        finally:
            os.close(devnull_fd)
    except (OSError, ValueError):
        pass


def main(argv: Sequence[str] | None = None) -> int:
    parser = build_parser()
    args = parser.parse_args(argv)
    config = get_config(args.home)

    try:
        rc = args.func(args, config)
        sys.stdout.flush()
        return rc
    except BrokenPipeError:
        _silence_broken_pipe()
        return 0
    except PyShareError as exc:
        print(f"Error: {exc}", file=sys.stderr)
        return 1
    except KeyboardInterrupt:
        print("\nInterrupted.", file=sys.stderr)
        return 130
