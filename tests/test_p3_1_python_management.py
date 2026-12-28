"""P3.1 tests: Python interpreter discovery, registry revalidation, .python-version precedence, and ABI-safe switching."""

from __future__ import annotations

import hashlib
import json
import os
import subprocess
import sys
import time
import zipfile
from pathlib import Path

import pytest

from pyshare.cli import main
from pyshare.config import LOCKFILE_FILENAME, MANIFEST_FILENAME, PYTHON_VERSION_FILENAME, PyShareConfig
from pyshare.env import probe_interpreter
from pyshare.exceptions import CompatibilityError, ConfigError
from pyshare.integrity import check_integrity
from pyshare.journal import recover_pending_transactions
from pyshare.project import ProjectManager
from pyshare.python_manager import (
    PythonManager,
    parse_python_version_spec,
    read_python_version_file,
    write_python_version_file,
)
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
    requires_python: str | None = None,
    requires_dist: list[str] | None = None,
) -> Path:
    out_dir.mkdir(parents=True, exist_ok=True)
    dn = name.replace("-", "_")
    di = f"{dn}-{version}.dist-info"
    meta = ["Metadata-Version: 2.1", f"Name: {name}", f"Version: {version}"]
    if requires_python:
        meta.append(f"Requires-Python: {requires_python}")
    for r in requires_dist or []:
        meta.append(f"Requires-Dist: {r}")
    wheel = [
        "Wheel-Version: 1.0",
        "Generator: pyshare-p31-test",
        f"Root-Is-Purelib: {'true' if tag.endswith('-none-any') else 'false'}",
        f"Tag: {tag}",
    ]
    whl = out_dir / f"{dn}-{version}-{tag}.whl"
    with zipfile.ZipFile(whl, "w") as zf:
        zf.writestr(f"{dn}/__init__.py", f'VERSION = "{version}"\nTAG = "{tag}"\n')
        zf.writestr(f"{di}/METADATA", "\n".join(meta) + "\n")
        zf.writestr(f"{di}/WHEEL", "\n".join(wheel) + "\n")
    return whl


def _make_wrapper_python(path: Path, target_exe: str | Path) -> Path:
    path.parent.mkdir(parents=True, exist_ok=True)
    path.write_text(f'#!/usr/bin/env bash\nexec "{target_exe}" "$@"\n', encoding="utf-8")
    os.chmod(path, 0o755)
    return path


def test_p31_discover_deduplicate_and_inspect(
    tmp_path: Path,
    monkeypatch: pytest.MonkeyPatch,
    config: PyShareConfig,
) -> None:
    mgr = ProjectManager(config)
    pmgr = mgr.python_mgr

    # Create two symlinks pointing to the same real base interpreter -> must deduplicate cleanly
    fake_bin = tmp_path / "bin"
    fake_bin.mkdir()
    real_py = resolve_base_interpreter()
    base_info = probe_interpreter(real_py)
    cur_cp = f"cp{base_info.major_minor.replace('.', '')}"
    cur_nodot = base_info.major_minor.replace(".", "")

    (fake_bin / "python3").symlink_to(real_py)
    (fake_bin / f"python{base_info.major_minor}").symlink_to(real_py)

    monkeypatch.setenv("PATH", str(fake_bin))
    found = pmgr.discover_interpreters(persist=True)
    canon_paths = [i.canonical_path for i in found]
    assert len(canon_paths) == len(set(canon_paths))
    assert str(real_py) in canon_paths

    inspected = pmgr.inspect_interpreter(real_py, register=True)
    assert inspected.version == base_info.version
    assert inspected.major_minor == base_info.major_minor
    assert inspected.implementation == "cpython"
    assert inspected.architecture == base_info.architecture
    assert cur_nodot in inspected.soabi
    assert inspected.platform_tag == base_info.platform_tag
    assert any(cur_cp in t for t in inspected.abi_tags)

    alt_py = find_alternate_base_interpreter(base_info.major_minor)
    alt_info = probe_interpreter(alt_py)
    alt_nodot = alt_info.major_minor.replace(".", "")
    assert any(i.major_minor == alt_info.major_minor for i in found)
    i_alt = pmgr.inspect_interpreter(alt_py, register=True)
    assert i_alt.major_minor == alt_info.major_minor
    assert alt_nodot in i_alt.soabi


