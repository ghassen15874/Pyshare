"""Deterministic v2 lockfiles with strict validation and v1 backward compatibility."""

from __future__ import annotations

import hashlib
import json
from dataclasses import dataclass
from pathlib import Path
from typing import Any, Sequence

from packaging.utils import canonicalize_name

from pyshare.config import LOCKFILE_FILENAME
from pyshare.db import StorePackageRecord
from pyshare.env import EnvInfo, is_tag_set_compatible
from pyshare.exceptions import CompatibilityError, LockfileError, StoreError
from pyshare.graph import DependencyGraph
from pyshare.journal import atomic_write_json_durable
from pyshare.metadata import PackageMetadata, TargetEnvironment, is_python_compatible
from pyshare.store import PackageStore

LOCKFILE_SCHEMA_VERSION_V1 = 1
LOCKFILE_SCHEMA_VERSION_V2 = 2


@dataclass(frozen=True)
class LockfileValidationResult:
    """Result of reading and validating a project's pyshare.lock file."""

    schema_version: int
    payload: dict[str, Any]
    migrated_from_v1: bool = False
    warnings: tuple[str, ...] = ()


def canonical_json_sha256(obj: Any) -> str:
    """Compute stable SHA-256 hex digest of a canonical sorted JSON value."""
    serialized = json.dumps(obj, sort_keys=True, separators=(",", ":"), ensure_ascii=True)
    return hashlib.sha256(serialized.encode("utf-8")).hexdigest()


def compute_manifest_sha256(manifest: dict[str, Any] | None) -> str | None:
    if manifest is None:
        return None
    normalized = {
        "schema_version": manifest.get("schema_version", 1),
        "name": manifest.get("name", ""),
        "python_version": manifest.get("python_version", ""),
        "dependencies": list(manifest.get("dependencies", [])),
        "local_packages": sorted(
            {canonicalize_name(p) for p in manifest.get("local_packages", [])}
        ),
    }
    return canonical_json_sha256(normalized)


def _compute_v2_lock_digest(body_without_digest: dict[str, Any]) -> str:
    clean = {k: v for k, v in body_without_digest.items() if k != "lock_sha256"}
    return canonical_json_sha256(clean)


def build_lockfile_v2(
    *,
    project_name: str,
    target_env: TargetEnvironment,
    packages: Sequence[PackageMetadata],
    graph: DependencyGraph | None = None,
    manifest: dict[str, Any] | None = None,
    storage_modes: dict[str, str] | None = None,
    direct_specs: dict[str, str | None] | None = None,
    active_extras: dict[str, Sequence[str]] | None = None,
) -> dict[str, Any]:
    """Build a purely deterministic, timestamp-free v2 lockfile dictionary."""
    modes = {canonicalize_name(k): v for k, v in (storage_modes or {}).items()}
    specs = {canonicalize_name(k): v for k, v in (direct_specs or {}).items()}
    extras_map = {
        canonicalize_name(k): sorted({canonicalize_name(e) for e in v})
        for k, v in (active_extras or {}).items()
    }

    pkg_entries: list[dict[str, Any]] = []
    for pkg in sorted(packages, key=lambda p: (p.name, p.version, p.tag_key)):
        node = graph.nodes.get(pkg.name) if graph is not None else None
        is_direct = node.direct if node is not None else (pkg.name in specs)
        req_spec = (
            node.requested_spec if node is not None else specs.get(pkg.name)
        )
        pkg_extras = (
            sorted(node.active_extras)
            if node is not None
            else extras_map.get(pkg.name, [])
        )
        storage_mode = modes.get(
            pkg.name, node.storage_mode if node is not None else "shared"
        )

        dep_edges: list[dict[str, Any]] = []
        if graph is not None:
            for edge in graph.dependencies_of(pkg.name):
                dep_edges.append(
                    {
                        "name": edge.child,
                        "version": edge.satisfied_version,
                        "specifier": edge.specifier,
                        "extras": sorted(edge.extras),
                        "marker": edge.marker,
                    }
                )
            dep_edges.sort(key=lambda d: (d["name"], d["specifier"], d["marker"] or ""))

        pkg_entries.append(
            {
                "name": pkg.name,
                "version": pkg.version,
                "tag_key": pkg.tag_key,
                "wheel_filename": pkg.wheel_filename,
                "wheel_sha256": pkg.wheel_sha256,
                "wheel_tags": sorted(set(pkg.wheel_tags)),
                "requires_python": pkg.requires_python,
                "direct": bool(is_direct),
                "requested_spec": req_spec,
                "extras": pkg_extras,
                "storage_mode": storage_mode,
                "dependencies": dep_edges,
                "requires_dist": list(pkg.requires_dist),
            }
        )

    body: dict[str, Any] = {
        "schema_version": LOCKFILE_SCHEMA_VERSION_V2,
        "project": project_name,
        "target": {
            "python_version": target_env.python_major_minor,
            "python_full_version": target_env.python_version,
            "sys_platform": target_env.marker_env.get("sys_platform", ""),
            "platform_machine": target_env.marker_env.get("platform_machine", ""),
        },
        "manifest_sha256": compute_manifest_sha256(manifest),
        "packages": pkg_entries,
    }
    body["lock_sha256"] = _compute_v2_lock_digest(body)
    return body


