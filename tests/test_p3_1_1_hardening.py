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
from tests.conftest import (
    find_alternate_base_interpreter,
    native_cp_tag_for,
    resolve_base_interpreter,
)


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
    base_py = resolve_base_interpreter()
    base_info = probe_interpreter(base_py)
    alt_py = find_alternate_base_interpreter(base_info.major_minor)
    alt_info = probe_interpreter(alt_py)
    cur_tag = native_cp_tag_for(base_info)
    alt_tag = native_cp_tag_for(alt_info)
    alt_cp = f"cp{alt_info.major_minor.replace('.', '')}"
    alt_ver_tuple = tuple(int(x) for x in alt_info.major_minor.split("."))

    monkeypatch.chdir(tmp_path)
    wh = tmp_path / "wh"
    _mk_wheel(wh, "native-mod", "1.0.0", tag=cur_tag)
    _mk_wheel(wh, "native-mod", "1.0.0", tag=alt_tag)

    mgr = ProjectManager(config)
    mgr.store.ingest_wheel(wh / f"native_mod-1.0.0-{alt_tag}.whl")
    proj = mgr.create_project("crash-post-db", python=str(base_py))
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
        mgr.switch_project_python(proj, str(alt_py), pin=True)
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

    # DB, filesystem, manifest, lockfile, .python-version, and runtime import all agree on target version!
    reconciled = fresh_db.get_project("crash-post-db")
    assert reconciled.python_version.startswith(alt_info.major_minor)
    assert not list(Path(reconciled.env_path).parent.glob(".switch-bak-*"))
    assert not list(Path(reconciled.env_path).parent.glob(".switch-new-*"))
    assert (Path(reconciled.project_dir) / PYTHON_VERSION_FILENAME).read_text(encoding="utf-8").strip() == str(alt_py)
    manifest = json.loads((Path(reconciled.project_dir) / MANIFEST_FILENAME).read_text(encoding="utf-8"))
    assert manifest["python_version"].startswith(alt_info.major_minor)
    imp = subprocess.check_output(
        [reconciled.python_executable, "-c", "import sys, native_mod; print(sys.version_info[:2], native_mod.TAG)"],
        text=True,
    )
    assert str(alt_ver_tuple) in imp and alt_cp in imp
    assert check_integrity(config, fresh_db, project_name="crash-post-db").ok


