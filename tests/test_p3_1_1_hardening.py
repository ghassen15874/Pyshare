"""P3.1.1 hardening tests: switch crash consistency and external virtualenv rejection."""

from __future__ import annotations

import json
import os
import shutil
import subprocess
import sys
import tempfile
import zipfile
from pathlib import Path

import pytest

from pyshare.config import LOCKFILE_FILENAME, MANIFEST_FILENAME, PYTHON_VERSION_FILENAME, PyShareConfig
from pyshare.db import RegistryDB
from pyshare.env import detect_virtualenv_cfg, probe_interpreter, resolve_virtualenv_base_candidates
from pyshare.exceptions import CompatibilityError, RecoveryError
from pyshare.integrity import check_integrity
from pyshare.journal import recover_pending_transactions
from pyshare.project import ProjectManager


def _mk_wheel(
    out_dir: Path,
    name: str,
    version: str,
    *,
    tag: str = "py3-none-any",
) -> Path:
    out_dir.mkdir(parents=True, exist_ok=True)
    dn = name.replace("-", "_")
    di = f"{dn}-{version}.dist-info"
    meta = ["Metadata-Version: 2.1", f"Name: {name}", f"Version: {version}"]
    wheel = [
        "Wheel-Version: 1.0",
        "Generator: pyshare-p311-test",
        f"Root-Is-Purelib: {'true' if tag.endswith('-none-any') else 'false'}",
        f"Tag: {tag}",
    ]
    whl = out_dir / f"{dn}-{version}-{tag}.whl"
    with zipfile.ZipFile(whl, "w") as zf:
        zf.writestr(f"{dn}/__init__.py", f'VERSION = "{version}"\nTAG = "{tag}"\n')
        zf.writestr(f"{di}/METADATA", "\n".join(meta) + "\n")
        zf.writestr(f"{di}/WHEEL", "\n".join(wheel) + "\n")
    return whl


def test_p311_crash_immediately_after_sqlite_commit_rolls_forward_idempotently(
    tmp_path: Path,
    monkeypatch: pytest.MonkeyPatch,
    config: PyShareConfig,
) -> None:
    """Crash after SQLite commit but before journal advances to committed_db MUST roll forward."""
    py313 = Path("/home/kali/.local/bin/python3.13")
    if not py313.is_file():
        pytest.fail("Expected /home/kali/.local/bin/python3.13 missing on host")

    monkeypatch.chdir(tmp_path)
    wh = tmp_path / "wh"
    _mk_wheel(wh, "native-mod", "1.0.0", tag="cp314-cp314-manylinux_2_28_x86_64")
    _mk_wheel(wh, "native-mod", "1.0.0", tag="cp313-cp313-manylinux_2_28_x86_64")

    mgr = ProjectManager(config)
    mgr.store.ingest_wheel(wh / "native_mod-1.0.0-cp313-cp313-manylinux_2_28_x86_64.whl")
    proj = mgr.create_project("crash-post-db", python=sys.executable)
    mgr.install(proj, ["native-mod==1.0.0"], find_links=[str(wh)], no_index=True)

    # Simulate hard crash immediately after apply_python_switch_atomic commits SQLite,
    # before journal.advance(tx, "committed_db") runs!
    orig_advance = mgr.journal.advance

    class SimulatedKillAfterDbCommit(BaseException):
        pass

    def crash_before_committed_journal(entry, phase, extra=None):
        if entry.get("kind") == "python_switch" and phase == "committed_db":
            raise SimulatedKillAfterDbCommit("simulated SIGKILL after SQLite COMMIT")
        return orig_advance(entry, phase, extra)

    monkeypatch.setattr(mgr.journal, "advance", crash_before_committed_journal)
    with pytest.raises(SimulatedKillAfterDbCommit):
        mgr.switch_project_python(proj, "3.13", pin=True)
    monkeypatch.setattr(mgr.journal, "advance", orig_advance)

    # Simulate process restart: open fresh DB & verify stale-PID recovery reconciles cleanly
    journals = list(config.journal_dir.glob("*.json"))
    assert len(journals) == 1
    jdata = json.loads(journals[0].read_text(encoding="utf-8"))
    assert jdata["phase"] == "updating_registry"
    tx_id = jdata["tx_id"]
    jdata["pid"] = 9999992
    journals[0].write_text(json.dumps(jdata), encoding="utf-8")

    fresh_db = RegistryDB(config)
    assert fresh_db.has_committed_transaction(tx_id) is True

    rep1 = recover_pending_transactions(config, fresh_db)
    assert rep1.ok
    assert any(a.kind == "python_switch" and a.outcome == "rolled_forward" for a in rep1.actions)
    assert list(config.journal_dir.glob("*.json")) == []

    # Idempotency: calling recovery again is a clean no-op
    rep2 = recover_pending_transactions(config, fresh_db)
    assert rep2.ok
    assert rep2.actions == []

    # DB, filesystem, manifest, lockfile, .python-version, and runtime import all agree on 3.13!
    reconciled = fresh_db.get_project("crash-post-db")
    assert reconciled.python_version.startswith("3.13")
    assert not list(Path(reconciled.env_path).parent.glob(".switch-bak-*"))
    assert not list(Path(reconciled.env_path).parent.glob(".switch-new-*"))
    assert (Path(reconciled.project_dir) / PYTHON_VERSION_FILENAME).read_text(encoding="utf-8").strip() == "3.13"
    manifest = json.loads((Path(reconciled.project_dir) / MANIFEST_FILENAME).read_text(encoding="utf-8"))
    assert manifest["python_version"].startswith("3.13")
    imp = subprocess.check_output(
        [reconciled.python_executable, "-c", "import sys, native_mod; print(sys.version_info[:2], native_mod.TAG)"],
        text=True,
    )
    assert "(3, 13)" in imp and "cp313" in imp
    assert check_integrity(config, fresh_db, project_name="crash-post-db").ok