def test_p31_invalid_and_inaccessible_interpreters_rejected(
    tmp_path: Path,
    config: PyShareConfig,
) -> None:
    mgr = ProjectManager(config)
    pmgr = mgr.python_mgr

    with pytest.raises(ConfigError, match="does not exist"):
        pmgr.inspect_interpreter(tmp_path / "missing-python")

    d = tmp_path / "adir"
    d.mkdir()
    with pytest.raises(ConfigError, match="got directory"):
        pmgr.inspect_interpreter(d)

    no_exec = tmp_path / "python3"
    no_exec.write_text("#!/bin/sh\n", encoding="utf-8")
    os.chmod(no_exec, 0o644)
    with pytest.raises(ConfigError, match="not executable"):
        pmgr.inspect_interpreter(no_exec)

    bad_bin = tmp_path / "bad_python"
    bad_bin.write_text("#!/bin/sh\necho 'not python'\nexit 1\n", encoding="utf-8")
    os.chmod(bad_bin, 0o755)
    with pytest.raises(ConfigError, match="Invalid Python interpreter"):
        pmgr.inspect_interpreter(bad_bin)

    old_py = tmp_path / "python3.9"
    old_py.write_text(
        '#!/usr/bin/env bash\n'
        'echo \'{"canonical":"' + str(old_py) + '","version":"3.9.19","major":3,"minor":9,"implementation":"cpython","architecture":"x86_64","soabi":"cpython-39-x86_64-linux-gnu","platform_tag":"linux-x86_64","tags":["py3-none-any"]}\'\n',
        encoding="utf-8",
    )
    os.chmod(old_py, 0o755)
    with pytest.raises(CompatibilityError, match="requires Python >= 3.10"):
        pmgr.inspect_interpreter(old_py)


def test_p31_stale_registry_revalidation_and_pruning(
    tmp_path: Path,
    config: PyShareConfig,
) -> None:
    mgr = ProjectManager(config)
    pmgr = mgr.python_mgr

    # Use an isolated copy/shim binary whose canonical resolved path IS the mock script (no exec-resolving to /usr/bin)
    sim_py = tmp_path / "sim_python"
    sim_py.write_text(
        '#!/usr/bin/env python3\n'
        'import json, sys\n'
        'print(json.dumps({"canonical": __file__, "version": "3.13.1", "major": 3, "minor": 13, '
        '"implementation": "cpython", "architecture": "x86_64", "soabi": "cpython-313-x86_64-linux-gnu", '
        '"platform_tag": "linux-x86_64", "base_prefix": "/usr", "tags": ["cp313-cp313-manylinux_2_28_x86_64", "py3-none-any"]}))\n',
        encoding="utf-8",
    )
    os.chmod(sim_py, 0o755)

    reg = pmgr.inspect_interpreter(sim_py, register=True)
    assert reg.version == "3.13.1"

    # Mutate file content & mtime on disk -> list_interpreters() must detect stat change and re-probe!
    time.sleep(0.02)
    sim_py.write_text(
        '#!/usr/bin/env python3\n'
        'import json, sys\n'
        'print(json.dumps({"canonical": __file__, "version": "3.13.5", "major": 3, "minor": 13, '
        '"implementation": "cpython", "architecture": "x86_64", "soabi": "cpython-313-x86_64-linux-gnu", '
        '"platform_tag": "linux-x86_64", "base_prefix": "/usr", "tags": ["cp313-cp313-manylinux_2_28_x86_64", "py3-none-any"]}))\n',
        encoding="utf-8",
    )
    os.chmod(sim_py, 0o755)

    listed, stale = pmgr.list_interpreters(refresh=False)
    refreshed = next(i for i in listed if i.canonical_path == str(sim_py.resolve()))
    assert refreshed.version == "3.13.5"
    assert refreshed.stale_refreshed is True

    # Delete binary -> list_interpreters() prunes stale entry cleanly
    sim_py.unlink()
    listed2, stale2 = pmgr.list_interpreters(refresh=False)
    assert str(sim_py.resolve()) in stale2
    assert all(i.canonical_path != str(sim_py.resolve()) for i in listed2)


