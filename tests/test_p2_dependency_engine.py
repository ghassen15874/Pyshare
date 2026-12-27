"""P2 dependency engine test suite: parsing, backtracking, conflicts, graph, lockfiles, store reuse, and CLI."""

from __future__ import annotations

import json
import os
import time
import zipfile
from pathlib import Path

import pytest

from pyshare.cli import main
from pyshare.config import LOCKFILE_FILENAME, MANIFEST_FILENAME, PyShareConfig
from pyshare.exceptions import (
    CompatibilityError,
    DependencyResolutionError,
    IntegrityError,
    LockfileError,
    StoreError,
)
from pyshare.graph import DependencyGraph
from pyshare.integrity import check_integrity
from pyshare.lockfile import (
    build_lockfile_v2,
    load_and_validate_lockfile,
    migrate_lockfile_v1_to_v2,
    validate_lockfile_payload,
)
from pyshare.metadata import (
    MetadataIndex,
    PackageMetadata,
    TargetEnvironment,
    evaluate_marker,
    parse_core_metadata,
    parse_requirement_strict,
)
from pyshare.project import ProjectManager
from pyshare.solver import (
    CompositeArtifactProvider,
    InMemoryArtifactProvider,
    ResolutionConflictError,
    StoreArtifactProvider,
    WheelhouseArtifactProvider,
    resolve_with_backtracking,
)
from pyshare.wheel import compute_sha256


def _build_p2_wheel(
    out_dir: Path,
    name: str,
    version: str,
    *,
    tag: str = "py3-none-any",
    requires_dist: list[str] | None = None,
    requires_python: str | None = None,
    provides_extra: list[str] | None = None,
) -> Path:
    """Create a synthetic wheel supporting Requires-Python and Provides-Extra."""
    out_dir.mkdir(parents=True, exist_ok=True)
    dist_name = name.replace("-", "_")
    whl_path = out_dir / f"{dist_name}-{version}-{tag}.whl"
    dist_info = f"{dist_name}-{version}.dist-info"
    meta_lines = [
        "Metadata-Version: 2.1",
        f"Name: {name}",
        f"Version: {version}",
    ]
    if requires_python:
        meta_lines.append(f"Requires-Python: {requires_python}")
    for ex in provides_extra or []:
        meta_lines.append(f"Provides-Extra: {ex}")
    for req in requires_dist or []:
        meta_lines.append(f"Requires-Dist: {req}")

    wheel_lines = [
        "Wheel-Version: 1.0",
        "Generator: pyshare-p2-test",
        f"Root-Is-Purelib: {'true' if tag.endswith('-none-any') else 'false'}",
        f"Tag: {tag}",
    ]
    with zipfile.ZipFile(whl_path, "w") as zf:
        zf.writestr(f"{dist_name}/__init__.py", f'VERSION = "{version}"\n')
        zf.writestr(f"{dist_info}/METADATA", "\n".join(meta_lines) + "\n")
        zf.writestr(f"{dist_info}/WHEEL", "\n".join(wheel_lines) + "\n")
    return whl_path


# ---------------------------------------------------------------------------
# 1. Parsing, normalization, markers, and Requires-Python
# ---------------------------------------------------------------------------