def test_p311_crash_before_db_commit_preserves_packages_and_old_env(
    tmp_path: Path,
    monkeypatch: pytest.MonkeyPatch,
    config: PyShareConfig,
) -> None:
    """Crash before SQLite commit (even with dual-ABI packages) rolls back both DB and venv cleanly."""
    py313 = Path("/home/kali/.local/bin/python3.13")
    if not py313.is_file():
        pytest.fail("Expected /home/kali/.local/bin/python3.13 missing on host")

    monkeypatch.chdir(tmp_path)
    wh = tmp_path / "wh"
    _mk_wheel(wh, "dual-abi", "1.0.0", tag="cp314-cp314-manylinux_2_28_x86_64")
    _mk_wheel(wh, "dual-abi", "1.0.0", tag="cp313-cp313-manylinux_2_28_x86_64")

    mgr = ProjectManager(config)
    mgr.store.ingest_wheel(wh / "dual_abi-1.0.0-cp313-cp313-manylinux_2_28_x86_64.whl")
    proj = mgr.create_project("crash-pre-db", python=sys.executable)
    mgr.install(proj, ["dual-abi==1.0.0"], find_links=[str(wh)], no_index=True)

    def boom_atomic(**kwargs):
        raise RuntimeError("disk I/O error before SQLite COMMIT")

    monkeypatch.setattr(mgr.db, "apply_python_switch_atomic", boom_atomic)
    with pytest.raises(RuntimeError, match="before SQLite COMMIT"):
        mgr.switch_project_python(proj, "3.13")

    after = mgr.db.get_project("crash-pre-db")
    assert after.python_version.startswith("3.14")
    links = mgr.db.get_project_packages(after.id)
    assert len(links) == 1 and "cp314" in links[0].store_package.tag_key
    imp = subprocess.check_output(
        [after.python_executable, "-c", "import sys, dual_abi; print(sys.version_info[:2], dual_abi.TAG)"],
        text=True,
    )
    assert "(3, 14)" in imp and "cp314" in imp
    assert check_integrity(config, mgr.db, project_name="crash-pre-db").ok

    # Also test process-restart recovery when crash happened at phase='updating_registry' BEFORE DB commit:
    # swapped bak_env_dir holds 3.14, env_path holds 3.13, transaction_commits has NO marker!
    env_p = Path(after.env_path)
    bak_p = env_p.parent / ".switch-bak-pre-db-restart"
    new_p = env_p.parent / ".switch-new-pre-db-restart"
    os.replace(env_p, bak_p)
    env_p.mkdir()
    tx_pre = mgr.journal.begin(
        "python_switch",
        "updating_registry",
        {
            "project_id": after.id,
            "project_name": after.name,
            "project_dir": after.project_dir,
            "env_path": str(env_p),
            "new_env_dir": str(new_p),
            "bak_env_dir": str(bak_p),
        },
    )
    jp_pre = mgr.journal.path_for(tx_pre["tx_id"])
    jd_pre = json.loads(jp_pre.read_text(encoding="utf-8"))
    jd_pre["pid"] = 9999997
    jp_pre.write_text(json.dumps(jd_pre), encoding="utf-8")

    fresh_db = RegistryDB(config)
    assert fresh_db.has_committed_transaction(tx_pre["tx_id"]) is False
    rep = recover_pending_transactions(config, fresh_db)
    assert rep.ok
    assert any(a.tx_id == tx_pre["tx_id"] and a.outcome == "rolled_back" for a in rep.actions)
    assert env_p.is_dir() and not bak_p.exists() and not new_p.exists()
    assert check_integrity(config, fresh_db, project_name="crash-pre-db").ok