def test_p31_python_version_parsing_and_selection_precedence(
    tmp_path: Path,
    monkeypatch: pytest.MonkeyPatch,
    config: PyShareConfig,
) -> None:
    assert parse_python_version_spec("3.13") == "3.13"
    assert parse_python_version_spec("cpython-3.14.10") == "cpython-3.14.10"
    assert parse_python_version_spec(">=3.13,<3.15") == ">=3.13,<3.15"
    with pytest.raises(ConfigError, match="below PyShare's minimum"):
        parse_python_version_spec("3.9")
    with pytest.raises(ConfigError, match="Invalid Python version"):
        parse_python_version_spec("invalid-ver-xyz")

    mgr = ProjectManager(config)
    pmgr = mgr.python_mgr
    pmgr.discover_interpreters(persist=True)

    base_py = resolve_base_interpreter()
    base_info = probe_interpreter(base_py)
    alt_py = find_alternate_base_interpreter(base_info.major_minor)
    alt_info = probe_interpreter(alt_py)

    proj_dir = tmp_path / "prec-proj"
    proj_dir.mkdir()
    write_python_version_file(proj_dir, base_info.major_minor)
    assert read_python_version_file(proj_dir / PYTHON_VERSION_FILENAME) == base_info.major_minor

    # Precedence: CLI explicit > .python-version > manifest > default
    sel_pv, src_pv = pmgr.select_for_project(
        project_dir=proj_dir, fallback_manifest_version=alt_info.version
    )
    assert sel_pv.major_minor == base_info.major_minor
    assert PYTHON_VERSION_FILENAME in src_pv

    sel_cli, src_cli = pmgr.select_for_project(
        explicit_python=alt_info.major_minor,
        project_dir=proj_dir,
        fallback_manifest_version=base_info.major_minor,
    )
    assert sel_cli.major_minor == alt_info.major_minor
    assert src_cli == "cli"

    # create_project automatically honors .python-version in target_dir!
    init_dir = tmp_path / "auto-pin-proj"
    init_dir.mkdir()
    write_python_version_file(init_dir, alt_info.major_minor)
    rec = mgr.create_project("auto-pin", project_dir=init_dir, init_existing=True)
    assert rec.python_version.startswith(alt_info.major_minor)

    # Never silently fall back when unavailable version is requested
    with pytest.raises(CompatibilityError, match="No compatible Python interpreter"):
        pmgr.resolve_interpreter_spec("3.11")


def test_p31_managed_toolchain_reference_guard(
    tmp_path: Path,
    monkeypatch: pytest.MonkeyPatch,
    config: PyShareConfig,
) -> None:
    monkeypatch.chdir(tmp_path)
    mgr = ProjectManager(config)
    pmgr = mgr.python_mgr

    # System interpreter can never be deleted
    base_py = resolve_base_interpreter()
    with pytest.raises(ConfigError, match="never deleted"):
        pmgr.remove_managed_toolchain(str(base_py))

    # Create a mock managed toolchain binary strictly inside config.toolchains_dir
    tc_root = config.toolchains_dir / "cpython-3.13.18"
    tc_bin = tc_root / "bin"
    tc_bin.mkdir(parents=True)
    tc_py = tc_bin / "python3.13"
    tc_py.write_text(
        '#!/usr/bin/env python3\n'
        'import json\n'
        'print(json.dumps({"canonical": __file__, "version": "3.13.18", "major": 3, "minor": 13, '
        '"implementation": "cpython", "architecture": "x86_64", "soabi": "cpython-313-x86_64-linux-gnu", '
        '"platform_tag": "linux-x86_64", "base_prefix": "/usr", "tags": ["cp313-cp313-manylinux_2_28_x86_64", "py3-none-any"]}))\n',
        encoding="utf-8",
    )
    os.chmod(tc_py, 0o755)
    reg = pmgr.inspect_interpreter(tc_py, register=True)
    assert reg.source == "managed"

    # Register a project referencing that managed toolchain
    proj_dir = tmp_path / "tc-proj"
    proj_dir.mkdir()
    env_dir = config.environments_dir / "tc-proj"
    env_dir.mkdir(parents=True)
    mgr.db.create_project(
        name="tc-proj",
        project_dir=proj_dir,
        env_path=env_dir,
        python_version="3.13.18",
        python_executable=str(tc_py),
        abi_tags=list(reg.abi_tags),
    )

    with pytest.raises(CompatibilityError, match="still referenced by project"):
        pmgr.remove_managed_toolchain("3.13.18")
    assert tc_root.is_dir()

    mgr.remove_project("tc-proj")
    removed = pmgr.remove_managed_toolchain("3.13.18")
    assert removed.version == "3.13.18"
    assert not tc_root.exists()