def test_p2_requirement_parsing_and_markers(tmp_path: Path) -> None:
    r1 = parse_requirement_strict("Requests[Socks,Security]~=2.32.0; python_version >= '3.10'")
    assert r1.name == "Requests"
    assert str(r1.specifier) == "~=2.32.0"
    assert r1.extras == {"Socks", "Security"}
    assert r1.marker is not None

    env314 = TargetEnvironment.for_python("3.14.10", sys_platform="linux", platform_machine="x86_64")
    env39 = TargetEnvironment.for_python("3.9.19", sys_platform="linux", platform_machine="x86_64")
    assert evaluate_marker(r1.marker, env314)
    assert not evaluate_marker(r1.marker, env39)

    r_extra = parse_requirement_strict("pysocks>=1.7; extra == 'socks'")
    assert not evaluate_marker(r_extra.marker, env314, active_extras=())
    assert evaluate_marker(r_extra.marker, env314, active_extras=("socks",))

    # Safe local file:// .whl reference is accepted; arbitrary VCS/HTTP direct URLs are rejected
    whl = _build_p2_wheel(tmp_path, "local_ref_pkg", "1.0.0")
    r_url = parse_requirement_strict(f"local-ref-pkg @ {whl.as_uri()}")
    assert r_url.url == whl.as_uri()

    with pytest.raises(DependencyResolutionError, match="Invalid requirement"):
        parse_requirement_strict("not a === valid === req ???")

    with pytest.raises(DependencyResolutionError, match="Unsupported direct URL"):
        parse_requirement_strict("foo @ git+https://github.com/example/foo.git")


def test_p2_core_metadata_parsing_and_normalization() -> None:
    meta = parse_core_metadata(
        "Metadata-Version: 2.1\n"
        "Name: My_Pkg.Name\n"
        "Version: 1.4.0\n"
        "Requires-Python: >=3.10,<3.15\n"
        "Provides-Extra: Dev_Tools\n"
        "Provides-Extra: socks\n"
        "Requires-Dist: dep-a>=1.0\n"
        "Requires-Dist: dep-b<2.0; extra == 'socks'\n"
    )
    assert meta["name"] == "my-pkg-name"
    assert meta["requires_python"] == ">=3.10,<3.15"
    assert meta["provides_extra"] == ("dev-tools", "socks")
    assert len(meta["requires_dist"]) == 2


# ---------------------------------------------------------------------------
# 2. Backtracking, extras, markers, prereleases, Python/platform compatibility
# ---------------------------------------------------------------------------


def test_p2_backtracking_solves_diamond_constraints() -> None:
    """Resolver must backtrack from a==2.0 (needing c>=3.0) to a==1.0 to satisfy b->c<2.5."""
    env = TargetEnvironment.for_python("3.14.10", sys_platform="linux", platform_machine="x86_64")
    provider = InMemoryArtifactProvider(
        [
            PackageMetadata("pkg-a", "pkg-a", "2.0.0", "py3-none-any", ("py3-none-any",), "a2.whl", "s1", requires_dist=("pkg-c>=3.0",)),
            PackageMetadata("pkg-a", "pkg-a", "1.0.0", "py3-none-any", ("py3-none-any",), "a1.whl", "s2", requires_dist=("pkg-c>=1.0,<3.0",)),
            PackageMetadata("pkg-b", "pkg-b", "1.0.0", "py3-none-any", ("py3-none-any",), "b1.whl", "s3", requires_dist=("pkg-c<2.5",)),
            PackageMetadata("pkg-c", "pkg-c", "3.1.0", "py3-none-any", ("py3-none-any",), "c3.whl", "s4"),
            PackageMetadata("pkg-c", "pkg-c", "2.0.0", "py3-none-any", ("py3-none-any",), "c2.whl", "s5"),
            PackageMetadata("pkg-c", "pkg-c", "1.0.0", "py3-none-any", ("py3-none-any",), "c1.whl", "s6"),
        ]
    )
    plan = resolve_with_backtracking("app", ["pkg-a>=1.0", "pkg-b==1.0.0"], provider, env)
    chosen = {p.name: p.version for p in plan.packages}
    assert chosen == {"pkg-a": "1.0.0", "pkg-b": "1.0.0", "pkg-c": "2.0.0"}


