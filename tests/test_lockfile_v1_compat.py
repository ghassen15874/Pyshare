"""Focused regression tests for Lockfile v1 compatibility, validation, and explicit v1->v2 migration."""

from __future__ import annotations

import hashlib
import json
import os
import zipfile
from pathlib import Path

import pytest

from pyshare.cli import main
from pyshare.config import LOCKFILE_FILENAME, PyShareConfig
from pyshare.exceptions import LockfileError, StoreError
from pyshare.lockfile import load_and_validate_lockfile, validate_lockfile_payload
from pyshare.project import ProjectManager


def _mk_whl(out_dir: Path, name: str, version: str, reqs: list[str] | None = None) -> Path:
    out_dir.mkdir(parents=True, exist_ok=True)
    dn = name.replace("-", "_")
    di = f"{dn}-{version}.dist-info"
    lines = ["Metadata-Version: 2.1", f"Name: {name}", f"Version: {version}"]
    for r in reqs or []:
        lines.append(f"Requires-Dist: {r}")
    wlines = ["Wheel-Version: 1.0", "Generator: test", "Root-Is-Purelib: true", "Tag: py3-none-any"]
    p = out_dir / f"{dn}-{version}-py3-none-any.whl"
    with zipfile.ZipFile(p, "w") as zf:
        zf.writestr(f"{dn}/__init__.py", f'VER = "{version}"\n')
        zf.writestr(f"{di}/METADATA", "\n".join(lines) + "\n")
        zf.writestr(f"{di}/WHEEL", "\n".join(wlines) + "\n")
    return p


def _write_v1_for_project(mgr: ProjectManager, proj_name: str, *, local_pkg: str | None = None) -> tuple[Path, bytes]:
    proj = mgr.db.get_project(proj_name)
    links = mgr.db.get_project_packages(proj.id)
    v1_payload = {
        "schema_version": 1,
        "project": proj.name,
        "python_version": proj.python_version,
        "generated_at": "2026-12-03T06:33:07Z",
        "packages": [
            {
                "name": pp.store_package.name,
                "version": pp.store_package.version,
                "tag_key": pp.store_package.tag_key,
                "wheel_filename": pp.store_package.wheel_filename,
                "wheel_sha256": pp.store_package.wheel_sha256,
                "direct": pp.is_direct,
                "requested_spec": pp.requested_spec,
                "requires_dist": ["leaf-lib==1.0.0"] if pp.store_package.name == "top-lib" else [],
                **(
                    {"storage_mode": "local"}
                    if local_pkg and pp.store_package.name == local_pkg
                    else {}
                ),
            }
            for pp in links
        ],
    }
    lock_path = Path(proj.project_dir) / LOCKFILE_FILENAME
    raw = (json.dumps(v1_payload, indent=2) + "\n").encode("utf-8")
    lock_path.write_bytes(raw)
    return lock_path, raw


def test_valid_v1_loading_and_check_without_mutation(
    tmp_path: Path,
    monkeypatch: pytest.MonkeyPatch,
    config: PyShareConfig,
    capsys: pytest.CaptureFixture[str],
) -> None:
    monkeypatch.chdir(tmp_path)
    wh = tmp_path / "wh"
    _mk_whl(wh, "leaf-lib", "1.0.0")
    _mk_whl(wh, "top-lib", "2.0.0", ["leaf-lib==1.0.0"])

    mgr = ProjectManager(config)
    proj = mgr.create_project("v1-ok")
    mgr.install(proj, ["top-lib==2.0.0"], find_links=[str(wh)], no_index=True)

    lock_path, orig_bytes = _write_v1_for_project(mgr, "v1-ok")
    orig_sha = hashlib.sha256(orig_bytes).hexdigest()

    loaded = load_and_validate_lockfile(Path(proj.project_dir), expected_project="v1-ok")
    assert loaded.schema_version == 1
    assert any("--migrate" in w for w in loaded.warnings)

    capsys.readouterr()
    rc = main(["--home", str(config.home), "lock", "v1-ok", "--check", "-f", str(wh), "--no-index", "--json"])
    assert rc == 0
    payload = json.loads(capsys.readouterr().out)
    assert payload["ok"] is True
    assert payload["schema_version"] == 1
    assert payload["packages"] == 2
    assert any("Legacy v1" in w for w in payload["warnings"])

    # File must NOT have been silently rewritten
    assert hashlib.sha256(lock_path.read_bytes()).hexdigest() == orig_sha

    # Explicit --require-v2 rejects v1 while still leaving file untouched
    rc_req = main(["--home", str(config.home), "lock", "v1-ok", "--check", "--require-v2", "-f", str(wh), "--no-index", "--json"])
    assert rc_req == 1
    assert hashlib.sha256(lock_path.read_bytes()).hexdigest() == orig_sha