def test_p31_abi_safe_switch_and_incompatible_rejection(
    tmp_path: Path,
    monkeypatch: pytest.MonkeyPatch,
    config: PyShareConfig,
) -> None:
    from packaging.version import Version

    base_py = resolve_base_interpreter()
    base_info = probe_interpreter(base_py)
    alt_py = find_alternate_base_interpreter(base_info.major_minor)
    alt_info = probe_interpreter(alt_py)

    cur_tag = native_cp_tag_for(base_info)
    alt_tag = native_cp_tag_for(alt_info)
    alt_cp = f"cp{alt_info.major_minor.replace('.', '')}"
    alt_ver_tuple = tuple(int(x) for x in alt_info.major_minor.split("."))
    req_py_incompat = (
        f">={base_info.major_minor}"
        if Version(base_info.major_minor) > Version(alt_info.major_minor)
        else f"<{alt_info.major_minor}"
    )

    monkeypatch.chdir(tmp_path)
    wh = tmp_path / "wh"
    _mk_wheel(wh, "pure-shared", "1.0.0", tag="py3-none-any")
    _mk_wheel(wh, "dual-ext", "1.0.0", tag=cur_tag)
    _mk_wheel(wh, "dual-ext", "1.0.0", tag=alt_tag)
    _mk_wheel(wh, "only-cur", "2.0.0", tag=cur_tag)
    _mk_wheel(wh, "needs-curpy", "1.0.0", tag="py3-none-any", requires_python=req_py_incompat)

    mgr = ProjectManager(config)

    # Pre-seed central store with BOTH current and alternate ABI wheels for dual-ext==1.0.0
    mgr.store.ingest_wheel(wh / f"dual_ext-1.0.0-{alt_tag}.whl")

    # 1. Incompatible native extension (only-cur) MUST reject switch without modifying live env!
    p_bad = mgr.create_project("sw-bad", python=str(base_py))
    mgr.install(p_bad, ["only-cur==2.0.0"], find_links=[str(wh)], no_index=True)
    lock_before = (Path(p_bad.project_dir) / LOCKFILE_FILENAME).read_bytes()
    with pytest.raises(CompatibilityError, match="only-cur==2.0.0"):
        mgr.switch_project_python(p_bad, str(alt_py))
    assert mgr.db.get_project("sw-bad").python_version.startswith(base_info.major_minor)
    assert (Path(p_bad.project_dir) / LOCKFILE_FILENAME).read_bytes() == lock_before
    assert check_integrity(config, mgr.db, project_name="sw-bad").ok

    # 2. Incompatible Requires-Python MUST reject switch safely
    p_reqpy = mgr.create_project("sw-reqpy", python=str(base_py))
    mgr.install(p_reqpy, ["needs-curpy==1.0.0"], find_links=[str(wh)], no_index=True)
    with pytest.raises(CompatibilityError, match=f"requires Python {req_py_incompat}"):
        mgr.switch_project_python(p_reqpy, str(alt_py))
    assert mgr.db.get_project("sw-reqpy").python_version.startswith(base_info.major_minor)

    # 3. Compatible switch (cur -> alt) relinks pure-shared & retargets dual-ext to alternate store entry!
    p_ok = mgr.create_project("sw-ok", python=str(base_py))
    mgr.install(p_ok, ["pure-shared==1.0.0", "dual-ext==1.0.0"], find_links=[str(wh)], no_index=True)
    res = mgr.switch_project_python(p_ok, str(alt_py), pin=True)
    assert res.switched is True
    assert res.new_interpreter.major_minor == alt_info.major_minor
    assert res.relinked_packages == 2
    assert res.retargeted_store_entries == 1
    assert (Path(p_ok.project_dir) / PYTHON_VERSION_FILENAME).read_text(encoding="utf-8").strip() == str(alt_py)

    # New alternate venv executes & imports the alternate ABI wheel!
    imp_out = subprocess.check_output(
        [res.project.python_executable, "-c", "import sys, dual_ext, pure_shared; print(sys.version_info[:2], dual_ext.TAG)"],
        text=True,
    ).strip()
    assert str(alt_ver_tuple) in imp_out and alt_cp in imp_out
    assert check_integrity(config, mgr.db, project_name="sw-ok").ok

    # Deterministic v2 lockfile updated to target alternate Python & ABI tag!
    rc_chk = main(["--home", str(config.home), "lock", "sw-ok", "--check", "--require-v2", "-f", str(wh), "--no-index"])
    assert rc_chk == 0