def test_p2_extras_markers_prereleases_python_and_platform_filtering() -> None:
    env_linux = TargetEnvironment.for_python("3.14.10", sys_platform="linux", platform_machine="x86_64")
    provider = InMemoryArtifactProvider(
        [
            PackageMetadata(
                "web",
                "web",
                "1.0.0",
                "py3-none-any",
                ("py3-none-any",),
                "web.whl",
                "w1",
                provides_extra=("fast", "winonly"),
                requires_dist=(
                    "ujson>=5.0; extra == 'fast'",
                    "pywin32>=300; sys_platform == 'win32'",
                    "linux-ext>=1.0; sys_platform == 'linux'",
                ),
            ),
            PackageMetadata("ujson", "ujson", "5.10.0", "cp314-cp314-manylinux_2_28_x86_64", ("cp314-cp314-manylinux_2_28_x86_64",), "u_lnx.whl", "u1"),
            PackageMetadata("ujson", "ujson", "5.11.0", "cp314-cp314-win_amd64", ("cp314-cp314-win_amd64",), "u_win.whl", "u2"),
            PackageMetadata("linux-ext", "linux-ext", "2.0.0", "py3-none-any", ("py3-none-any",), "le2.whl", "l2", requires_python=">=3.15"),
            PackageMetadata("linux-ext", "linux-ext", "1.5.0a1", "py3-none-any", ("py3-none-any",), "le15a.whl", "la", requires_python=">=3.10"),
            PackageMetadata("linux-ext", "linux-ext", "1.2.0", "py3-none-any", ("py3-none-any",), "le12.whl", "l1", requires_python=">=3.10"),
            PackageMetadata("beta-lib", "beta-lib", "2.0.0a1", "py3-none-any", ("py3-none-any",), "b2a.whl", "ba"),
            PackageMetadata("beta-lib", "beta-lib", "1.0.0", "py3-none-any", ("py3-none-any",), "b1.whl", "b1"),
        ]
    )

    plan = resolve_with_backtracking(
        "app",
        ["web[fast]==1.0.0", "beta-lib>=2.0.0a1"],
        provider,
        env_linux,
    )
    chosen = {p.name: (p.version, p.tag_key) for p in plan.packages}
    # win_amd64 ujson rejected -> selects manylinux; pywin32 marker false -> skipped;
    # linux-ext 2.0 requires Python >=3.15 -> skipped; 1.5.0a1 prerelease skipped -> selects 1.2.0;
    # beta-lib explicitly requested >=2.0.0a1 -> allows prerelease 2.0.0a1.
    assert chosen == {
        "beta-lib": ("2.0.0a1", "py3-none-any"),
        "linux-ext": ("1.2.0", "py3-none-any"),
        "ujson": ("5.10.0", "cp314-cp314-manylinux_2_28_x86_64"),
        "web": ("1.0.0", "py3-none-any"),
    }


def test_p2_additive_extras_on_shared_dependency() -> None:
    """When two parents depend on core with different extras, both extra deps are included."""
    env = TargetEnvironment.for_python("3.14.10")
    provider = InMemoryArtifactProvider(
        [
            PackageMetadata("app-a", "app-a", "1.0.0", "py3-none-any", ("py3-none-any",), "aa.whl", "aa", requires_dist=("core[json]>=1.0",)),
            PackageMetadata("app-b", "app-b", "1.0.0", "py3-none-any", ("py3-none-any",), "ab.whl", "ab", requires_dist=("core[yaml]>=1.0",)),
            PackageMetadata(
                "core",
                "core",
                "1.0.0",
                "py3-none-any",
                ("py3-none-any",),
                "core.whl",
                "c1",
                provides_extra=("json", "yaml"),
                requires_dist=("orjson>=3.0; extra == 'json'", "pyyaml>=6.0; extra == 'yaml'"),
            ),
            PackageMetadata("orjson", "orjson", "3.10.0", "py3-none-any", ("py3-none-any",), "oj.whl", "oj"),
            PackageMetadata("pyyaml", "pyyaml", "6.0.2", "py3-none-any", ("py3-none-any",), "py.whl", "py"),
        ]
    )
    plan = resolve_with_backtracking("proj", ["app-a==1.0.0", "app-b==1.0.0"], provider, env)
    assert set(p.name for p in plan.packages) == {"app-a", "app-b", "core", "orjson", "pyyaml"}
    assert plan.active_extras["core"] == ("json", "yaml")