def test_p311_recovery_edge_cases_swap_missing_backup_and_repeated_recovery(
    tmp_path: Path,
    monkeypatch: pytest.MonkeyPatch,
    config: PyShareConfig,
) -> None:
    """Verify recovery across partial swap, committed_db restart, missing backup, and idempotency."""
    py313 = Path("/home/kali/.local/bin/python3.13")
    if not py313.is_file():
        pytest.fail("Expected /home/kali/.local/bin/python3.13 missing on host")

    monkeypatch.chdir(tmp_path)
    wh = tmp_path / "wh"
    _mk_wheel(wh, "edge-sw", "1.0.0")

    mgr = ProjectManager(config)
    proj = mgr.create_project("edge-sw-proj", python=sys.executable)
    mgr.install(proj, ["edge-sw==1.0.0"], find_links=[str(wh)], no_index=True)
    env_p = Path(proj.env_path)

    # Case 1: Crash mid-swap (old moved -> bak_env_dir, env_path does NOT exist yet, new_env_dir still exists)
    bak_p = env_p.parent / ".switch-bak-edge-mid"
    new_p = env_p.parent / ".switch-new-edge-mid"
    new_p.mkdir()
    os.replace(env_p, bak_p)
    tx1 = mgr.journal.begin(
        "python_switch",
        "swapping_env",
        {
            "project_id": proj.id,
            "project_name": proj.name,
            "project_dir": proj.project_dir,
            "env_path": str(env_p),
            "new_env_dir": str(new_p),
            "bak_env_dir": str(bak_p),
        },
    )
    jp1 = mgr.journal.path_for(tx1["tx_id"])
    jd1 = json.loads(jp1.read_text(encoding="utf-8"))
    jd1["pid"] = 9999993
    jp1.write_text(json.dumps(jd1), encoding="utf-8")

    rep1 = recover_pending_transactions(config, RegistryDB(config))
    assert rep1.ok
    assert any(a.tx_id == tx1["tx_id"] and a.outcome == "rolled_back" for a in rep1.actions)
    assert env_p.is_dir() and not bak_p.exists() and not new_p.exists()
    assert check_integrity(config, mgr.db, project_name="edge-sw-proj").ok

    # Case 2: Uncommitted journal where BOTH bak_env_dir and new_env_dir are missing -> MUST preserve env_path!
    tx2 = mgr.journal.begin(
        "python_switch",
        "staging_env",
        {
            "project_id": proj.id,
            "project_name": proj.name,
            "project_dir": proj.project_dir,
            "env_path": str(env_p),
            "new_env_dir": str(env_p.parent / ".switch-new-missing"),
            "bak_env_dir": str(env_p.parent / ".switch-bak-missing"),
        },
    )
    jp2 = mgr.journal.path_for(tx2["tx_id"])
    jd2 = json.loads(jp2.read_text(encoding="utf-8"))
    jd2["pid"] = 9999994
    jp2.write_text(json.dumps(jd2), encoding="utf-8")

    rep2 = recover_pending_transactions(config, mgr.db)
    assert rep2.ok
    assert any(a.tx_id == tx2["tx_id"] and a.outcome == "rolled_back" for a in rep2.actions)
    assert env_p.is_dir()
    assert check_integrity(config, mgr.db, project_name="edge-sw-proj").ok

    # Case 3: Crash during committed_db phase BEFORE removing bak_env_dir (and simulated interrupted cleanup)
    links = mgr.db.get_project_packages(proj.id)
    new_links = [(pp.store_package_id, pp.is_direct, pp.requested_spec, pp.linked_paths, pp.storage_mode) for pp in links]
    tx3_id = "switch-committed-phase-test"
    bak_p3 = env_p.parent / ".switch-bak-edge-comm"
    bak_p3.mkdir()
    mgr.db.apply_python_switch_atomic(
        project_id=proj.id,
        tx_id=tx3_id,
        links=new_links,
        python_version=proj.python_version,
        python_executable=proj.python_executable,
        abi_tags=proj.abi_tags,
    )
    jp3 = config.journal_dir / f"{tx3_id}.json"
    jp3.write_text(
        json.dumps(
            {
                "tx_id": tx3_id,
                "kind": "python_switch",
                "phase": "committed_db",
                "pid": 9999995,
                "data": {
                    "project_id": proj.id,
                    "project_name": proj.name,
                    "project_dir": proj.project_dir,
                    "env_path": str(env_p),
                    "new_env_dir": str(env_p.parent / ".switch-new-gone"),
                    "bak_env_dir": str(bak_p3),
                    "desired_pin_spec": "3.14",
                },
            }
        ),
        encoding="utf-8",
    )
    rep3 = recover_pending_transactions(config, RegistryDB(config))
    assert rep3.ok
    assert any(a.tx_id == tx3_id and a.outcome == "rolled_forward" for a in rep3.actions)
    assert env_p.is_dir() and not bak_p3.exists()
    assert (Path(proj.project_dir) / PYTHON_VERSION_FILENAME).read_text(encoding="utf-8").strip() == "3.14"
    # Second recovery invocation is idempotent
    rep3_again = recover_pending_transactions(config, mgr.db)
    assert rep3_again.ok and rep3_again.actions == []

    # Case 4: Committed transaction where active env_path vanished while bak_env_dir remains -> NEVER delete bak_env_dir!
    tx4_id = "switch-never-delete-only-env"
    bak_p4 = env_p.parent / ".switch-bak-only"
    os.replace(env_p, bak_p4)
    mgr.db.apply_python_switch_atomic(
        project_id=proj.id,
        tx_id=tx4_id,
        links=new_links,
        python_version=proj.python_version,
        python_executable=proj.python_executable,
        abi_tags=proj.abi_tags,
    )
    (config.journal_dir / f"{tx4_id}.json").write_text(
        json.dumps(
            {
                "tx_id": tx4_id,
                "kind": "python_switch",
                "phase": "committed_db",
                "pid": 9999996,
                "data": {
                    "project_id": proj.id,
                    "project_name": proj.name,
                    "project_dir": proj.project_dir,
                    "env_path": str(env_p),
                    "new_env_dir": str(env_p.parent / ".switch-new-missing"),
                    "bak_env_dir": str(bak_p4),
                },
            }
        ),
        encoding="utf-8",
    )
    rep4 = recover_pending_transactions(config, mgr.db)
    assert not rep4.ok
    assert bak_p4.is_dir()  # Only valid environment on disk was NOT deleted!
    os.replace(bak_p4, env_p)
    (config.journal_dir / f"{tx4_id}.json").unlink()