def write_lockfile_durable(project_dir: Path, payload: dict[str, Any]) -> None:
    """Atomically write pyshare.lock with parent-dir fsync."""
    atomic_write_json_durable(project_dir / LOCKFILE_FILENAME, payload, mode=0o644)


def validate_lockfile_payload(data: Any, *, expected_project: str | None = None) -> LockfileValidationResult:
    """Strictly validate a parsed lockfile (supports legacy v1 and deterministic v2)."""
    if not isinstance(data, dict):
        raise LockfileError("Lockfile root must be a JSON object.")

    version = data.get("schema_version")
    if version not in (LOCKFILE_SCHEMA_VERSION_V1, LOCKFILE_SCHEMA_VERSION_V2):
        raise LockfileError(
            f"Unsupported lockfile schema_version: {version!r} (expected 1 or 2)."
        )

    proj = data.get("project")
    if not isinstance(proj, str) or not proj:
        raise LockfileError("Lockfile is missing valid 'project' name.")
    if expected_project is not None and proj != expected_project:
        raise LockfileError(
            f"Lockfile project '{proj}' does not match '{expected_project}'."
        )

    pkgs = data.get("packages")
    if not isinstance(pkgs, list):
        raise LockfileError("Lockfile 'packages' must be a list.")

    required_fields = ("name", "version", "tag_key")
    seen_keys: set[tuple[str, str, str]] = set()
    for idx, entry in enumerate(pkgs):
        if not isinstance(entry, dict):
            raise LockfileError(f"Lockfile package entry #{idx} must be an object.")
        for rf in required_fields:
            if not isinstance(entry.get(rf), str) or not entry.get(rf):
                raise LockfileError(
                    f"Lockfile entry #{idx} is missing required field '{rf}'."
                )
        key = (
            canonicalize_name(entry["name"]),
            str(entry["version"]),
            str(entry["tag_key"]),
        )
        if key in seen_keys:
            raise LockfileError(
                f"Duplicate package entry in lockfile: {key[0]}=={key[1]} ({key[2]})"
            )
        seen_keys.add(key)
        if version == LOCKFILE_SCHEMA_VERSION_V1:
            if "wheel_sha256" in entry and entry["wheel_sha256"] is not None and not isinstance(entry["wheel_sha256"], str):
                raise LockfileError(
                    f"v1 lockfile entry {key[0]}=={key[1]} has invalid 'wheel_sha256' type."
                )
            if "wheel_sha256" not in entry:
                raise LockfileError(
                    f"v1 lockfile entry {key[0]}=={key[1]} is missing required field 'wheel_sha256'."
                )
            if "direct" in entry and not isinstance(entry["direct"], bool):
                raise LockfileError(
                    f"v1 lockfile entry {key[0]}=={key[1]} has non-boolean 'direct' field."
                )
            if "requires_dist" in entry and (
                not isinstance(entry["requires_dist"], list)
                or not all(isinstance(r, str) for r in entry["requires_dist"])
            ):
                raise LockfileError(
                    f"v1 lockfile entry {key[0]}=={key[1]} has invalid 'requires_dist' list."
                )
        elif version == LOCKFILE_SCHEMA_VERSION_V2:
            if "wheel_sha256" not in entry or not isinstance(entry["wheel_sha256"], str):
                raise LockfileError(
                    f"v2 lockfile entry {key[0]}=={key[1]} missing string 'wheel_sha256'."
                )
            if "dependencies" not in entry or not isinstance(entry["dependencies"], list):
                raise LockfileError(
                    f"v2 lockfile entry {key[0]}=={key[1]} missing list 'dependencies'."
                )

    if version == LOCKFILE_SCHEMA_VERSION_V2:
        target = data.get("target")
        if not isinstance(target, dict) or not isinstance(
            target.get("python_full_version"), str
        ):
            raise LockfileError("v2 lockfile missing valid 'target.python_full_version'.")
        recorded_sha = data.get("lock_sha256")
        if not isinstance(recorded_sha, str) or not recorded_sha:
            raise LockfileError("v2 lockfile missing 'lock_sha256' integrity digest.")
        expected_sha = _compute_v2_lock_digest(data)
        if recorded_sha != expected_sha:
            raise LockfileError(
                f"Lockfile integrity digest mismatch (expected {expected_sha[:12]}, got {recorded_sha[:12]})."
            )
        return LockfileValidationResult(schema_version=2, payload=data)

    py_ver = data.get("python_version")
    if not isinstance(py_ver, str) or not py_ver.strip():
        raise LockfileError("v1 lockfile is missing valid 'python_version'.")
    if "generated_at" in data and not isinstance(data.get("generated_at"), str):
        raise LockfileError("v1 lockfile has invalid non-string 'generated_at'.")

    # Legacy v1 lockfile remains explicitly valid with upgrade hint
    return LockfileValidationResult(
        schema_version=1,
        payload=data,
        warnings=(
            f"Legacy v1 pyshare.lock format detected; run `pyshare lock {proj} --migrate` to upgrade to deterministic v2.",
        ),
    )