# ---------------------------------------------------------------------------
# 3. Conflict detection & chain explanations + cycle safety
# ---------------------------------------------------------------------------


def test_p2_conflict_detection_explains_chains_and_causes() -> None:
    env = TargetEnvironment.for_python("3.14.10", sys_platform="linux", platform_machine="x86_64")
    provider = InMemoryArtifactProvider(
        [
            PackageMetadata("pkg-a", "pkg-a", "1.0.0", "py3-none-any", ("py3-none-any",), "a.whl", "sa", requires_dist=("pkg-c>=3.0",)),
            PackageMetadata("pkg-b", "pkg-b", "1.0.0", "py3-none-any", ("py3-none-any",), "b.whl", "sb", requires_dist=("pkg-c<2.0",)),
            PackageMetadata("pkg-c", "pkg-c", "3.0.0", "py3-none-any", ("py3-none-any",), "c3.whl", "sc3"),
            PackageMetadata("pkg-c", "pkg-c", "1.5.0", "py3-none-any", ("py3-none-any",), "c1.whl", "sc1"),
            PackageMetadata("future-only", "future-only", "1.0.0", "py3-none-any", ("py3-none-any",), "fo.whl", "sf", requires_python=">=9.0"),
            PackageMetadata("win-native", "win-native", "1.0.0", "cp314-cp314-win_amd64", ("cp314-cp314-win_amd64",), "wn.whl", "sw"),
            PackageMetadata("extra-host", "extra-host", "1.0.0", "py3-none-any", ("py3-none-any",), "eh.whl", "se", provides_extra=("valid",)),
        ]
    )

    with pytest.raises(ResolutionConflictError) as exc_info:
        resolve_with_backtracking("my-proj", ["pkg-a==1.0.0", "pkg-b==1.0.0"], provider, env)
    msg = str(exc_info.value)
    assert "pkg-a==1.0.0" in msg and "pkg-c>=3.0" in msg
    assert "pkg-b==1.0.0" in msg and "pkg-c<2.0" in msg
    assert any(c.reason_kind == "version_conflict" and c.package == "pkg-c" for c in exc_info.value.conflicts)

    with pytest.raises(ResolutionConflictError) as exc_py:
        resolve_with_backtracking("my-proj", ["future-only==1.0.0"], provider, env)
    assert any(c.reason_kind == "requires_python" for c in exc_py.value.conflicts)

    with pytest.raises(ResolutionConflictError) as exc_tag:
        resolve_with_backtracking("my-proj", ["win-native==1.0.0"], provider, env)
    assert any(c.reason_kind == "tag_incompatible" for c in exc_tag.value.conflicts)

    with pytest.raises(ResolutionConflictError) as exc_ex:
        resolve_with_backtracking("my-proj", ["extra-host[nope]==1.0.0"], provider, env)
    assert any(c.reason_kind == "missing_extra" for c in exc_ex.value.conflicts)


