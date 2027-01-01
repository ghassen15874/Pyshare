"""Focused verification suite for PyShare P3.2b.1 Central Store Only Architecture."""

from __future__ import annotations

import json
import os
import shutil
import subprocess
import sys
import zipfile
from pathlib import Path
from unittest.mock import patch

import pytest

from pyshare.build_engine import BuildEngine
from pyshare.cli import main as cli_main
from pyshare.config import PyShareConfig
from pyshare.exceptions import StoreError, WheelError
from pyshare.gc import run_gc
from pyshare.integrity import check_integrity
from pyshare.journal import TransactionJournal, recover_pending_transactions
from pyshare.locks import LockManager, get_proc_starttime
from pyshare.project import ProjectManager
from pyshare.resolver import ResolvedPackage, acquire_temporary_wheel
from pyshare.stats import compute_storage_stats
from pyshare.wheel import compute_sha256
from tests.conftest import find_base_interpreter_for_minor, resolve_base_interpreter


def _write_fake_pip_download_result(dest_dir: Path, src_whl: Path) -> subprocess.CompletedProcess[str]:
    shutil.copy2(src_whl, dest_dir / src_whl.name)
    return subprocess.CompletedProcess(["pip", "download"], 0, stdout="", stderr="")


# ---------------------------------------------------------------------------
# 1. Store-First Reuse (Scenarios 1-5)
# ---------------------------------------------------------------------------