@pytest.mark.parametrize(
    ("mutator", "err_match"),
    [
        (lambda d: d.pop("python_version"), "python_version"),
        (lambda d: d.__setitem__("python_version", ""), "python_version"),
        (lambda d: d.__setitem__("generated_at", 12345), "generated_at"),
        (lambda d: d["packages"][0].pop("wheel_sha256"), "wheel_sha256"),
        (lambda d: d["packages"][0].__setitem__("wheel_sha256", 999), "wheel_sha256"),
        (lambda d: d["packages"][0].__setitem__("direct", "yes"), "direct"),
        (lambda d: d["packages"][0].__setitem__("requires_dist", "bad"), "requires_dist"),
        (lambda d: d["packages"][0].pop("name"), "missing required field 'name'"),
        (lambda d: d["packages"].append(dict(d["packages"][0])), "Duplicate package entry"),
    ],
)
def test_invalid_or_incomplete_v1_rejected_strictly(mutator, err_match: str) -> None:
    base = {
        "schema_version": 1,
        "project": "demo",
        "python_version": "3.14.10",
        "generated_at": "2026-12-03T06:33:07Z",
        "packages": [
            {
                "name": "pkg-a",
                "version": "1.0.0",
                "tag_key": "py3-none-any",
                "wheel_filename": "pkg_a-1.0.0-py3-none-any.whl",
                "wheel_sha256": "abc123",
                "direct": True,
                "requested_spec": "pkg-a==1.0.0",
                "requires_dist": ["dep-b>=1.0"],
            }
        ],
    }
    mutator(base)
    with pytest.raises(LockfileError, match=err_match):
        validate_lockfile_payload(base, expected_project="demo")


def test_v1_check_detects_checksum_tamper_and_package_drift(
    tmp_path: Path,
    monkeypatch: pytest.MonkeyPatch,
    config: PyShareConfig,
    capsys: pytest.CaptureFixture[str],
) -> None:
    monkeypatch.chdir(tmp_path)
    wh = tmp_path / "wh"
    _mk_whl(wh, "alpha", "1.0.0")
    _mk_whl(wh, "alpha", "1.1.0")

    mgr = ProjectManager(config)
    proj = mgr.create_project("v1-tamper")
    mgr.install(proj, ["alpha==1.0.0"], find_links=[str(wh)], no_index=True)

    lock_path, _ = _write_v1_for_project(mgr, "v1-tamper")
    data = json.loads(lock_path.read_text(encoding="utf-8"))
    data["packages"][0]["wheel_sha256"] = "0" * 64
    lock_path.write_text(json.dumps(data), encoding="utf-8")

    capsys.readouterr()
    rc = main(["--home", str(config.home), "lock", "v1-tamper", "--check", "-f", str(wh), "--no-index", "--json"])
    assert rc == 1
    out = json.loads(capsys.readouterr().out)
    assert out["ok"] is False
    assert any("checksum mismatch" in d for d in out["diffs"])

    # Also corrupt JSON fails check cleanly
    lock_path.write_text("{broken json", encoding="utf-8")
    rc2 = main(["--home", str(config.home), "lock", "v1-tamper", "--check", "-f", str(wh), "--no-index"])
    assert rc2 == 1