def test_p311_crash_before_db_commit_preserves_packages_and_old_env(
    tmp_path: Path,
    monkeypatch: pytest.MonkeyPatch,
    config: PyShareConfig,
) -> None:
    """Crash before SQLite commit (even with dual-ABI packages) rolls back both DB and venv cleanly."""
    base_py = resolve_base_interpreter()
    base_info = probe_interpreter(base_py)
    alt_py = find_alternate_base_interpreter(base_info.major_minor)
    alt_info = probe_interpreter(alt_py)
    cur_tag = native_cp_tag_for(base_info)
    alt_tag = native_cp_tag_for(alt_info)
    cur_cp = f"cp{base_info.major_minor.replace('.', '')}"
    cur_ver_tuple = tuple(int(x) for x in base_info.major_minor.split("."))

    monkeypatch.chdir(tmp_path)
    wh = tmp_path / "wh"
    _mk_wheel(wh, "dual-abi", "1.0.0", tag=cur_tag)
    _mk_wheel(wh, "dual-abi", "1.0.0", tag=alt_tag)

    mgr = ProjectManager(config)
    mgr.store.ingest_wheel(wh / f"dual_abi-1.0.0-{alt_tag}.whl")
    proj = mgr.create_project("crash-pre-db", python=str(base_py))
    mgr.install(proj, ["dual-abi==1.0.0"], find_links=[str(wh)], no_index=True)

    def boom_atomic(**kwargs):
        raise RuntimeError("disk I/O error before SQLite COMMIT")

    monkeypatch.setattr(mgr.db, "apply_python_switch_atomic", boom_atomic)
    with pytest.raises(RuntimeError, match="before SQLite COMMIT"):
        mgr.switch_project_python(proj, str(alt_py))

    after = mgr.db.get_project("crash-pre-db")
    assert after.python_version.startswith(base_info.major_minor)
    links = mgr.db.get_project_packages(after.id)
    assert len(links) == 1 and cur_cp in links[0].store_package.tag_key
    imp = subprocess.check_output(
        [after.python_executable, "-c", "import sys, dual_abi; print(sys.version_info[:2], dual_abi.TAG)"],
        text=True,
    )
    assert str(cur_ver_tuple) in imp and cur_cp in imp
    assert check_integrity(config, mgr.db, project_name="crash-pre-db").ok

    # Also test process-restart recovery when crash happened at phase='updating_registry' BEFORE DB commit:
    # swapped bak_env_dir holds prior base env, env_path holds swapped dir, transaction_commits has NO marker!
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
    base_py = resolve_base_interpreter()
    base_info = probe_interpreter(base_py)

    monkeypatch.chdir(tmp_path)
    wh = tmp_path / "wh"
    _mk_wheel(wh, "edge-sw", "1.0.0")

    mgr = ProjectManager(config)
    proj = mgr.create_project("edge-sw-proj", python=str(base_py))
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
                    "desired_pin_spec": base_info.major_minor,
                },
            }
        ),
        encoding="utf-8",
    )
    rep3 = recover_pending_transactions(config, RegistryDB(config))
    assert rep3.ok
    assert any(a.tx_id == tx3_id and a.outcome == "rolled_forward" for a in rep3.actions)
    assert env_p.is_dir() and not bak_p3.exists()
    assert (Path(proj.project_dir) / PYTHON_VERSION_FILENAME).read_text(encoding="utf-8").strip() == base_info.major_minor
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
    base_py = resolve_base_interpreter()
    sym_venv = tmp_path / "ext-sym-venv"
    copy_venv = tmp_path / "ext-copy-venv"
    subprocess.run([str(base_py), "-m", "venv", "--without-pip", str(sym_venv)], check=True)
    subprocess.run([str(base_py), "-m", "venv", "--without-pip", "--copies", str(copy_venv)], check=True)

    sym_py = sym_venv / "bin" / "python"
    copy_py = copy_venv / "bin" / "python"
    assert detect_virtualenv_cfg(sym_py) == sym_venv / "pyvenv.cfg"
    assert detect_virtualenv_cfg(copy_py) == copy_venv / "pyvenv.cfg"
    assert probe_interpreter(copy_py).is_virtualenv is True
    assert len(resolve_virtualenv_base_candidates(copy_venv / "pyvenv.cfg")) >= 1

    mgr = ProjectManager(config)
    pmgr = mgr.python_mgr

    # Put BOTH external venvs FIRST on PATH (simulating an activated virtualenv)
    base_real = base_py.resolve()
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
    if detect_virtualenv_cfg(sys.executable) is not None:
        with pytest.raises(CompatibilityError, match="belongs to a virtual environment"):
            pmgr.inspect_interpreter(sys.executable)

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

    sys_interp = pmgr.inspect_interpreter(base_py, register=True)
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