def load_and_validate_lockfile(
    project_dir: Path, *, expected_project: str | None = None
) -> LockfileValidationResult:
    """Read and strictly validate pyshare.lock from project_dir."""
    lock_path = project_dir / LOCKFILE_FILENAME
    if not lock_path.is_file():
        raise LockfileError(f"Lockfile not found: {lock_path}")
    try:
        raw = json.loads(lock_path.read_text(encoding="utf-8"))
    except Exception as exc:
        raise LockfileError(f"Malformed JSON in lockfile {lock_path}: {exc}") from exc
    return validate_lockfile_payload(raw, expected_project=expected_project)


def verify_lockfile_artifacts(
    validation: LockfileValidationResult,
    store: PackageStore,
    env_info: EnvInfo,
) -> list[tuple[dict[str, Any], StorePackageRecord]]:
    """Verify every locked artifact exists in central store, matches SHA-256, and fits target env."""
    verified: list[tuple[dict[str, Any], StorePackageRecord]] = []
    for entry in validation.payload.get("packages", []):
        name = canonicalize_name(entry["name"])
        version = str(entry["version"])
        tag_key = str(entry["tag_key"])
        expected_sha = entry.get("wheel_sha256")
        req_python = entry.get("requires_python")

        if req_python and not is_python_compatible(req_python, env_info.python_version):
            raise CompatibilityError(
                f"Locked package {name}=={version} requires Python {req_python}, "
                f"incompatible with {env_info.python_version}"
            )

        store_rec = store.db.get_store_package(name, version, tag_key)
        if store_rec is None or not Path(store_rec.store_path).is_dir():
            raise StoreError(
                f"Locked artifact {name}=={version} ({tag_key}) is missing from central store."
            )
        if expected_sha and store_rec.wheel_sha256 != expected_sha:
            raise LockfileError(
                f"Locked artifact checksum mismatch for {name}=={version}: "
                f"lockfile expects {expected_sha[:12]}, store has {store_rec.wheel_sha256[:12]}"
            )
        store.verify_entry(store_rec, verify_hashes=True, verify_permissions=True)
        if is_tag_set_compatible(store_rec.wheel_tags, env_info.supported_tags) is None:
            raise CompatibilityError(
                f"Locked package {name}=={version} ({tag_key}) is incompatible with "
                f"Python {env_info.python_version} tags"
            )
        verified.append((entry, store_rec))
    return verified