def test_p2_cyclic_metadata_resolves_or_fails_without_infinite_recursion() -> None:
    env = TargetEnvironment.for_python("3.14.10")
    # Satisfiable mutual cycle
    ok_provider = InMemoryArtifactProvider(
        [
            PackageMetadata("alpha", "alpha", "1.0.0", "py3-none-any", ("py3-none-any",), "a.whl", "sa", requires_dist=("beta==1.0.0",)),
            PackageMetadata("beta", "beta", "1.0.0", "py3-none-any", ("py3-none-any",), "b.whl", "sb", requires_dist=("alpha>=1.0",)),
        ]
    )
    plan = resolve_with_backtracking("cyc-proj", ["alpha==1.0.0"], ok_provider, env)
    assert [p.name for p in plan.packages] == ["alpha", "beta"]
    assert plan.graph.detect_cycles() == [["alpha", "beta", "alpha"]]
    assert plan.graph.explain_why("beta") == [["cyc-proj", "alpha==1.0.0", "alpha==1.0.0 (beta==1.0.0)"]]

    # Unsatisfiable cycle
    bad_provider = InMemoryArtifactProvider(
        [
            PackageMetadata("alpha", "alpha", "1.0.0", "py3-none-any", ("py3-none-any",), "a.whl", "sa", requires_dist=("beta==1.0.0",)),
            PackageMetadata("beta", "beta", "1.0.0", "py3-none-any", ("py3-none-any",), "b.whl", "sb", requires_dist=("alpha>=2.0",)),
        ]
    )
    with pytest.raises(ResolutionConflictError) as exc:
        resolve_with_backtracking("cyc-bad", ["alpha==1.0.0"], bad_provider, env)
    assert any(c.package == "alpha" and c.reason_kind == "version_conflict" for c in exc.value.conflicts)


# ---------------------------------------------------------------------------
# 4. Dependency Graph Queries
# ---------------------------------------------------------------------------


def test_p2_dependency_graph_queries_and_cross_project_sharing(
    tmp_path: Path,
    monkeypatch: pytest.MonkeyPatch,
    config: PyShareConfig,
) -> None:
    monkeypatch.chdir(tmp_path)
    wh = tmp_path / "wh"
    _build_p2_wheel(wh, "leaf-c", "1.0.0")
    _build_p2_wheel(wh, "mid-b", "1.0.0", requires_dist=["leaf-c==1.0.0"])
    _build_p2_wheel(wh, "top-a", "1.0.0", requires_dist=["mid-b==1.0.0"])
    _build_p2_wheel(wh, "solo-d", "1.0.0")

    mgr = ProjectManager(config)
    p1 = mgr.create_project("g-proj-1")
    mgr.install(p1, ["top-a==1.0.0", "solo-d==1.0.0"], find_links=[str(wh)], no_index=True)

    p2 = mgr.create_project("g-proj-2")
    mgr.install(p2, ["mid-b==1.0.0"], find_links=[str(wh)], no_index=True)

    g1 = mgr.build_project_graph(p1)
    assert g1.direct_packages() == ["solo-d", "top-a"]
    assert g1.transitive_packages() == ["leaf-c", "mid-b"]
    assert [e.child for e in g1.dependencies_of("top-a")] == ["mid-b"]
    assert [e.parent for e in g1.dependents_of("leaf-c")] == ["mid-b"]
    assert g1.explain_why("leaf-c") == [
        ["g-proj-1", "top-a==1.0.0", "top-a==1.0.0 (mid-b==1.0.0)", "mid-b==1.0.0 (leaf-c==1.0.0)"]
    ]
    assert g1.impact_of_change("leaf-c") == ["mid-b", "top-a"]
    assert g1.orphaned_if_removed(["top-a"]) == ["leaf-c", "mid-b", "top-a"]
    assert g1.shared_with_other_projects(mgr.db) == {
        "leaf-c": ["g-proj-2"],
        "mid-b": ["g-proj-2"],
    }


# ---------------------------------------------------------------------------
# 5. Deterministic Lockfiles v2, Validation, & v1 Backward Compatibility
# ---------------------------------------------------------------------------