def test_p311_rejects_external_symlink_and_copies_virtualenvs(
    tmp_path: Path,
    monkeypatch: pytest.MonkeyPatch,
    config: PyShareConfig,
) -> None:
    """Reject symlink and --copies virtualenvs on PATH & explicit flags while preserving base Python."""
    sym_venv = tmp_path / "ext-sym-venv"
    copy_venv = tmp_path / "ext-copy-venv"
    subprocess.run([sys.executable, "-m", "venv", "--without-pip", str(sym_venv)], check=True)
    subprocess.run([sys.executable, "-m", "venv", "--without-pip", "--copies", str(copy_venv)], check=True)

    sym_py = sym_venv / "bin" / "python"
    copy_py = copy_venv / "bin" / "python"
    assert detect_virtualenv_cfg(sym_py) == sym_venv / "pyvenv.cfg"
    assert detect_virtualenv_cfg(copy_py) == copy_venv / "pyvenv.cfg"
    assert probe_interpreter(copy_py).is_virtualenv is True
    assert len(resolve_virtualenv_base_candidates(copy_venv / "pyvenv.cfg")) >= 1

    mgr = ProjectManager(config)
    pmgr = mgr.python_mgr

    # Put BOTH external venvs FIRST on PATH (simulating an activated virtualenv)
    fake_pyenv_root = tmp_path / "fake_base"
    base_real = Path(sys.executable).resolve()
    monkeypatch.setenv("PATH", f"{sym_venv / 'bin'}{os.pathsep}{copy_venv / 'bin'}")

    found = pmgr.discover_interpreters(persist=True)
    exe_paths = {i.executable_path for i in found}
    canon_paths = {i.canonical_path for i in found}
    assert str(sym_py) not in exe_paths
    assert str(copy_py) not in exe_paths
    assert str(copy_py.resolve()) not in canon_paths
    # Genuine base Python interpreter referenced by pyvenv.cfg IS preserved & registered!
    assert str(base_real) in canon_paths

    # Explicit inspection or project creation targeting either venv executable MUST be rejected cleanly!
    with pytest.raises(CompatibilityError, match="belongs to a virtual environment"):
        pmgr.inspect_interpreter(sym_py)
    with pytest.raises(CompatibilityError, match="belongs to a virtual environment"):
        pmgr.inspect_interpreter(copy_py)
    with pytest.raises(CompatibilityError, match="belongs to a virtual environment"):
        mgr.create_project("bad-venv-base", python=str(copy_py))

    # Explicit .python-version pointing at an external venv executable MUST also be rejected cleanly
    pin_proj = tmp_path / "pinned-venv-proj"
    pin_proj.mkdir()
    (pin_proj / PYTHON_VERSION_FILENAME).write_text(f"{copy_py}\n", encoding="utf-8")
    with pytest.raises(CompatibilityError, match="belongs to a virtual environment"):
        pmgr.select_for_project(project_dir=pin_proj)

    # Genuine pyenv / uv / system base interpreters still inspect and register cleanly
    fake_pyenv_bin = tmp_path / ".pyenv" / "versions" / "3.14.10" / "bin"
    fake_pyenv_bin.mkdir(parents=True)
    # No pyvenv.cfg inside pyenv toolchain -> genuine base interpreter preserved
    assert detect_virtualenv_cfg(fake_pyenv_bin / "python") is None

    sys_interp = pmgr.inspect_interpreter(sys.executable, register=True)
    assert sys_interp.canonical_path == str(base_real)
    py313 = Path("/home/kali/.local/bin/python3.13")
    if py313.is_file():
        uv_interp = pmgr.inspect_interpreter(py313, register=True)
        assert uv_interp.major_minor == "3.13"


def test_p311_tmpdir_configured_under_pyshare_home_tmp() -> None:
    """Test suite TMPDIR must reside under $HOME/.pyshare/tmp rather than full /tmp."""
    expected_parent = Path(
        os.environ.get("PYSHARE_TEST_TMPDIR") or (Path.home() / ".pyshare" / "tmp")
    ).expanduser().resolve()
    current_tmp = Path(tempfile.gettempdir()).resolve()
    assert expected_parent == current_tmp.parent or expected_parent in current_tmp.parents