def check_lockfile_sync(
    validation: LockfileValidationResult,
    expected_v2_payload: dict[str, Any],
    *,
    strict_v2: bool = False,
) -> list[str]:
    """Compare an existing validated v1 or v2 lockfile against a resolved v2 target state."""
    if validation.schema_version == LOCKFILE_SCHEMA_VERSION_V1:
        if strict_v2:
            return [
                "Lockfile uses schema_version=1; deterministic v2 format required (--require-v2)."
            ]
        diffs: list[str] = []
        v1 = validation.payload
        v1_py = str(v1.get("python_version", ""))
        v1_mm = ".".join(v1_py.split(".")[:2])
        exp_mm = str(expected_v2_payload.get("target", {}).get("python_version", ""))
        if v1_mm and exp_mm and v1_mm != exp_mm:
            diffs.append(
                f"v1 lockfile targets Python {v1_py} ({v1_mm}), project uses {expected_v2_payload['target']['python_full_version']} ({exp_mm})."
            )

        cur_pkgs = {
            (canonicalize_name(p["name"]), str(p["version"]), str(p["tag_key"])): p
            for p in v1.get("packages", [])
        }
        exp_pkgs = {
            (canonicalize_name(p["name"]), str(p["version"]), str(p["tag_key"])): p
            for p in expected_v2_payload.get("packages", [])
        }
        if cur_pkgs.keys() != exp_pkgs.keys():
            added = sorted(exp_pkgs.keys() - cur_pkgs.keys())
            removed = sorted(cur_pkgs.keys() - exp_pkgs.keys())
            if added:
                diffs.append(
                    "Packages in resolution missing from v1 lockfile: "
                    + ", ".join(f"{n}=={v}" for n, v, _ in added)
                )
            if removed:
                diffs.append(
                    "Stale packages in v1 lockfile not in resolution: "
                    + ", ".join(f"{n}=={v}" for n, v, _ in removed)
                )
            return diffs

        for key, exp_entry in sorted(exp_pkgs.items()):
            cur_entry = cur_pkgs[key]
            cur_sha = cur_entry.get("wheel_sha256") or ""
            exp_sha = exp_entry.get("wheel_sha256") or ""
            if cur_sha and exp_sha and cur_sha != exp_sha:
                diffs.append(
                    f"Artifact checksum mismatch for {key[0]}=={key[1]} ({cur_sha[:12]} != {exp_sha[:12]})."
                )
            if "direct" in cur_entry and bool(cur_entry["direct"]) != bool(exp_entry.get("direct", False)):
                diffs.append(
                    f"Direct dependency status changed for {key[0]}=={key[1]}."
                )
        return diffs

    if validation.schema_version != LOCKFILE_SCHEMA_VERSION_V2:
        return [
            f"Unsupported lockfile schema_version={validation.schema_version}."
        ]

    diffs: list[str] = []
    cur = validation.payload
    if cur.get("manifest_sha256") != expected_v2_payload.get("manifest_sha256"):
        diffs.append("Project manifest (pyshare.json) changed since lockfile was written.")
    if cur.get("lock_sha256") != expected_v2_payload.get("lock_sha256"):
        cur_pkgs = {
            (canonicalize_name(p["name"]), p["version"], p["tag_key"]): p
            for p in cur.get("packages", [])
        }
        exp_pkgs = {
            (canonicalize_name(p["name"]), p["version"], p["tag_key"]): p
            for p in expected_v2_payload.get("packages", [])
        }
        if cur_pkgs.keys() != exp_pkgs.keys():
            added = sorted(exp_pkgs.keys() - cur_pkgs.keys())
            removed = sorted(cur_pkgs.keys() - exp_pkgs.keys())
            if added:
                diffs.append(
                    "Packages in resolution missing from lockfile: "
                    + ", ".join(f"{n}=={v}" for n, v, _ in added)
                )
            if removed:
                diffs.append(
                    "Stale packages in lockfile not in resolution: "
                    + ", ".join(f"{n}=={v}" for n, v, _ in removed)
                )
        else:
            diffs.append("Lockfile package metadata, extras, or artifact hashes differ from current resolution.")
    return diffs


def migrate_lockfile_v1_to_v2(
    v1_payload: dict[str, Any],
    target_env: TargetEnvironment,
    metadata_by_key: dict[tuple[str, str, str], PackageMetadata],
    *,
    manifest: dict[str, Any] | None = None,
) -> dict[str, Any]:
    """Explicitly migrate a validated v1 lockfile to deterministic v2 using verified metadata."""
    validated = validate_lockfile_payload(v1_payload)
    if validated.schema_version == LOCKFILE_SCHEMA_VERSION_V2:
        return validated.payload

    project_name = validated.payload["project"]
    packages: list[PackageMetadata] = []
    storage_modes: dict[str, str] = {}
    direct_specs: dict[str, str | None] = {}

    for entry in validated.payload.get("packages", []):
        cname = canonicalize_name(entry["name"])
        key = (cname, str(entry["version"]), str(entry["tag_key"]))
        meta = metadata_by_key.get(key)
        if meta is None:
            meta = PackageMetadata(
                name=cname,
                raw_name=cname,
                version=str(entry["version"]),
                tag_key=str(entry["tag_key"]),
                wheel_tags=(str(entry["tag_key"]),),
                wheel_filename=str(entry.get("wheel_filename") or ""),
                wheel_sha256=str(entry.get("wheel_sha256") or ""),
                requires_dist=tuple(entry.get("requires_dist", [])),
                source="store",
            )
        packages.append(meta)
        storage_modes[cname] = str(entry.get("storage_mode", "shared"))
        if entry.get("direct"):
            direct_specs[cname] = entry.get("requested_spec")

    root_reqs = [
        (direct_specs.get(p.name) or p.name)
        for p in packages
        if p.name in direct_specs
    ]
    graph = DependencyGraph.from_resolved(
        project_name=project_name,
        root_requirements=root_reqs,
        packages=packages,
        target_env=target_env,
        storage_modes=storage_modes,
    )
    return build_lockfile_v2(
        project_name=project_name,
        target_env=target_env,
        packages=packages,
        graph=graph,
        manifest=manifest,
        storage_modes=storage_modes,
        direct_specs=direct_specs,
    )