def test_p2_deterministic_lockfile_validation_and_v1_compatibility(
    tmp_path: Path,
    monkeypatch: pytest.MonkeyPatch,
    config: PyShareConfig,
) -> None:
    monkeypatch.chdir(tmp_path)
    wh = tmp_path / "wh"
    _build_p2_wheel(wh, "core-x", "1.1.0")
    _build_p2_wheel(wh, "app-y", "2.0.0", requires_dist=["core-x>=1.0"])

    mgr = ProjectManager(config)
    pa = mgr.create_project("lock-a")
    pb = mgr.create_project("lock-b")
    mgr.install(pa, ["app-y==2.0.0"], find_links=[str(wh)], no_index=True)
    time.sleep(0.02)
    mgr.install(pb, ["app-y==2.0.0"], find_links=[str(wh)], no_index=True)

    lock_a = json.loads((Path(pa.project_dir) / LOCKFILE_FILENAME).read_text(encoding="utf-8"))
    lock_b = json.loads((Path(pb.project_dir) / LOCKFILE_FILENAME).read_text(encoding="utf-8"))
    assert lock_a["schema_version"] == 2
    assert "generated_at" not in lock_a
    assert lock_a["packages"] == lock_b["packages"]

    # Same project resolved twice yields byte-identical lockfile content
    ok_check, diffs, regenerated = mgr.generate_or_check_lockfile(
        pa, check_only=True, find_links=[str(wh)], no_index=True
    )
    assert ok_check and diffs == []
    assert regenerated["lock_sha256"] == lock_a["lock_sha256"]

    # Tampered package version/digest inside v2 lockfile is rejected strictly
    tampered = dict(lock_a)
    tampered_pkgs = [dict(p) for p in lock_a["packages"]]
    tampered_pkgs[0]["version"] = "9.9.9"
    tampered["packages"] = tampered_pkgs
    with pytest.raises(LockfileError, match="digest mismatch"):
        validate_lockfile_payload(tampered)

    # Corrupt / unsupported schema rejected cleanly
    with pytest.raises(LockfileError, match="schema_version"):
        validate_lockfile_payload({"schema_version": 99, "project": "lock-a", "packages": []})

    # Corrupted file rejected on --locked install and flagged by integrity check
    lock_path_b = Path(pb.project_dir) / LOCKFILE_FILENAME
    lock_path_b.write_text(json.dumps(tampered), encoding="utf-8")
    with pytest.raises(LockfileError, match="digest mismatch"):
        mgr.install(pb, locked=True)
    assert not check_integrity(config, mgr.db, project_name="lock-b").ok

    # Restore pb lockfile cleanly and verify missing store artifact is detected
    mgr.generate_or_check_lockfile(pb, find_links=[str(wh)], no_index=True)
    assert check_integrity(config, mgr.db, project_name="lock-b").ok

    # Legacy v1 lockfile compatibility & explicit migration to v2
    v1_payload = {
        "schema_version": 1,
        "project": "lock-a",
        "python_version": pa.python_version,
        "generated_at": "2026-12-03T06:00:00Z",
        "packages": [
            {
                "name": p["name"],
                "version": p["version"],
                "tag_key": p["tag_key"],
                "wheel_filename": p["wheel_filename"],
                "wheel_sha256": p["wheel_sha256"],
                "direct": p["direct"],
                "requested_spec": p["requested_spec"],
                "requires_dist": p["requires_dist"],
            }
            for p in lock_a["packages"]
        ],
    }
    res_v1 = validate_lockfile_payload(v1_payload, expected_project="lock-a")
    assert res_v1.schema_version == 1
    assert res_v1.warnings

    idx = MetadataIndex()
    env_info = TargetEnvironment.for_python(pa.python_version)
    meta_by_key = {
        (pp.store_package.name, pp.store_package.version, pp.store_package.tag_key): idx.get_store_metadata(pp.store_package)
        for pp in mgr.db.get_project_packages(pa.id)
    }
    migrated = migrate_lockfile_v1_to_v2(
        v1_payload,
        env_info,
        meta_by_key,
        manifest=json.loads((Path(pa.project_dir) / MANIFEST_FILENAME).read_text(encoding="utf-8")),
    )
    assert migrated["schema_version"] == 2
    assert validate_lockfile_payload(migrated).schema_version == 2

    # Missing artifact from store fails locked verification cleanly
    pc = mgr.create_project("lock-missing")
    missing_payload = build_lockfile_v2(
        project_name="lock-missing",
        target_env=env_info,
        packages=[
            PackageMetadata(
                "ghost-pkg",
                "ghost-pkg",
                "1.0.0",
                "py3-none-any",
                ("py3-none-any",),
                "ghost.whl",
                "deadbeef",
            )
        ],
    )
    (Path(pc.project_dir) / LOCKFILE_FILENAME).write_text(
        json.dumps(missing_payload), encoding="utf-8"
    )
    with pytest.raises(StoreError, match="missing from central store"):
        mgr.install(pc, locked=True)