def test_p31_switch_failure_rollback_and_crash_recovery(
    tmp_path: Path,
    monkeypatch: pytest.MonkeyPatch,
    config: PyShareConfig,
) -> None:
    base_py = resolve_base_interpreter()
    base_info = probe_interpreter(base_py)
    alt_py = find_alternate_base_interpreter(base_info.major_minor)
    cur_ver_tuple = tuple(int(x) for x in base_info.major_minor.split("."))

    monkeypatch.chdir(tmp_path)
    wh = tmp_path / "wh"
    _mk_wheel(wh, "pure-rb", "1.0.0")

    mgr = ProjectManager(config)
    proj = mgr.create_project("sw-rb", python=str(base_py))
    mgr.install(proj, ["pure-rb==1.0.0"], find_links=[str(wh)], no_index=True)

    # Simulate DB failure right after env swap -> must roll back env_path to original venv cleanly!
    orig_update = mgr.db.apply_python_switch_atomic

    def boom(*args, **kwargs):
        raise RuntimeError("simulated DB failure mid python switch")

    monkeypatch.setattr(mgr.db, "apply_python_switch_atomic", boom)
    with pytest.raises(RuntimeError, match="simulated DB failure"):
        mgr.switch_project_python(proj, str(alt_py))
    monkeypatch.setattr(mgr.db, "apply_python_switch_atomic", orig_update)

    after_rb = mgr.db.get_project("sw-rb")
    assert after_rb.python_version.startswith(base_info.major_minor)
    imp_cur = subprocess.check_output(
        [after_rb.python_executable, "-c", "import sys, pure_rb; print(sys.version_info[:2], pure_rb.VERSION)"],
        text=True,
    ).strip()
    assert str(cur_ver_tuple) in imp_cur
    assert list(config.journal_dir.glob("*.json")) == []
    assert check_integrity(config, mgr.db, project_name="sw-rb").ok

    # Verify interrupted python_switch journal (swapping_env phase with swapped bak_env_dir) recovers idempotently!
    env_p = Path(after_rb.env_path)
    bak_p = env_p.parent / ".switch-bak-sw-rb-deadbeef"
    new_p = env_p.parent / ".switch-new-sw-rb-deadbeef"
    new_p.mkdir()
    os.replace(env_p, bak_p)
    env_p.mkdir()
    tx = mgr.journal.begin(
        "python_switch",
        "swapping_env",
        {
            "project_id": after_rb.id,
            "project_name": "sw-rb",
            "project_dir": after_rb.project_dir,
            "env_path": str(env_p),
            "new_env_dir": str(new_p),
            "bak_env_dir": str(bak_p),
        },
    )
    jp = mgr.journal.path_for(tx["tx_id"])
    jd = json.loads(jp.read_text(encoding="utf-8"))
    jd["pid"] = 9999991
    jp.write_text(json.dumps(jd), encoding="utf-8")

    rep = recover_pending_transactions(config, mgr.db)
    assert rep.ok
    assert any(a.kind == "python_switch" and a.outcome == "rolled_back" for a in rep.actions)
    assert env_p.is_dir() and not bak_p.exists()
    assert check_integrity(config, mgr.db, project_name="sw-rb").ok


def test_p31_cli_python_commands(
    tmp_path: Path,
    monkeypatch: pytest.MonkeyPatch,
    config: PyShareConfig,
    capsys: pytest.CaptureFixture[str],
) -> None:
    base_py = resolve_base_interpreter()
    base_info = probe_interpreter(base_py)

    monkeypatch.chdir(tmp_path)
    wh = tmp_path / "wh"
    _mk_wheel(wh, "cli-lib", "1.0.0")

    mgr = ProjectManager(config)
    proj = mgr.create_project("cli-py", python=str(base_py))
    mgr.install(proj, ["cli-lib==1.0.0"], find_links=[str(wh)], no_index=True)

    capsys.readouterr()
    assert main(["--home", str(config.home), "python", "discover", "--json"]) == 0
    disc = json.loads(capsys.readouterr().out)
    assert disc["discovered"] >= 1

    assert main(["--home", str(config.home), "python", "list", "--json"]) == 0
    lst = json.loads(capsys.readouterr().out)
    assert len(lst["interpreters"]) >= 1

    assert main(["--home", str(config.home), "python", "inspect", str(base_py), "--json"]) == 0
    insp = json.loads(capsys.readouterr().out)
    assert insp["major_minor"] == base_info.major_minor

    assert main(["--home", str(config.home), "python", "show", "cli-py", "--json"]) == 0
    sh = json.loads(capsys.readouterr().out)
    assert sh["installed_packages"] == 1

    assert main(["--home", str(config.home), "python", "pin", "cli-py", base_info.major_minor, "--json"]) == 0
    pn = json.loads(capsys.readouterr().out)
    assert pn["spec"] == base_info.major_minor

    assert main(["--home", str(config.home), "python", "show", "cli-py", "--json"]) == 0
    sh2 = json.loads(capsys.readouterr().out)
    assert sh2["pinned_spec"] == base_info.major_minor