def test_explicit_v1_to_v2_migration_preserves_metadata_and_is_atomic(
    tmp_path: Path,
    monkeypatch: pytest.MonkeyPatch,
    config: PyShareConfig,
    capsys: pytest.CaptureFixture[str],
) -> None:
    monkeypatch.chdir(tmp_path)
    wh = tmp_path / "wh"
    _mk_whl(wh, "leaf-lib", "1.0.0")
    _mk_whl(wh, "top-lib", "2.0.0", ["leaf-lib==1.0.0"])

    mgr = ProjectManager(config)
    proj = mgr.create_project("v1-mig")
    mgr.install(proj, ["top-lib==2.0.0"], find_links=[str(wh)], no_index=True, local_packages=["leaf-lib"])

    lock_path, orig_v1_bytes = _write_v1_for_project(mgr, "v1-mig", local_pkg="leaf-lib")
    orig_v1_sha = hashlib.sha256(orig_v1_bytes).hexdigest()

    # 1. Simulated os.replace failure during --migrate preserves exact v1 file & zero .tmp leftovers
    orig_replace = os.replace

    def fail_replace(src, dst):
        if str(dst).endswith(LOCKFILE_FILENAME):
            raise OSError("simulated atomic replace failure")
        return orig_replace(src, dst)

    monkeypatch.setattr(os, "replace", fail_replace)
    with pytest.raises(OSError, match="simulated atomic replace failure"):
        mgr.migrate_project_lockfile(proj)
    monkeypatch.undo()
    assert hashlib.sha256(lock_path.read_bytes()).hexdigest() == orig_v1_sha
    assert [p for p in Path(proj.project_dir).iterdir() if ".tmp" in p.name] == []

    # 2. Successful explicit migration via CLI
    capsys.readouterr()
    rc = main(["--home", str(config.home), "lock", "v1-mig", "--migrate", "--json"])
    assert rc == 0
    mig_out = json.loads(capsys.readouterr().out)
    assert mig_out["migrated"] is True
    assert mig_out["schema_version"] == 2
    assert mig_out["packages"] == 2

    migrated_data = json.loads(lock_path.read_text(encoding="utf-8"))
    assert "generated_at" not in migrated_data
    by_name = {p["name"]: p for p in migrated_data["packages"]}
    assert by_name["top-lib"]["direct"] is True
    assert by_name["top-lib"]["requested_spec"] == "top-lib==2.0.0"
    assert [d["name"] for d in by_name["top-lib"]["dependencies"]] == ["leaf-lib"]
    assert by_name["leaf-lib"]["direct"] is False
    assert by_name["leaf-lib"]["storage_mode"] == "local"

    # 3. Migrated v2 passes --check --require-v2 and is deterministic & idempotent
    rc_strict = main(["--home", str(config.home), "lock", "v1-mig", "--check", "--require-v2", "-f", str(wh), "--no-index", "--json"])
    assert rc_strict == 0
    strict_out = json.loads(capsys.readouterr().out)
    assert strict_out["ok"] is True
    assert strict_out["schema_version"] == 2

    rc_idem = main(["--home", str(config.home), "lock", "v1-mig", "--migrate", "--json"])
    assert rc_idem == 0
    assert json.loads(capsys.readouterr().out)["migrated"] is False

    # Fresh lockfile generation still writes deterministic v2 cleanly
    lock_path.unlink()
    rc_gen = main(["--home", str(config.home), "lock", "v1-mig", "-f", str(wh), "--no-index", "--json"])
    assert rc_gen == 0
    assert json.loads(capsys.readouterr().out)["lock_sha256"] == migrated_data["lock_sha256"]