def test_store_reuse_avoids_acquisition_and_build(
    config: PyShareConfig, build_wheel, wheelhouse: Path, tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    """Scenarios 1 & 2: Second project reuses existing Store package without acquisition or build."""
    base_py = resolve_base_interpreter()
    whl = build_wheel("sharedlib", "1.2.3", files={"sharedlib/__init__.py": "VAL = 42\n"})
    sha = compute_sha256(whl)

    pm = ProjectManager(config)
    proj_a = pm.create_project("proj-a", project_dir=tmp_path / "pa", python=base_py)
    proj_b = pm.create_project("proj-b", project_dir=tmp_path / "pb", python=base_py)

    # Project A acquires and registers sharedlib into Store
    rec_a = pm.install(proj_a, ["sharedlib==1.2.3"], find_links=[str(wheelhouse)], no_index=True)
    assert rec_a.actions[0].store_action == "stored"
    store_pkg = pm.db.get_store_package("sharedlib", "1.2.3", "py3-none-any")
    assert store_pkg is not None

    # Project B requests sharedlib -> prove acquire_temporary_wheel and BuildEngine are NEVER called
    def _forbid_acquire(*args, **kwargs):
        raise AssertionError("acquire_temporary_wheel should not be invoked when Store satisfies package")

    monkeypatch.setattr("pyshare.project.acquire_temporary_wheel", _forbid_acquire)
    rec_b = pm.install(proj_b, ["sharedlib==1.2.3"], find_links=[str(wheelhouse)], no_index=True)
    assert rec_b.actions[0].store_action == "reused"
    assert Path(rec_b.actions[0].store_path) == Path(store_pkg.store_path)
    assert store_pkg.wheel_sha256 == sha
    assert not (config.cache_dir / "wheels").exists()
    assert not (config.cache_dir / "builds").exists()


def test_different_abi_vs_compatible_and_variant_conflict(
    config: PyShareConfig, build_wheel, wheelhouse: Path, tmp_path: Path
) -> None:
    """Scenarios 3 & 4: ABI separation & incompatible build variant rejection in Central Store."""
    cur_mm = f"{sys.version_info.major}.{sys.version_info.minor}"
    alt_mm = "3.13" if cur_mm == "3.14" else "3.14"
    cur_tag = f"cp{cur_mm.replace('.', '')}-cp{cur_mm.replace('.', '')}-linux_x86_64"
    alt_tag = f"cp{alt_mm.replace('.', '')}-cp{alt_mm.replace('.', '')}-linux_x86_64"

    build_wheel("abiext", "1.0.0", tag=cur_tag, root_is_purelib=False, files={"abiext/__init__.py": "ABI = 'cur'\n"})
    whl_alt = build_wheel("abiext", "1.0.0", tag=alt_tag, root_is_purelib=False, files={"abiext/__init__.py": "ABI = 'alt'\n"})

    base_py = resolve_base_interpreter()
    pm = ProjectManager(config)
    proj_cur = pm.create_project("proj-cur", project_dir=tmp_path / "pcur", python=base_py)
    res_cur = pm.install(proj_cur, ["abiext==1.0.0"], find_links=[str(wheelhouse)], no_index=True)
    assert res_cur.actions[0].store_action == "stored"

    alt_py = find_base_interpreter_for_minor(alt_mm)
    if alt_py is not None:
        proj_alt = pm.create_project("proj-alt", project_dir=tmp_path / "palt", python=alt_py)
        # Store has cur_tag only; alternate Python requires alt_tag -> stores distinct ABI entry
        res_alt = pm.install(proj_alt, ["abiext==1.0.0"], find_links=[str(wheelhouse)], no_index=True)
        assert res_alt.actions[0].store_action == "stored"
        assert res_alt.actions[0].tag_key != res_cur.actions[0].tag_key
        assert Path(whl_alt).is_file()

    # Variant safety (Scenario 4): different build contents with identical (name, version, tag_key) raise StoreError
    v1 = build_wheel("varpkg", "1.0.0", files={"varpkg/__init__.py": "OPT = 'A'\n"})
    pm.store.ingest_wheel(v1)
    v2_valid_wh = tmp_path / "v2wh"
    v2_valid_wh.mkdir()
    v2_valid = build_wheel(
        "varpkg",
        "1.0.0",
        files={"varpkg/__init__.py": "OPT = 'B'\n"},
        dest_dir=v2_valid_wh,
    )
    with pytest.raises(StoreError, match="Store conflict"):
        pm.store.ingest_wheel(v2_valid)


def test_deleted_store_package_not_restored_from_legacy_cache(
    config: PyShareConfig, build_wheel, wheelhouse: Path, tmp_path: Path
) -> None:
    """Scenario 5: Deliberately deleted Store package must be acquired again, never restored from legacy caches."""
    base_py = resolve_base_interpreter()
    whl = build_wheel("ephem", "2.0.0", files={"ephem/__init__.py": "LIVE = True\n"})

    # Seed decoy legacy cache/wheels and cache/builds directories with poisoned content
    legacy_wheel_cache = config.cache_dir / "wheels"
    legacy_wheel_cache.mkdir(parents=True, exist_ok=True)
    (legacy_wheel_cache / whl.name).write_bytes(b"corrupt-legacy-wheel")
    legacy_build_cache = config.cache_dir / "builds" / ("0" * 64)
    legacy_build_cache.mkdir(parents=True, exist_ok=True)
    (legacy_build_cache / whl.name).write_bytes(b"corrupt-legacy-build")

    pm = ProjectManager(config)
    proj = pm.create_project("p1", project_dir=tmp_path / "p1", python=base_py)
    pm.install(proj, ["ephem==2.0.0"], find_links=[str(wheelhouse)], no_index=True)

    # Remove project and GC Store entry deliberately
    pm.remove_project("p1")
    gc_rep = run_gc(config, pm.db)
    assert len(gc_rep.removed_packages) == 1
    assert pm.db.get_store_package("ephem", "2.0.0", "py3-none-any") is None

    # Installing again succeeds using real wheelhouse (ignoring legacy cache decoys completely!)
    proj2 = pm.create_project("p2", project_dir=tmp_path / "p2", python=base_py)
    res2 = pm.install(proj2, ["ephem==2.0.0"], find_links=[str(wheelhouse)], no_index=True)
    assert res2.actions[0].store_action == "stored"
    assert check_integrity(config, pm.db).ok


# ---------------------------------------------------------------------------
# 2. Temporary Artifact Lifecycle, Transaction Safety & Cleanup
# ---------------------------------------------------------------------------


def test_temporary_downloaded_and_sdist_wheels_deleted_after_commit_and_failure(
    config: PyShareConfig, build_wheel, tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    """Tests 7-12: Downloaded/built temporary wheels live in tmp_dir only until Store ingest completes or fails."""
    base_py = resolve_base_interpreter()
    staged_whl = build_wheel("dltemp", "0.9.0", files={"dltemp/__init__.py": "OK = 1\n"})
    sha = compute_sha256(staged_whl)

    pm = ProjectManager(config)
    proj = pm.create_project("dlproj", project_dir=tmp_path / "dlproj", python=base_py)
    env_info = pm._inspect_project_env(proj) if hasattr(pm, "_inspect_project_env") else None
    from pyshare.env import inspect_python_env

    env_info = env_info or inspect_python_env(Path(proj.env_path))

    # 1. Downloaded remote wheel -> temporary dir created in tmp_dir -> deleted immediately after context exits
    rpkg_dl = ResolvedPackage(
        name="dltemp",
        version="0.9.0",
        tag_key="py3-none-any",
        wheel_filename=staged_whl.name,
        download_url="https://example.invalid/packages/dltemp-0.9.0-py3-none-any.whl",
        sha256=sha,
        requires_dist=[],
        is_wheel=True,
        is_direct=True,
        requested_spec="dltemp==0.9.0",
    )

    def _fake_subproc_dl(cmd, **kwargs):
        if "download" in cmd:
            dest_idx = cmd.index("--dest") + 1
            return _write_fake_pip_download_result(Path(cmd[dest_idx]), staged_whl)
        if "wheel" in cmd:
            wdir_idx = cmd.index("--wheel-dir") + 1
            return _write_fake_pip_download_result(Path(cmd[wdir_idx]), staged_whl)
        raise AssertionError(f"Unexpected cmd: {cmd}")

    observed_temp_paths: list[Path] = []
    with patch("pyshare.resolver.subprocess.run", side_effect=_fake_subproc_dl):
        with acquire_temporary_wheel(rpkg_dl, env_info=env_info, config=config) as tmp_whl:
            assert tmp_whl.is_file()
            assert tmp_whl.resolve().is_relative_to(config.tmp_dir.resolve())
            assert tmp_whl.parent.name.startswith("dl-")
            observed_temp_paths.append(tmp_whl.parent)
            # Store ingestion succeeds while temporary wheel is still alive
            rec = pm.store.ingest_wheel(tmp_whl)
            assert rec.wheel_sha256 == sha
            # wheel_acquire journal exists while operation is active
            assert any(e["kind"] == "wheel_acquire" for e in TransactionJournal(config).list_entries())

    assert not observed_temp_paths[0].exists()
    assert not any(config.tmp_dir.iterdir())
    assert not TransactionJournal(config).list_entries()
    assert not (config.cache_dir / "wheels").exists()
    assert not (config.cache_dir / "builds").exists()

    # 2. Failed validation cleans temporary artifact & leaves zero partial Store registration
    bad_whl = tmp_path / "dltemp-1.0.0-py3-none-any.whl"
    bad_whl.write_bytes(b"not-a-zip-wheel")
    rpkg_bad = ResolvedPackage(
        name="dltemp",
        version="1.0.0",
        tag_key="py3-none-any",
        wheel_filename=bad_whl.name,
        download_url="https://example.invalid/packages/dltemp-1.0.0-py3-none-any.whl",
        sha256=None,
        requires_dist=[],
        is_wheel=True,
        is_direct=True,
        requested_spec="dltemp==1.0.0",
    )

    def _fake_bad_dl(cmd, **kwargs):
        dest_idx = cmd.index("--dest") + 1
        return _write_fake_pip_download_result(Path(cmd[dest_idx]), bad_whl)

    with patch("pyshare.resolver.subprocess.run", side_effect=_fake_bad_dl):
        with pytest.raises(WheelError):
            with acquire_temporary_wheel(rpkg_bad, env_info=env_info, config=config):
                pass

    assert not any(config.tmp_dir.iterdir())
    assert not TransactionJournal(config).list_entries()
    assert pm.db.get_store_package("dltemp", "1.0.0", "py3-none-any") is None

    # 3. Simulated sdist build via allow_sdist=True creates wheelbuild-* temp dir -> deleted after ingest
    sd_whl = build_wheel("sdtemp", "0.1.0", files={"sdtemp/__init__.py": "SD = 1\n"})
    rpkg_sd = ResolvedPackage(
        name="sdtemp",
        version="0.1.0",
        tag_key=None,
        wheel_filename=None,
        download_url="https://example.invalid/sdtemp-0.1.0.tar.gz",
        sha256=None,
        requires_dist=[],
        is_wheel=False,
        is_direct=True,
        requested_spec="sdtemp==0.1.0",
    )

    def _fake_sdist_wheel(cmd, **kwargs):
        wdir_idx = cmd.index("--wheel-dir") + 1
        shutil.copy2(sd_whl, Path(cmd[wdir_idx]) / sd_whl.name)
        return subprocess.CompletedProcess(cmd, 0, stdout="", stderr="")

    with patch("pyshare.resolver.subprocess.run", side_effect=_fake_sdist_wheel):
        with acquire_temporary_wheel(
            rpkg_sd, env_info=env_info, config=config, allow_sdist=True
        ) as built_tmp_whl:
            assert built_tmp_whl.parent.name.startswith("wheelbuild-")
            assert built_tmp_whl.resolve().is_relative_to(config.tmp_dir.resolve())
            pm.store.ingest_wheel(built_tmp_whl)

    assert not any(config.tmp_dir.iterdir())
    assert pm.db.get_store_package("sdtemp", "0.1.0", "py3-none-any") is not None


def test_interrupted_acquire_recovery_live_protection_and_symlink_safety(
    config: PyShareConfig, tmp_path: Path
) -> None:
    """Tests 13-16: Interrupted recovery, live process protection, external symlink & unrelated tmp safety."""
    base_py = resolve_base_interpreter()
    pm = ProjectManager(config)
    journal = TransactionJournal(config)

    # Unrelated tmp directory (not owned by PyShare) MUST NOT be removed by recovery or GC
    unrelated = config.tmp_dir / "user-notes-dir"
    unrelated.mkdir(parents=True)
    (unrelated / "keep.txt").write_text("keep", encoding="utf-8")

    # Symlink inside tmp_dir matching prefix -> external dir contents MUST NOT be traversed/deleted
    external_dir = tmp_path / "outside_victim"
    external_dir.mkdir()
    (external_dir / "precious.txt").write_text("safe", encoding="utf-8")
    evil_sym = config.tmp_dir / "dl-evil-symlink"
    evil_sym.symlink_to(external_dir)

    tx_evil = journal.begin(
        "wheel_acquire",
        "acquiring",
        {"name": "x", "version": "1", "download_dir": str(evil_sym)},
    )
    # Mark dead PID so recovery cleans it
    jp_evil = journal.path_for(tx_evil["tx_id"])
    raw = json.loads(jp_evil.read_text(encoding="utf-8"))
    raw["pid"] = 99999999
    raw["proc_starttime"] = "1"
    jp_evil.write_text(json.dumps(raw), encoding="utf-8")

    # Live acquisition owned by active process MUST be skipped by recovery
    live_dl = config.tmp_dir / "dl-liveprocess"
    live_dl.mkdir()
    (live_dl / "active.whl").write_bytes(b"active")
    live_proc = subprocess.Popen([str(base_py), "-c", "import time; time.sleep(10)"])
    try:
        tx_live = journal.begin(
            "wheel_acquire",
            "acquiring",
            {"name": "y", "version": "1", "download_dir": str(live_dl)},
        )
        jp_live = journal.path_for(tx_live["tx_id"])
        raw_live = json.loads(jp_live.read_text(encoding="utf-8"))
        raw_live["pid"] = live_proc.pid
        raw_live["proc_starttime"] = get_proc_starttime(live_proc.pid)
        jp_live.write_text(json.dumps(raw_live), encoding="utf-8")

        rep = recover_pending_transactions(config, pm.db)
        assert rep.ok
        assert not evil_sym.exists() and not evil_sym.is_symlink()
        assert (external_dir / "precious.txt").is_file()
        assert (unrelated / "keep.txt").is_file()
        assert (live_dl / "active.whl").is_file()
    finally:
        live_proc.terminate()
        live_proc.wait(timeout=2.0)

    # Now live_proc exited -> recovery cleans dead dl-liveprocess cleanly while keeping unrelated dir
    rep2 = recover_pending_transactions(config, pm.db)
    assert rep2.ok
    assert not live_dl.exists()
    assert (unrelated / "keep.txt").is_file()


# ---------------------------------------------------------------------------
# 3. Standalone `pyshare build` Behavior & Lock Ordering Integrity
# ---------------------------------------------------------------------------


def test_standalone_build_retains_output_cleans_internal_staging_and_no_isolation(
    config: PyShareConfig, tmp_path: Path
) -> None:
    """Tests 19-20 & 23-27: Repeat standalone builds leave zero internal caches and respect --no-isolation."""
    base_py = resolve_base_interpreter()
    src = tmp_path / "sb_pkg"
    (src / "sbmod").mkdir(parents=True)
    (src / "sbmod" / "__init__.py").write_text("X = 1\n", encoding="utf-8")
    (src / "be").mkdir()
    (src / "be" / "sb_be.py").write_text(
        '''
import base64, hashlib, io, tarfile, zipfile
from pathlib import Path

def _b64(b):
    return base64.urlsafe_b64encode(hashlib.sha256(b).digest()).rstrip(b"=").decode()

def build_wheel(wheel_directory, config_settings=None, metadata_directory=None):
    name = "sb_pkg-0.1.0-py3-none-any.whl"
    di = "sb_pkg-0.1.0.dist-info"
    files = {
        "sbmod/__init__.py": Path("sbmod/__init__.py").read_bytes(),
        f"{di}/METADATA": b"Metadata-Version: 2.1\\nName: sb_pkg\\nVersion: 0.1.0\\n",
        f"{di}/WHEEL": b"Wheel-Version: 1.0\\nGenerator: sb\\nRoot-Is-Purelib: true\\nTag: py3-none-any\\n",
    }
    rec = [f"{k},sha256={_b64(v)},{len(v)}" for k, v in files.items()] + [f"{di}/RECORD,,"]
    files[f"{di}/RECORD"] = ("\\n".join(rec) + "\\n").encode()
    with zipfile.ZipFile(Path(wheel_directory) / name, "w") as zf:
        for k, v in files.items():
            zf.writestr(k, v)
    return name

def build_sdist(sdist_directory, config_settings=None):
    name = "sb_pkg-0.1.0.tar.gz"
    with tarfile.open(Path(sdist_directory) / name, "w:gz") as tf:
        for rel in ("pyproject.toml", "sbmod/__init__.py", "be/sb_be.py"):
            b = Path(rel).read_bytes()
            ti = tarfile.TarInfo(f"sb_pkg-0.1.0/{rel}")
            ti.size = len(b)
            tf.addfile(ti, io.BytesIO(b))
    return name
''',
        encoding="utf-8",
    )
    (src / "pyproject.toml").write_text(
        '[build-system]\nrequires = []\nbuild-backend = "sb_be"\nbackend-path = ["be"]\n',
        encoding="utf-8",
    )

    engine = BuildEngine(config)
    out1 = tmp_path / "dist_1"
    out2 = tmp_path / "dist_2"
    r1 = engine.build(src, out_dir=out1, target_python=base_py)
    r2 = engine.build(src, out_dir=out2, target_python=base_py)
    r_sd = engine.build(src, out_dir=out2, target_python=base_py, artifact_kind="sdist")
    r_ni = engine.build(src, out_dir=tmp_path / "dist_ni", target_python=base_py, isolated=False)

    assert r1.artifact_path.is_file()
    assert r2.artifact_path.is_file()
    assert r_sd.artifact_path.is_file()
    assert r_ni.artifact_path.is_file() and r_ni.isolated is False
    assert not hasattr(r1, "cache_hit")
    assert not hasattr(r1, "cache_path")
    assert not (config.cache_dir / "builds").exists()
    assert not (config.cache_dir / "wheels").exists()
    assert list(config.tmp_dir.iterdir()) == []
    assert "cache" not in " ".join(os.listdir(config.home)).lower() or list(config.cache_dir.iterdir()) == [config.tmp_dir]

    # Obsolete build_cache lock was removed cleanly while store & registry locks remain intact
    lm = LockManager(config)
    assert not hasattr(lm, "build_cache_lock")

    # Help text must not falsely advertise persistent build/wheel caches
    from pyshare.cli import build_parser

    parser = build_parser()
    subparsers = [a for a in parser._actions if hasattr(a, "choices") and isinstance(a.choices, dict)][0].choices
    build_help = subparsers["build"].format_help()
    gc_help = subparsers["gc"].format_help()
    assert "--no-cache" not in build_help
    assert "bypasses build cache" not in build_help.lower()
    assert "wheel cache" not in gc_help.lower()


# ---------------------------------------------------------------------------
# 4. P3.2b.1 Targeted Acceptance Fixes (F-01, F-03, F-04 & Edge Regressions)
# ---------------------------------------------------------------------------


def test_f01_store_first_sha256_integrity_and_lockfile_enforcement(
    config: PyShareConfig, build_wheel, tmp_path: Path
) -> None:
    """F-01: Matching SHA-256 reuses Store; mismatch across wheelhouses/indexes is rejected without overwriting Store."""
    from pyshare.exceptions import IntegrityError, LockfileError
    from pyshare.config import LOCKFILE_FILENAME, STORE_META_FILENAME

    base_py = resolve_base_interpreter()
    wh_a = tmp_path / "wh_a"
    wh_b = tmp_path / "wh_b"
    whl_a = build_wheel("hashchk", "1.0.0", files={"hashchk/__init__.py": "SRC = 'A'\n"}, dest_dir=wh_a)
    whl_b = build_wheel("hashchk", "1.0.0", files={"hashchk/__init__.py": "SRC = 'B'\n"}, dest_dir=wh_b)
    sha_a = compute_sha256(whl_a)
    sha_b = compute_sha256(whl_b)
    assert sha_a != sha_b

    pm = ProjectManager(config)
    pa = pm.create_project("proj-hash-a", project_dir=tmp_path / "pha", python=base_py)
    res_a = pm.install(pa, ["hashchk==1.0.0"], find_links=[str(wh_a)], no_index=True)
    assert res_a.actions[0].store_action == "stored"
    sp_before = pm.db.get_store_package("hashchk", "1.0.0", "py3-none-any")
    assert sp_before is not None and sp_before.wheel_sha256 == sha_a

    # 1. Matching SHA-256 -> reuses Store cleanly
    pb_ok = pm.create_project("proj-hash-ok", project_dir=tmp_path / "phok", python=base_py)
    res_ok = pm.install(pb_ok, ["hashchk==1.0.0"], find_links=[str(wh_a)], no_index=True)
    assert res_ok.actions[0].store_action == "reused"

    # 2. Mismatching wheel SHA-256 from wh_b -> raises StoreError (never silently reuses A or overwrites Store!)
    pb_bad = pm.create_project("proj-hash-bad", project_dir=tmp_path / "phbad", python=base_py)
    with pytest.raises(StoreError, match="Store conflict"):
        pm.install(pb_bad, ["hashchk==1.0.0"], find_links=[str(wh_b)], no_index=True)

    # Also verify BuildEngine build-dependency Store-first check rejects mismatching build-dep SHA-256
    src_bd = tmp_path / "bd_conflict_src"
    src_bd.mkdir()
    (src_bd / "pyproject.toml").write_text(
        '[build-system]\nrequires = ["hashchk==1.0.0"]\nbuild-backend = "hashchk"\n',
        encoding="utf-8",
    )
    with pytest.raises(StoreError, match="Store conflict"):
        BuildEngine(config, db=pm.db, store=pm.store).build(
            src_bd,
            out_dir=tmp_path / "bd_out",
            target_python=base_py,
            find_links=[str(wh_b)],
            no_index=True,
        )

    # Confirm Store contents & sha256 remain strictly unchanged ('A')
    sp_after = pm.db.get_store_package("hashchk", "1.0.0", "py3-none-any")
    assert sp_after is not None and sp_after.wheel_sha256 == sha_a
    assert "SRC = 'A'" in (Path(sp_after.store_path) / "files" / "hashchk" / "__init__.py").read_text(encoding="utf-8")
    assert check_integrity(config, pm.db).ok

    # 3. No expected SHA-256 supplied -> preserves existing Store-first reuse semantics
    from pyshare.env import inspect_python_env

    env_tags = inspect_python_env(Path(pa.env_path)).supported_tags
    reused_no_sha = pm.store.find_compatible("hashchk", "1.0.0", env_tags, verify=True, expected_sha256=None)
    assert reused_no_sha is not None and reused_no_sha.wheel_sha256 == sha_a

    # 4. Lockfile-pinned hash mismatch rejected strictly (both digest-tampered and re-digested v2)
    from pyshare.lockfile import _compute_v2_lock_digest

    lf_path = Path(pb_ok.project_dir) / LOCKFILE_FILENAME
    lf_data = json.loads(lf_path.read_text(encoding="utf-8"))
    lf_data["packages"][0]["wheel_sha256"] = sha_b
    lf_path.write_text(json.dumps(lf_data, indent=2), encoding="utf-8")
    with pytest.raises(LockfileError, match="integrity digest mismatch"):
        pm.install(pb_ok, locked=True)

    lf_data["lock_sha256"] = _compute_v2_lock_digest(lf_data)
    lf_path.write_text(json.dumps(lf_data, indent=2), encoding="utf-8")
    with pytest.raises(LockfileError, match="checksum mismatch"):
        pm.install(pb_ok, locked=True)

    # 5. Tampered .pyshare-meta.json wheel_sha256 is caught even if DB hash matches expected_sha256
    meta_file = Path(sp_after.store_path) / STORE_META_FILENAME
    os.chmod(sp_after.store_path, 0o755)
    os.chmod(meta_file, 0o644)
    meta_json = json.loads(meta_file.read_text(encoding="utf-8"))
    meta_json["wheel_sha256"] = sha_b
    meta_file.write_text(json.dumps(meta_json, indent=2), encoding="utf-8")
    os.chmod(meta_file, 0o444)
    os.chmod(sp_after.store_path, 0o555)
    with pytest.raises(IntegrityError, match="wheel_sha256 mismatch"):
        pm.store.find_compatible("hashchk", "1.0.0", env_tags, verify=True, expected_sha256=sha_a)


def test_f03_post_commit_crash_recovery_concurrent_gc_and_nested_symlink_safety(
    config: PyShareConfig, build_wheel, tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    """F-03: Crash after Store commit, gc_shared during cleanup, 0o700 tmp_dir, nested symlinks, and failed cleanup journal retention."""
    import stat as stat_mod
    from pyshare.env import inspect_python_env
    from pyshare.exceptions import LockTimeoutError
    from pyshare.journal import remove_owned_tmp_path

    # 1. config.tmp_dir is enforced 0o700
    assert stat_mod.S_IMODE(config.tmp_dir.stat().st_mode) == 0o700

    base_py = resolve_base_interpreter()
    pm = ProjectManager(config)
    proj = pm.create_project("crash-post", project_dir=tmp_path / "cp", python=base_py)
    env_info = inspect_python_env(Path(proj.env_path))

    # 2. Simulate crash immediately after store.ingest_wheel() commits, before dl-* & journal cleanup
    whl = build_wheel("postcommit", "1.0.0", files={"postcommit/__init__.py": "PC = 1\n"})
    dl_dir = config.tmp_dir / "dl-crashed999"
    dl_dir.mkdir(parents=True)
    staged_whl = dl_dir / whl.name
    shutil.copy2(whl, staged_whl)
    rec = pm.store.ingest_wheel(staged_whl)

    journal = TransactionJournal(config)
    tx = journal.begin(
        "wheel_acquire",
        "staged",
        {"name": "postcommit", "version": "1.0.0", "download_dir": str(dl_dir), "wheel_path": str(staged_whl)},
    )
    jp = journal.path_for(tx["tx_id"])
    raw = json.loads(jp.read_text(encoding="utf-8"))
    raw["pid"] = 99999999
    raw["proc_starttime"] = "1"
    jp.write_text(json.dumps(raw), encoding="utf-8")

    rep = recover_pending_transactions(config, pm.db)
    assert rep.ok
    assert not dl_dir.exists()
    assert not journal.list_entries()
    # Committed Store entry survived intact and passes verification
    pm.store.verify_entry(rec, verify_hashes=True, verify_permissions=True)

    # 3. Lock protection stays active during acquire_temporary_wheel cleanup (`gc_shared` held in finally)
    rpkg = ResolvedPackage(
        name="postcommit",
        version="1.0.0",
        tag_key="py3-none-any",
        wheel_filename=whl.name,
        download_url="https://example.invalid/postcommit-1.0.0-py3-none-any.whl",
        sha256=compute_sha256(whl),
        requires_dist=[],
        is_wheel=True,
        is_direct=True,
        requested_spec="postcommit==1.0.0",
    )

    cleanup_lock_blocked: list[bool] = []
    real_remove = remove_owned_tmp_path

    def _spy_remove(tmp_dir, candidate, *, prefixes, ignore_errors=False):
        # Test non-blocking gc_exclusive from a worker thread while current process is inside finally cleanup
        import threading

        res_box: list[bool] = []

        def _try_gc():
            try:
                with LockManager(config).gc_exclusive(operation="probe_gc", blocking=False):
                    res_box.append(False)
            except LockTimeoutError:
                res_box.append(True)

        t = threading.Thread(target=_try_gc)
        t.start()
        t.join(timeout=5.0)
        cleanup_lock_blocked.extend(res_box)
        return real_remove(tmp_dir, candidate, prefixes=prefixes, ignore_errors=ignore_errors)

    def _fake_dl(cmd, **kwargs):
        dest_idx = cmd.index("--dest") + 1
        shutil.copy2(whl, Path(cmd[dest_idx]) / whl.name)
        return subprocess.CompletedProcess(cmd, 0, stdout="", stderr="")

    with patch("pyshare.resolver.subprocess.run", side_effect=_fake_dl):
        with patch("pyshare.resolver.remove_owned_tmp_path", side_effect=_spy_remove):
            with acquire_temporary_wheel(rpkg, env_info=env_info, config=config):
                pass
    assert cleanup_lock_blocked == [True]
    assert not journal.list_entries()

    # 4. Nested symlink + read-only 0o555 subdir inside dl-* never traverses external directory
    ext_dir = tmp_path / "external_nested_victim"
    ext_dir.mkdir()
    (ext_dir / "keep.txt").write_text("intact", encoding="utf-8")
    nested_dl = config.tmp_dir / "dl-nested-ro"
    sub_ro = nested_dl / "sub" / "ro"
    sub_ro.mkdir(parents=True)
    (sub_ro / "link_out").symlink_to(ext_dir)
    os.chmod(sub_ro, 0o555)
    os.chmod(nested_dl / "sub", 0o555)
    removed, is_owned = remove_owned_tmp_path(config.tmp_dir, nested_dl, prefixes=("dl-",))
    assert removed and is_owned
    assert not nested_dl.exists()
    assert (ext_dir / "keep.txt").read_text(encoding="utf-8") == "intact"

    # 5. Cleanup failure preserves journal cleanly for later recovery
    monkeypatch.setattr(
        "pyshare.resolver.remove_owned_tmp_path",
        lambda *_a, **_k: (_ for _ in ()).throw(PermissionError("simulated eperm")),
    )
    with patch("pyshare.resolver.subprocess.run", side_effect=_fake_dl):
        with pytest.raises(WheelError, match="Failed cleaning temporary acquisition"):
            with acquire_temporary_wheel(rpkg, env_info=env_info, config=config):
                pass
    leftover_journals = [e for e in journal.list_entries() if e["kind"] == "wheel_acquire"]
    assert len(leftover_journals) == 1
    monkeypatch.undo()
    # Mark leftover journal dead and recover cleanly
    jp2 = journal.path_for(leftover_journals[0]["tx_id"])
    r2 = json.loads(jp2.read_text(encoding="utf-8"))
    r2["pid"] = 99999999
    r2["proc_starttime"] = "1"
    jp2.write_text(json.dumps(r2), encoding="utf-8")
    assert recover_pending_transactions(config, pm.db).ok
    assert not journal.list_entries()


def test_f04_uninstall_tag_compatibility_and_file_url_safety(
    config: PyShareConfig, build_wheel, tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    """F-04 & Section 6: uninstall rejects incompatible re-ingested tags; file:// wheels untouched; missing file:// safe."""
    from pyshare.exceptions import CompatibilityError, DependencyResolutionError
    from pyshare.env import inspect_python_env

    base_py = resolve_base_interpreter()
    wh = tmp_path / "f04_wh"
    whl_keep = build_wheel("keepme", "1.0.0", files={"keepme/__init__.py": "K = 1\n"}, dest_dir=wh)
    whl_drop = build_wheel("dropme", "1.0.0", files={"dropme/__init__.py": "D = 1\n"}, dest_dir=wh)
    keep_sha_before = compute_sha256(whl_keep)
    keep_inode_before = whl_keep.stat().st_ino

    pm = ProjectManager(config)
    proj = pm.create_project("uninst-tag", project_dir=tmp_path / "utag", python=base_py)
    pm.install(proj, ["keepme==1.0.0", "dropme==1.0.0"], find_links=[str(wh)], no_index=True)

    # Caller-owned file:// wheel in external wheelhouse MUST still exist and be completely unmodified
    assert whl_keep.is_file()
    assert compute_sha256(whl_keep) == keep_sha_before
    assert whl_keep.stat().st_ino == keep_inode_before
    assert whl_drop.is_file()

    # Missing file:// wheel path fails safely without deleting anything in external dir
    env_info = inspect_python_env(Path(proj.env_path))
    missing_url = (wh / "missing-1.0.0-py3-none-any.whl").as_uri()
    missing_pkg = ResolvedPackage(
        name="missing",
        version="1.0.0",
        tag_key="py3-none-any",
        wheel_filename="missing-1.0.0-py3-none-any.whl",
        download_url=missing_url,
        sha256=None,
        requires_dist=[],
        is_wheel=True,
        is_direct=True,
        requested_spec="missing==1.0.0",
    )
    with pytest.raises(DependencyResolutionError):
        with acquire_temporary_wheel(missing_pkg, env_info=env_info, config=config):
            pass
    assert whl_keep.is_file()
    assert not any(config.tmp_dir.iterdir())

    # Simulate uninstall re-resolving keepme to an ABI-incompatible Store wheel (should raise CompatibilityError cleanly)
    bad_whl_dir = tmp_path / "bad_tag_wh"
    bad_whl = build_wheel(
        "otherkeep",
        "1.0.0",
        tag="cp399-cp399-win_amd64",
        root_is_purelib=False,
        files={"otherkeep/__init__.py": "BAD = 1\n"},
        dest_dir=bad_whl_dir,
    )
    bad_rec = pm.store.ingest_wheel(bad_whl)
    monkeypatch.setattr("pyshare.project.PackageStore.find_compatible", lambda *a, **kw: None)
    monkeypatch.setattr(
        "pyshare.project.resolve_dependencies",
        lambda *a, **kw: [
            ResolvedPackage(
                name="otherkeep",
                version="1.0.0",
                tag_key="cp399-cp399-win_amd64",
                wheel_filename=bad_whl.name,
                download_url=bad_whl.as_uri(),
                sha256=bad_rec.wheel_sha256,
                requires_dist=[],
                is_wheel=True,
                is_direct=True,
                requested_spec="otherkeep==1.0.0",
            )
        ],
    )
    with pytest.raises(CompatibilityError, match="not compatible"):
        pm.uninstall(proj, ["dropme"])

    # Existing project packages preserved cleanly after rejected uninstall
    installed_names = {pp.store_package.name for pp in pm.db.get_project_packages(proj.id)}
    assert installed_names == {"keepme", "dropme"}


# ---------------------------------------------------------------------------
# 5. PF-01 & PF-02 Final Conditional Fixes
# ---------------------------------------------------------------------------


def _make_dummy_sdist(out_dir: Path, name: str, version: str, body: str = "VER = 1\n") -> Path:
    import io
    import tarfile

    out_dir.mkdir(parents=True, exist_ok=True)
    archive = out_dir / f"{name}-{version}.tar.gz"
    content = body.encode("utf-8")
    with tarfile.open(archive, "w:gz") as tf:
        ti = tarfile.TarInfo(f"{name}-{version}/mod.py")
        ti.size = len(content)
        tf.addfile(ti, io.BytesIO(content))
    return archive


def test_pf01_sdist_vs_wheel_hash_semantics_and_provenance(
    config: PyShareConfig, build_wheel, tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    """PF-01: Distinct sdist vs wheel hashes; pre-build sdist validation; unpinned vs pinned Store provenance."""
    from pyshare.config import LOCKFILE_FILENAME
    from pyshare.env import inspect_python_env
    from pyshare.exceptions import LockfileError
    from pyshare.resolver import resolve_dependencies, resolve_plan

    base_py = resolve_base_interpreter()
    sdist_dir = tmp_path / "sdists"
    sdist_path = _make_dummy_sdist(sdist_dir, "srcpkg", "1.0.0", body="V = 1\n")
    sdist_sha = compute_sha256(sdist_path)

    whl_dir_1 = tmp_path / "built_1"
    built_whl_1 = build_wheel("srcpkg", "1.0.0", files={"srcpkg/__init__.py": "BUILD = 1\n"}, dest_dir=whl_dir_1)
    whl_sha_1 = compute_sha256(built_whl_1)

    whl_dir_2 = tmp_path / "built_2"
    built_whl_2 = build_wheel("srcpkg", "1.0.0", files={"srcpkg/__init__.py": "BUILD = 2\n"}, dest_dir=whl_dir_2)
    whl_sha_2 = compute_sha256(built_whl_2)
    assert len({sdist_sha, whl_sha_1, whl_sha_2}) == 3

    # 1. pip report parsing must put sdist hash into sdist_sha256 and keep sha256=None
    pm = ProjectManager(config)
    proj = pm.create_project("pf01-proj", project_dir=tmp_path / "pf01p", python=base_py)
    env_info = inspect_python_env(Path(proj.env_path))

    report_payload = {
        "install": [
            {
                "metadata": {"name": "srcpkg", "version": "1.0.0", "requires_dist": []},
                "download_info": {
                    "url": "https://example.invalid/packages/srcpkg-1.0.0.tar.gz",
                    "archive_info": {"hashes": {"sha256": sdist_sha}},
                },
                "requested": True,
            }
        ]
    }

    real_subproc_run = subprocess.run

    def _fake_pip_report_and_build(cmd, **kwargs):
        if "-m" not in cmd or "pip" not in cmd:
            return real_subproc_run(cmd, **kwargs)
        if "--report" in cmd:
            rep_file = Path(cmd[cmd.index("--report") + 1])
            rep_file.write_text(json.dumps(report_payload), encoding="utf-8")
            return subprocess.CompletedProcess(cmd, 0, stdout="", stderr="")
        if "download" in cmd:
            dest = Path(cmd[cmd.index("--dest") + 1])
            shutil.copy2(sdist_path, dest / sdist_path.name)
            return subprocess.CompletedProcess(cmd, 0, stdout="", stderr="")
        if "wheel" in cmd:
            wdir = Path(cmd[cmd.index("--wheel-dir") + 1])
            shutil.copy2(built_whl_1, wdir / built_whl_1.name)
            return subprocess.CompletedProcess(cmd, 0, stdout="", stderr="")
        raise AssertionError(f"Unexpected cmd: {cmd}")

    with patch("pyshare.resolver.subprocess.run", side_effect=_fake_pip_report_and_build):
        resolved_sdist = resolve_dependencies(
            ["srcpkg==1.0.0"], env_info=env_info, config=config, allow_sdist=True, resolver="pip"
        )
    assert len(resolved_sdist) == 1
    assert resolved_sdist[0].is_wheel is False
    assert resolved_sdist[0].sha256 is None
    assert resolved_sdist[0].expected_wheel_sha256 is None
    assert resolved_sdist[0].sdist_sha256 == sdist_sha
    assert resolved_sdist[0].expected_sdist_sha256 == sdist_sha

    # 2. Invalid/mismatching SDist digest MUST fail BEFORE invoking `pip wheel`
    wheel_invoked: list[str] = []

    def _spy_bad_sdist_dl(cmd, **kwargs):
        if "download" in cmd:
            dest = Path(cmd[cmd.index("--dest") + 1])
            bad_sd = dest / sdist_path.name
            bad_sd.write_bytes(b"tampered-sdist-bytes")
            return subprocess.CompletedProcess(cmd, 0, stdout="", stderr="")
        if "wheel" in cmd:
            wheel_invoked.append("wheel")
            raise AssertionError("pip wheel must NOT execute when sdist digest fails")
        raise AssertionError(f"Unexpected cmd: {cmd}")

    with patch("pyshare.resolver.subprocess.run", side_effect=_spy_bad_sdist_dl):
        with pytest.raises(WheelError, match="Downloaded sdist checksum mismatch"):
            with acquire_temporary_wheel(resolved_sdist[0], env_info=env_info, config=config, allow_sdist=True):
                pass
    assert not wheel_invoked
    assert list(config.tmp_dir.iterdir()) == []

    # Invalid local file:// sdist digest also rejected before pip wheel
    bad_local_rpkg = ResolvedPackage(
        name="srcpkg",
        version="1.0.0",
        tag_key=None,
        wheel_filename=None,
        download_url=sdist_path.as_uri(),
        sha256=None,
        sdist_sha256="0" * 64,
        requires_dist=[],
        is_wheel=False,
        is_direct=True,
        requested_spec="srcpkg==1.0.0",
    )
    with pytest.raises(WheelError, match="SDist checksum mismatch"):
        with acquire_temporary_wheel(bad_local_rpkg, env_info=env_info, config=config, allow_sdist=True):
            pass

    # 3. Full allow_sdist=True install with pinned sdist hash: verifies sdist, builds wheel, ingests into Store, deletes temp dir
    with patch("pyshare.resolver.subprocess.run", side_effect=_fake_pip_report_and_build):
        res_install = pm.install(proj, ["srcpkg==1.0.0"], allow_sdist=True, resolver="pip")
    assert res_install.actions[0].store_action == "stored"
    stored = pm.db.get_store_package("srcpkg", "1.0.0", "py3-none-any")
    assert stored is not None and stored.wheel_sha256 == whl_sha_1
    assert list(config.tmp_dir.iterdir()) == []

    # Lockfile pinned the built wheel_sha256 -> tampering lockfile rejects --locked
    lf_path = Path(proj.project_dir) / LOCKFILE_FILENAME
    assert json.loads(lf_path.read_text(encoding="utf-8"))["packages"][0]["wheel_sha256"] == whl_sha_1
    lf_bad = json.loads(lf_path.read_text(encoding="utf-8"))
    lf_bad["packages"][0]["wheel_sha256"] = whl_sha_2
    lf_path.write_text(json.dumps(lf_bad, indent=2), encoding="utf-8")
    with pytest.raises(LockfileError):
        pm.install(proj, locked=True)

    # 4. Existing Store wheel + UNPINNED sdist: reuses Store directly with ZERO network download or build
    proj_unpinned = pm.create_project("pf01-unpin", project_dir=tmp_path / "pf01unpin", python=base_py)
    unpinned_report = {
        "install": [
            {
                "metadata": {"name": "srcpkg", "version": "1.0.0", "requires_dist": []},
                "download_info": {"url": "https://example.invalid/packages/srcpkg-1.0.0.tar.gz"},
                "requested": True,
            }
        ]
    }

    def _only_report_subproc(cmd, **kwargs):
        if "-m" not in cmd or "pip" not in cmd:
            return real_subproc_run(cmd, **kwargs)
        if "--report" in cmd:
            rep_file = Path(cmd[cmd.index("--report") + 1])
            rep_file.write_text(json.dumps(unpinned_report), encoding="utf-8")
            return subprocess.CompletedProcess(cmd, 0, stdout="", stderr="")
        raise AssertionError(f"Unpinned sdist should reuse existing Store without download/wheel: {cmd}")

    with patch("pyshare.resolver.subprocess.run", side_effect=_only_report_subproc):
        res_unpinned = pm.install(proj_unpinned, ["srcpkg==1.0.0"], allow_sdist=True, resolver="pip")
    assert res_unpinned.actions[0].store_action == "reused"

    # 5. Existing Store wheel + PINNED sdist digest:
    #    Provenance cannot be assumed from Store alone -> resolve_plan marks to_acquire (not reused_from_store),
    #    and if sdist builds a different wheel_sha256 (whl_2 != whl_1), Store conflict rejects overwrite cleanly;
    #    if sdist builds identical wheel_sha256 (whl_1), verified ingest returns existing Store safely!
    with patch("pyshare.resolver.subprocess.run", side_effect=_fake_pip_report_and_build):
        plan_pinned = resolve_plan(
            project_name="pf01-plan",
            requirements=["srcpkg==1.0.0"],
            env_info=env_info,
            config=config,
            store=pm.store,
            allow_sdist=True,
            resolver="pip",
        )
    assert len(plan_pinned.reused_from_store) == 0
    assert len(plan_pinned.to_acquire) == 1

    proj_pinned_conflict = pm.create_project("pf01-pconf", project_dir=tmp_path / "pf01pconf", python=base_py)

    def _fake_diff_build(cmd, **kwargs):
        if "-m" not in cmd or "pip" not in cmd:
            return real_subproc_run(cmd, **kwargs)
        if "--report" in cmd:
            rep_file = Path(cmd[cmd.index("--report") + 1])
            rep_file.write_text(json.dumps(report_payload), encoding="utf-8")
            return subprocess.CompletedProcess(cmd, 0, stdout="", stderr="")
        if "download" in cmd:
            dest = Path(cmd[cmd.index("--dest") + 1])
            shutil.copy2(sdist_path, dest / sdist_path.name)
            return subprocess.CompletedProcess(cmd, 0, stdout="", stderr="")
        if "wheel" in cmd:
            wdir = Path(cmd[cmd.index("--wheel-dir") + 1])
            shutil.copy2(built_whl_2, wdir / built_whl_2.name)
            return subprocess.CompletedProcess(cmd, 0, stdout="", stderr="")
        raise AssertionError(f"Unexpected cmd: {cmd}")

    with patch("pyshare.resolver.subprocess.run", side_effect=_fake_diff_build):
        with pytest.raises(StoreError, match="Store conflict"):
            pm.install(proj_pinned_conflict, ["srcpkg==1.0.0"], allow_sdist=True, resolver="pip")
    # Existing Store content remains whl_sha_1
    assert pm.db.get_store_package("srcpkg", "1.0.0", "py3-none-any").wheel_sha256 == whl_sha_1

    # Same built wheel sha succeeds cleanly on pinned sdist re-verify
    proj_pinned_ok = pm.create_project("pf01-pok", project_dir=tmp_path / "pf01pok", python=base_py)
    with patch("pyshare.resolver.subprocess.run", side_effect=_fake_pip_report_and_build):
        res_pok = pm.install(proj_pinned_ok, ["srcpkg==1.0.0"], allow_sdist=True, resolver="pip")
    assert res_pok.actions[0].store_action == "stored"


def test_pf02_ensure_dirs_rejects_symlinks_and_preserves_external_targets(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    """PF-02: Symlinked private dirs rejected without chmodding targets; valid dirs & contents preserved safely."""
    import stat as stat_mod
    from pyshare.config import get_config
    from pyshare.exceptions import ConfigError

    # 1. Missing directories created safely with 0o700 on private dirs and existing contents preserved on repeat
    good_home = tmp_path / "good_home"
    good_cfg = get_config(good_home)
    good_cfg.ensure_dirs()
    for pdir in (good_cfg.locks_dir, good_cfg.journal_dir, good_cfg.tmp_dir):
        assert pdir.is_dir() and not pdir.is_symlink()
        assert stat_mod.S_IMODE(pdir.stat().st_mode) == 0o700

    # Place sentinel files inside private and non-private dirs; ensure repeated ensure_dirs preserves files & Store perms
    sentinel_tmp = good_cfg.tmp_dir / "keep-file.txt"
    sentinel_tmp.write_text("keep", encoding="utf-8")
    unrelated_store_sub = good_cfg.store_dir / "sub_keep"
    unrelated_store_sub.mkdir()
    os.chmod(unrelated_store_sub, 0o755)
    os.chmod(good_cfg.tmp_dir, 0o755)

    good_cfg.ensure_dirs()
    assert sentinel_tmp.read_text(encoding="utf-8") == "keep"
    assert stat_mod.S_IMODE(good_cfg.tmp_dir.stat().st_mode) == 0o700
    assert stat_mod.S_IMODE(unrelated_store_sub.stat().st_mode) == 0o755

    # 2. Reject final-component symlinks for tmp_dir, locks_dir, and journal_dir WITHOUT modifying target mode
    for rel_sub, label in (
        (("cache", "tmp"), "tmp_dir"),
        (("registry", "locks"), "locks_dir"),
        (("registry", "journal"), "journal_dir"),
    ):
        ext_target = tmp_path / f"ext_{label}"
        ext_target.mkdir()
        os.chmod(ext_target, 0o755)

        h = tmp_path / f"h_{label}"
        cfg = get_config(h)
        parent_dir = h / rel_sub[0]
        parent_dir.mkdir(parents=True)
        (parent_dir / rel_sub[1]).symlink_to(ext_target)

        with pytest.raises(ConfigError) as exc_info:
            cfg.ensure_dirs()
        msg = str(exc_info.value)
        assert label in msg
        assert str(ext_target) not in msg  # Error must not expose sensitive external target path
        assert stat_mod.S_IMODE(ext_target.stat().st_mode) == 0o755

    # 3. Parent directory symlink (`cache -> ext`) also rejected safely
    ext_cache_parent = tmp_path / "ext_cache_parent"
    ext_cache_parent.mkdir()
    os.chmod(ext_cache_parent, 0o755)
    h_p = tmp_path / "h_parent_sym"
    h_p.mkdir()
    (h_p / "cache").symlink_to(ext_cache_parent)
    with pytest.raises(ConfigError, match="cache"):
        get_config(h_p).ensure_dirs()
    assert stat_mod.S_IMODE(ext_cache_parent.stat().st_mode) == 0o755

    # 4. Simulated symlink replacement race between os.lstat and os.open (O_NOFOLLOW ELOOP) raises ConfigError
    h_race = tmp_path / "h_race"
    cfg_race = get_config(h_race)
    orig_os_open = os.open

    def _race_open(path, flags, *args, **kwargs):
        if path == "tmp" and (flags & getattr(os, "O_NOFOLLOW", 0)):
            raise OSError(os.errno.ELOOP if hasattr(os, "errno") else 40, "Too many levels of symbolic links")
        return orig_os_open(path, flags, *args, **kwargs)

    monkeypatch.setattr("pyshare.config.os.open", _race_open)
    with pytest.raises(ConfigError, match="tmp_dir"):
        cfg_race.ensure_dirs()