# ---------------------------------------------------------------------------
# 6. Store-aware resolution, CLI commands, read-only safety & caching
# ---------------------------------------------------------------------------


def test_p2_store_reuse_precedence_and_tamper_protection(
    tmp_path: Path,
    monkeypatch: pytest.MonkeyPatch,
    config: PyShareConfig,
) -> None:
    monkeypatch.chdir(tmp_path)
    wh = tmp_path / "wh"
    _build_p2_wheel(wh, "store-pref", "1.0.0")
    mgr = ProjectManager(config)
    p1 = mgr.create_project("store-p1")
    mgr.install(p1, ["store-pref==1.0.0"], find_links=[str(wh)], no_index=True)

    # Delete wheel from wheelhouse; second project resolves purely from central store!
    (wh / "store_pref-1.0.0-py3-none-any.whl").unlink()
    p2 = mgr.create_project("store-p2")
    res2 = mgr.install(p2, ["store-pref==1.0.0"], find_links=[str(wh)], no_index=True)
    assert res2.reused_count == 1 and res2.stored_count == 0
    assert mgr.plan_resolution(p2, no_index=True, resolver="native").packages[0].source == "store"

    # Tampered store file blocks reuse in CompositeProvider / StoreArtifactProvider
    sp = mgr.db.list_store_packages()[0]
    target_f = Path(sp.store_path) / "files" / "store_pref" / "__init__.py"
    os.chmod(target_f.parent, 0o755)
    os.chmod(target_f, 0o644)
    target_f.write_text("CORRUPT = True\n", encoding="utf-8")
    os.chmod(target_f, 0o444)
    os.chmod(target_f.parent, 0o555)

    p3 = mgr.create_project("store-p3")
    with pytest.raises(IntegrityError, match="SHA-256 mismatch"):
        mgr.install(p3, ["store-pref==1.0.0"], find_links=[str(wh)], no_index=True)