def test_p311_missing_staging_and_backup_recovery_matrix(
    tmp_path: Path,
    monkeypatch: pytest.MonkeyPatch,
    config: PyShareConfig,
) -> None:
    """Exhaustive matrix for missing/corrupt staging and backup dirs before and after commit."""
    base_py = resolve_base_interpreter()
    monkeypatch.chdir(tmp_path)
    wh = tmp_path / "wh"
    _mk_wheel(wh, "matrix-lib", "1.0.0")

    mgr = ProjectManager(config)
    proj = mgr.create_project("matrix-proj", python=str(base_py))
    mgr.install(proj, ["matrix-lib==1.0.0"], find_links=[str(wh)], no_index=True)
    env_p = Path(proj.env_path)
    links = mgr.db.get_project_packages(proj.id)
    link_tuples = [
        (pp.store_package_id, pp.is_direct, pp.requested_spec, pp.linked_paths, pp.storage_mode)
        for pp in links
    ]

    def _write_switch_journal(tx_id: str, phase: str, new_dir: Path, bak_dir: Path) -> Path:
        jp = config.journal_dir / f"{tx_id}.json"
        jp.write_text(
            json.dumps(
                {
                    "tx_id": tx_id,
                    "kind": "python_switch",
                    "phase": phase,
                    "pid": 9999981,
                    "data": {
                        "project_id": proj.id,
                        "project_name": proj.name,
                        "project_dir": proj.project_dir,
                        "env_path": str(env_p),
                        "new_env_dir": str(new_dir),
                        "bak_env_dir": str(bak_dir),
                    },
                }
            ),
            encoding="utf-8",
        )
        return jp

    # 1. Missing staging BEFORE commit with valid backup -> restores backup -> env_path
    bak_1 = env_p.parent / ".switch-bak-m1"
    os.replace(env_p, bak_1)
    env_p.mkdir()  # incomplete target dir created mid-swap
    _write_switch_journal("mtx-1", "swapping_env", env_p.parent / ".switch-new-m1-absent", bak_1)
    r1 = recover_pending_transactions(config, mgr.db)
    assert r1.ok and r1.actions[0].outcome == "rolled_back"
    assert env_p.is_dir() and not bak_1.exists()

    # 2. Missing staging AFTER commit with valid env_path -> cleans backup & rolls forward
    tx2 = "mtx-2"
    bak_2 = env_p.parent / ".switch-bak-m2"
    shutil.copytree(env_p, bak_2, symlinks=True)
    mgr.db.apply_python_switch_atomic(
        project_id=proj.id,
        tx_id=tx2,
        links=link_tuples,
        python_version=proj.python_version,
        python_executable=proj.python_executable,
        abi_tags=proj.abi_tags,
    )
    _write_switch_journal(tx2, "committed_db", env_p.parent / ".switch-new-m2-absent", bak_2)
    r2 = recover_pending_transactions(config, mgr.db)
    assert r2.ok and r2.actions[0].outcome == "rolled_forward"
    assert env_p.is_dir() and not bak_2.exists()

    # 3. Missing backup BEFORE commit with valid env_path + staging dir -> preserves env_path & cleans stage
    new_3 = env_p.parent / ".switch-new-m3"
    new_3.mkdir()
    _write_switch_journal("mtx-3", "staging_env", new_3, env_p.parent / ".switch-bak-m3-absent")
    r3 = recover_pending_transactions(config, mgr.db)
    assert r3.ok and r3.actions[0].outcome == "rolled_back"
    assert env_p.is_dir() and not new_3.exists()

    # 4. Missing backup AFTER commit with valid env_path + leftover staging -> cleans stage & rolls forward
    tx4 = "mtx-4"
    new_4 = env_p.parent / ".switch-new-m4"
    new_4.mkdir()
    mgr.db.apply_python_switch_atomic(
        project_id=proj.id,
        tx_id=tx4,
        links=link_tuples,
        python_version=proj.python_version,
        python_executable=proj.python_executable,
        abi_tags=proj.abi_tags,
    )
    _write_switch_journal(tx4, "updating_registry", new_4, env_p.parent / ".switch-bak-m4-absent")
    r4 = recover_pending_transactions(config, mgr.db)
    assert r4.ok and r4.actions[0].outcome == "rolled_forward"
    assert env_p.is_dir() and not new_4.exists()

    # 5. Both staging & backup missing BEFORE and AFTER commit while env_path is valid -> preserves env_path
    _write_switch_journal("mtx-5a", "staging_env", env_p.parent / ".none-new", env_p.parent / ".none-bak")
    r5a = recover_pending_transactions(config, mgr.db)
    assert r5a.ok and r5a.actions[0].outcome == "rolled_back" and env_p.is_dir()

    tx5b = "mtx-5b"
    mgr.db.apply_python_switch_atomic(
        project_id=proj.id,
        tx_id=tx5b,
        links=link_tuples,
        python_version=proj.python_version,
        python_executable=proj.python_executable,
        abi_tags=proj.abi_tags,
    )
    _write_switch_journal(tx5b, "committed_db", env_p.parent / ".none-new2", env_p.parent / ".none-bak2")
    r5b = recover_pending_transactions(config, mgr.db)
    assert r5b.ok and r5b.actions[0].outcome == "rolled_forward" and env_p.is_dir()

    # 6. Current env missing while backup is valid (uncommitted) -> restores backup & is idempotent on repeat
    bak_6 = env_p.parent / ".switch-bak-m6"
    os.replace(env_p, bak_6)
    _write_switch_journal("mtx-6", "swapping_env", env_p.parent / ".switch-new-m6-absent", bak_6)
    r6 = recover_pending_transactions(config, mgr.db)
    assert r6.ok and r6.actions[0].outcome == "rolled_back"
    assert env_p.is_dir() and not bak_6.exists()
    assert recover_pending_transactions(config, mgr.db).actions == []

    # 7. Uncommitted corrupt/empty backup MUST NOT overwrite valid env_path -> raises RecoveryError
    corrupt_bak = env_p.parent / ".switch-bak-corrupt"
    corrupt_bak.mkdir()
    jp7 = _write_switch_journal("mtx-7", "swapping_env", env_p.parent / ".switch-new-m7", corrupt_bak)
    r7 = recover_pending_transactions(config, mgr.db)
    assert not r7.ok
    assert any("failed validation" in err for err in r7.errors)
    assert env_p.is_dir()  # valid env untouched
    jp7.unlink()
    corrupt_bak.rmdir()

    # 8. No provably valid env available (env_path invalid empty dir, backup absent, staging absent) -> raises explicit error
    saved_env = env_p.parent / ".saved-valid-env"
    os.replace(env_p, saved_env)
    env_p.mkdir()  # incomplete/corrupt dir, no valid bin/python
    jp8 = _write_switch_journal("mtx-8", "staging_env", env_p.parent / ".no-new", env_p.parent / ".no-bak")
    r8 = recover_pending_transactions(config, mgr.db)
    assert not r8.ok
    assert any("no provably valid" in err for err in r8.errors)
    jp8.unlink()
    env_p.rmdir()
    os.replace(saved_env, env_p)

    assert check_integrity(config, mgr.db, project_name="matrix-proj").ok