def test_p2_cli_commands_and_readonly_guarantees(
    tmp_path: Path,
    monkeypatch: pytest.MonkeyPatch,
    config: PyShareConfig,
    capsys: pytest.CaptureFixture[str],
) -> None:
    monkeypatch.chdir(tmp_path)
    wh = tmp_path / "wh"
    _build_p2_wheel(wh, "sub-lib", "1.0.0")
    _build_p2_wheel(wh, "top-lib", "1.0.0", requires_dist=["sub-lib==1.0.0"])
    _build_p2_wheel(wh, "bad-dep", "1.0.0", requires_dist=["sub-lib>=2.0"])

    mgr = ProjectManager(config)
    proj = mgr.create_project("cli-p2")
    mgr.install(proj, ["top-lib==1.0.0"], find_links=[str(wh)], no_index=True)

    env_snapshot = sorted(p.relative_to(proj.env_path).as_posix() for p in Path(proj.env_path).rglob("*"))
    db_before = mgr.db.get_project_packages(proj.id)

    # 1. pyshare resolve (read-only)
    capsys.readouterr()
    assert main(["--home", str(config.home), "resolve", "cli-p2", "-f", str(wh), "--no-index", "--json"]) == 0
    res_json = json.loads(capsys.readouterr().out)
    assert res_json["total_packages"] == 2
    assert res_json["reused_from_store"] == 2

    # 2. pyshare conflicts (clean)
    assert main(["--home", str(config.home), "conflicts", "cli-p2", "-f", str(wh), "--no-index", "--json"]) == 0
    assert json.loads(capsys.readouterr().out)["ok"] is True

    # 3. pyshare graph
    assert main(["--home", str(config.home), "graph", "cli-p2", "--json"]) == 0
    g_json = json.loads(capsys.readouterr().out)
    assert {n["name"] for n in g_json["nodes"]} == {"sub-lib", "top-lib"}

    # 4. pyshare why
    assert main(["--home", str(config.home), "why", "cli-p2", "sub-lib", "--json"]) == 0
    why_json = json.loads(capsys.readouterr().out)
    assert why_json["required"] is True
    assert "top-lib==1.0.0 (sub-lib==1.0.0)" in why_json["chains"][0]

    # 5. pyshare lock --check & pyshare lock
    assert main(["--home", str(config.home), "lock", "cli-p2", "--check", "-f", str(wh), "--no-index", "--json"]) == 0
    assert json.loads(capsys.readouterr().out)["ok"] is True

    # Modify lockfile manually -> --check fails -> pyshare lock repairs ONLY lockfile
    lock_file = Path(proj.project_dir) / LOCKFILE_FILENAME
    lock_file.write_text('{"schema_version": 2, "project": "cli-p2", "packages": []}', encoding="utf-8")
    assert main(["--home", str(config.home), "lock", "cli-p2", "--check", "-f", str(wh), "--no-index"]) == 1
    capsys.readouterr()
    assert main(["--home", str(config.home), "lock", "cli-p2", "-f", str(wh), "--no-index"]) == 0
    capsys.readouterr()
    assert main(["--home", str(config.home), "lock", "cli-p2", "--check", "-f", str(wh), "--no-index"]) == 0
    capsys.readouterr()

    # Verify read-only commands left venv & DB completely unchanged
    env_after = sorted(p.relative_to(proj.env_path).as_posix() for p in Path(proj.env_path).rglob("*"))
    assert env_after == env_snapshot
    assert [(p.store_package.name, p.store_package.version) for p in mgr.db.get_project_packages(proj.id)] == [
        (p.store_package.name, p.store_package.version) for p in db_before
    ]

    # Conflicting project reports conflict via `conflicts` without touching installed packages
    mpath = Path(proj.project_dir) / MANIFEST_FILENAME
    mdata = json.loads(mpath.read_text(encoding="utf-8"))
    mdata["dependencies"] = ["top-lib==1.0.0", "bad-dep==1.0.0"]
    mpath.write_text(json.dumps(mdata), encoding="utf-8")
    assert main(["--home", str(config.home), "conflicts", "cli-p2", "-f", str(wh), "--no-index", "--json"]) == 1
    conf_json = json.loads(capsys.readouterr().out)
    assert conf_json["ok"] is False
    assert conf_json["conflicts"][0]["package"] == "sub-lib"


def test_p2_metadata_index_caching_and_invalidation(tmp_path: Path) -> None:
    wh = tmp_path / "wh"
    whl = _build_p2_wheel(wh, "cached-pkg", "1.0.0", requires_dist=["other>=1.0"])
    cache_dir = tmp_path / "meta_cache"
    idx = MetadataIndex(cache_dir)

    m1 = idx.get_wheel_metadata(whl)
    assert m1.requires_dist == ("other>=1.0",)
    sha1 = m1.wheel_sha256
    assert (cache_dir / f"{sha1}.json").is_file()

    # Clear in-memory dict; disk cache serves m2 without needing to parse zip again
    idx._by_sha.clear()
    idx._by_file_stat.clear()
    m2 = idx.get_wheel_metadata(whl)
    assert m2 == m1

    # Rebuilding wheel invalidates cache automatically via new stat + SHA-256
    time.sleep(0.01)
    whl2 = _build_p2_wheel(wh, "cached-pkg", "1.0.0", requires_dist=["updated>=2.0"])
    assert whl2 == whl
    m3 = idx.get_wheel_metadata(whl2)
    assert m3.wheel_sha256 != sha1
    assert m3.requires_dist == ("updated>=2.0",)