def test_p311_conftest_tmpdir_cleanup_safety(tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> None:
    """Verify conftest TMPDIR hooks only remove their exact run dir on success and preserve user data."""
    import tests.conftest as cf

    # Snapshot current session globals so outer pytest teardown remains unaffected
    saved_state = (
        cf._MANAGED_TEST_TMP_RUN,
        cf._CREATED_TMP_PARENT,
        os.environ.get("TMPDIR"),
        tempfile.tempdir,
    )
    try:
        custom_root = tmp_path / "preexisting-tmp-root"
        custom_root.mkdir()
        sibling_dir = custom_root / "user-unrelated-dir"
        sibling_dir.mkdir()
        sibling_file = sibling_dir / "keep.txt"
        sibling_file.write_text("preserve-me", encoding="utf-8")

        class _Opt:
            basetemp = None

        class _FakeConfig:
            option = _Opt()

        fake_cfg = _FakeConfig()
        monkeypatch.setenv("PYSHARE_TEST_TMPDIR", str(custom_root))
        cf.pytest_configure(fake_cfg)  # type: ignore[arg-type]

        run_dir = cf._MANAGED_TEST_TMP_RUN
        assert run_dir is not None
        assert run_dir.parent == custom_root
        assert run_dir.name.startswith(f"pytest-run-{os.getpid()}-")
        assert fake_cfg.option.basetemp == str(run_dir / "basetemp")
        assert cf._CREATED_TMP_PARENT is False

        # Create read-only 0444 file inside 0555 dir inside run_dir (mimicking PyShare store)
        ro_dir = run_dir / "ro-store"
        ro_dir.mkdir()
        ro_file = ro_dir / "mod.py"
        ro_file.write_text("x = 1", encoding="utf-8")
        os.chmod(ro_file, 0o444)
        os.chmod(ro_dir, 0o555)

        # Failed run (exitstatus=1) MUST NOT delete run_dir or sibling data
        cf.pytest_sessionfinish(None, exitstatus=1)  # type: ignore[arg-type]
        assert run_dir.exists()
        assert sibling_file.read_text(encoding="utf-8") == "preserve-me"

        # Passing run (exitstatus=0) MUST delete ONLY run_dir and preserve pre-existing custom_root & siblings
        cf._MANAGED_TEST_TMP_RUN = run_dir
        cf.pytest_sessionfinish(None, exitstatus=0)  # type: ignore[arg-type]
        assert not run_dir.exists()
        assert custom_root.is_dir()
        assert sibling_file.read_text(encoding="utf-8") == "preserve-me"
    finally:
        cf._MANAGED_TEST_TMP_RUN, cf._CREATED_TMP_PARENT, old_tmpdir, old_tf = saved_state
        if old_tmpdir is not None:
            os.environ["TMPDIR"] = old_tmpdir
        tempfile.tempdir = old_tf


def test_p311_test_base_interpreter_helper_validation(tmp_path: Path) -> None:
    """Test helper resolves non-virtualenv base Python cleanly even when given symlink/--copies venvs."""
    running_base = resolve_base_interpreter()
    running_probe = probe_interpreter(running_base)
    assert running_probe.is_virtualenv is False
    assert detect_virtualenv_cfg(running_base) is None

    sym_v = tmp_path / "h-sym"
    copy_v = tmp_path / "h-copy"
    subprocess.run([str(running_base), "-m", "venv", "--without-pip", str(sym_v)], check=True)
    subprocess.run([str(running_base), "-m", "venv", "--without-pip", "--copies", str(copy_v)], check=True)

    resolved_from_sym = resolve_base_interpreter(sym_v / "bin" / "python")
    resolved_from_copy = resolve_base_interpreter(copy_v / "bin" / "python")
    assert resolved_from_sym == running_base
    assert resolved_from_copy == running_base

    alt = find_alternate_base_interpreter(running_probe.major_minor)
    alt_probe = probe_interpreter(alt)
    assert alt_probe.major_minor != running_probe.major_minor
    assert alt_probe.is_virtualenv is False
    assert native_cp_tag_for(running_probe).startswith(
        f"cp{running_probe.major_minor.replace('.', '')}-"
    )
