"""P2.1 Real-world compatibility, multi-interpreter, lockfile recovery, and remote boundary audit tests."""

from __future__ import annotations

import json
import os
import shutil
import subprocess
import sys
import zipfile
from pathlib import Path

import pytest
from packaging.utils import canonicalize_name

from pyshare.config import LOCKFILE_FILENAME, PyShareConfig
from pyshare.env import inspect_python_env
from pyshare.exceptions import CompatibilityError, DependencyResolutionError
from pyshare.gc import run_gc
from pyshare.integrity import check_integrity
from pyshare.metadata import PackageMetadata, TargetEnvironment
from pyshare.project import ProjectManager
from pyshare.resolver import _resolve_with_pip, resolve_dependencies, resolve_plan
from pyshare.solver import ResolutionConflictError
from tests.conftest import (
    find_base_interpreter_for_minor,
    native_cp_tag_for,
    resolve_base_interpreter,
)


def _mk_wheel(
    out_dir: Path,
    name: str,
    version: str,
    *,
    tag: str = "py3-none-any",
    requires_dist: list[str] | None = None,
    requires_python: str | None = None,
    provides_extra: list[str] | None = None,
    extra_code: str = "",
) -> Path:
    out_dir.mkdir(parents=True, exist_ok=True)
    dn = name.replace("-", "_")
    di = f"{dn}-{version}.dist-info"
    meta = [
        "Metadata-Version: 2.1",
        f"Name: {name}",
        f"Version: {version}",
    ]
    if requires_python:
        meta.append(f"Requires-Python: {requires_python}")
    for ex in provides_extra or []:
        meta.append(f"Provides-Extra: {ex}")
    for req in requires_dist or []:
        meta.append(f"Requires-Dist: {req}")

    wheel = [
        "Wheel-Version: 1.0",
        "Generator: pyshare-p21-audit",
        f"Root-Is-Purelib: {'true' if tag.endswith('-none-any') else 'false'}",
        f"Tag: {tag}",
    ]
    whl = out_dir / f"{dn}-{version}-{tag}.whl"
    with zipfile.ZipFile(whl, "w") as zf:
        zf.writestr(f"{dn}/__init__.py", f'VERSION = "{version}"\n{extra_code}')
        zf.writestr(f"{di}/METADATA", "\n".join(meta) + "\n")
        zf.writestr(f"{di}/WHEEL", "\n".join(wheel) + "\n")
    return whl


def test_p21_native_vs_pip_vs_uv_real_pattern_parity(
    tmp_path: Path,
    monkeypatch: pytest.MonkeyPatch,
    config: PyShareConfig,
) -> None:
    """Compare native backtracking solver against pip and uv on realistic PyPI metadata patterns."""
    monkeypatch.chdir(tmp_path)
    wh = tmp_path / "wheelhouse"

    # Realistic PyPI graph: cryptography[ssh], selenium[socks->urllib3], typer, backtracking, local +cpu
    from pyshare.env import probe_interpreter

    base_info = probe_interpreter(resolve_base_interpreter())
    cur_native_tag = native_cp_tag_for(base_info)

    _mk_wheel(wh, "pycparser", "2.22")
    _mk_wheel(wh, "cffi", "2.0.0", tag=cur_native_tag, requires_dist=["pycparser>=2.21"])
    _mk_wheel(wh, "bcrypt", "5.0.0", tag="cp39-abi3-manylinux_2_34_x86_64")
    _mk_wheel(
        wh,
        "cryptography",
        "51.0.1",
        tag="cp311-abi3-manylinux_2_34_x86_64",
        requires_python=">=3.9,!=3.9.0,!=3.9.1",
        provides_extra=["ssh"],
        requires_dist=[
            "cffi>=2.0.0; platform_python_implementation != 'PyPy'",
            "cffi>=2.1.1; python_full_version >= '3.15' and platform_python_implementation != 'PyPy'",
            "typing-extensions>=4.13.2; python_full_version < '3.11'",
            "bcrypt>=3.1.5; 'ssh' == extra",  # reversed marker syntax check
        ],
    )
    _mk_wheel(wh, "filelock", "4.3.3", requires_python=">=3.11")
    _mk_wheel(wh, "idna", "3.21", requires_python=">=3.10")
    _mk_wheel(wh, "certifi", "2026.10.23")
    _mk_wheel(wh, "pysocks", "1.7.1")
    _mk_wheel(wh, "urllib3", "2.6.3", provides_extra=["socks"], requires_dist=["pysocks>=1.5.6; extra == 'socks'"])
    _mk_wheel(wh, "urllib3", "1.26.20", provides_extra=["socks"], requires_dist=["pysocks>=1.5.6; extra == 'socks'"])
    _mk_wheel(wh, "requests", "2.32.3", requires_dist=["urllib3>=1.21.1,<3", "idna>=2.5,<4", "certifi>=2017.4.17"])
    _mk_wheel(wh, "legacy-sdk", "1.0.0", requires_dist=["urllib3<2.0"])
    _mk_wheel(wh, "torch-sim", "2.5.1+cpu", tag=cur_native_tag, requires_dist=["filelock>=4.0"])
    _mk_wheel(wh, "safetensors-sim", "0.8.0", provides_extra=["all", "numpy"], requires_dist=[
        "safetensors-sim[numpy]; extra == 'all'",
        "numpy-sim>=2.0; extra == 'numpy'",
    ])
    _mk_wheel(wh, "numpy-sim", "2.2.0")

    mgr = ProjectManager(config)
    proj = mgr.create_project("parity-proj")
    env_info = inspect_python_env(Path(proj.env_path))

    suites = [
        ["cryptography[ssh]==51.0.1", "torch-sim==2.5.1+cpu"],
        ["requests==2.32.3", "legacy-sdk==1.0.0"],
        ["safetensors-sim[all]==0.8.0"],
    ]

    uv_bin = shutil.which("uv")
    for reqs in suites:
        native_map = {
            p.name: (p.version, p.tag_key)
            for p in resolve_dependencies(
                reqs, env_info, config, find_links=[str(wh)], no_index=True, resolver="native"
            )
        }
        pip_map = {
            p.name: (p.version, p.tag_key)
            for p in _resolve_with_pip(
                requirements=reqs,
                env_info=env_info,
                config=config,
                find_links=[str(wh)],
                no_index=True,
                index_url=None,
                extra_index_urls=[],
                allow_sdist=False,
            )
        }
        assert native_map == pip_map

        if uv_bin:
            uv_proc = subprocess.run(
                [
                    uv_bin,
                    "pip",
                    "compile",
                    "-",
                    "--python",
                    str(env_info.python_executable),
                    "--no-index",
                    "--find-links",
                    str(wh),
                    "--no-header",
                    "--no-annotate",
                    "--quiet",
                ],
                input="\n".join(reqs) + "\n",
                capture_output=True,
                text=True,
                check=True,
            )
            uv_versions = {}
            for line in uv_proc.stdout.splitlines():
                if "==" in line:
                    n, v = line.strip().split("==", 1)
                    uv_versions[canonicalize_name(n)] = v
            assert {k: v[0] for k, v in native_map.items()} == uv_versions


def test_p21_python_version_and_abi_boundary_across_314_and_313(
    tmp_path: Path,
    monkeypatch: pytest.MonkeyPatch,
    config: PyShareConfig,
) -> None:
    """Verify cp313-only wheels fail on Python 3.14 and install cleanly on Python 3.13 without polluting store."""
    monkeypatch.chdir(tmp_path)
    wh = tmp_path / "abi_wh"
    _mk_wheel(wh, "native-ext", "1.0.0", tag="cp313-cp313-manylinux_2_28_x86_64")
    _mk_wheel(wh, "pure-helper", "1.0.0", tag="py3-none-any", requires_dist=["native-ext==1.0.0"])

    py314 = find_base_interpreter_for_minor("3.14")
    if py314 is None:
        pytest.fail("Expected system Python 3.14 interpreter missing")

    mgr = ProjectManager(config)
    proj314 = mgr.create_project("p314", python=str(py314))
    with pytest.raises(ResolutionConflictError) as exc314:
        mgr.install(proj314, ["pure-helper==1.0.0"], find_links=[str(wh)], no_index=True)
    assert any(c.reason_kind == "tag_incompatible" and c.package == "native-ext" for c in exc314.value.conflicts)

    py313 = find_base_interpreter_for_minor("3.13")
    if py313 is not None:
        proj313 = mgr.create_project("p313", python=str(py313))
        res313 = mgr.install(proj313, ["pure-helper==1.0.0"], find_links=[str(wh)], no_index=True)
        assert res313.total_packages == 2
        check_imp = subprocess.run(
            [proj313.python_executable, "-c", "import pure_helper, native_ext; print(native_ext.VERSION)"],
            capture_output=True,
            text=True,
            check=True,
        )
        assert check_imp.stdout.strip() == "1.0.0"

        # Cross-interpreter lockfile install MUST reject applying 3.13's lockfile to 3.14 project
        (Path(proj314.project_dir) / LOCKFILE_FILENAME).write_text(
            (Path(proj313.project_dir) / LOCKFILE_FILENAME).read_text(encoding="utf-8"),
            encoding="utf-8",
        )
        with pytest.raises(CompatibilityError, match="incompatible with Python 3.14"):
            mgr.install(proj314, locked=True)
    else:
        pytest.fail("Expected system /home/kali/.local/bin/python3.13 interpreter missing")


def test_p21_lockfile_atomic_failure_recovery_and_p1_guarantees(
    tmp_path: Path,
    monkeypatch: pytest.MonkeyPatch,
    config: PyShareConfig,
) -> None:
    """Simulated failure during pyshare lock preserves prior valid lockfile, env, store immutability, and GC."""
    monkeypatch.chdir(tmp_path)
    wh = tmp_path / "wh"
    _mk_wheel(wh, "pkg-one", "1.0.0")
    _mk_wheel(wh, "pkg-one", "1.1.0")

    mgr = ProjectManager(config)
    proj = mgr.create_project("lock-safe")
    mgr.install(proj, ["pkg-one==1.0.0"], find_links=[str(wh)], no_index=True)

    lock_path = Path(proj.project_dir) / LOCKFILE_FILENAME
    original_lock_bytes = lock_path.read_bytes()

    # Update manifest to >=1.0 so `pyshare lock` wants to write 1.1.0, then inject os.replace failure
    manifest_path = Path(proj.project_dir) / "pyshare.json"
    mdata = json.loads(manifest_path.read_text(encoding="utf-8"))
    mdata["dependencies"] = ["pkg-one>=1.0"]
    manifest_path.write_text(json.dumps(mdata), encoding="utf-8")

    orig_replace = os.replace

    def fail_lock_replace(src, dst):
        if str(dst).endswith(LOCKFILE_FILENAME):
            raise OSError("simulated disk error replacing pyshare.lock")
        return orig_replace(src, dst)

    monkeypatch.setattr(os, "replace", fail_lock_replace)
    with pytest.raises(OSError, match="simulated disk error"):
        mgr.generate_or_check_lockfile(proj, find_links=[str(wh)], no_index=True)
    monkeypatch.undo()

    # Prior lockfile preserved byte-for-byte, leftover tmp cleaned, installed pkg intact, GC safe
    assert lock_path.read_bytes() == original_lock_bytes
    leftover_tmps = [p for p in Path(proj.project_dir).iterdir() if ".tmp" in p.name]
    assert leftover_tmps == []
    assert [(p.store_package.name, p.store_package.version) for p in mgr.db.get_project_packages(proj.id)] == [
        ("pkg-one", "1.0.0")
    ]
    assert run_gc(config, mgr.db, dry_run=True).removed_packages == []
    assert check_integrity(config, mgr.db).ok


def test_p21_remote_boundary_delegation_vs_offline_enforcement(
    tmp_path: Path,
    monkeypatch: pytest.MonkeyPatch,
    config: PyShareConfig,
) -> None:
    """Verify auto mode delegates only when remote packages are absent locally, and enforces no_index."""
    monkeypatch.chdir(tmp_path)
    wh = tmp_path / "wh"
    _mk_wheel(wh, "local-dep", "1.0.0")
    _mk_wheel(wh, "conf-a", "1.0.0", requires_dist=["local-dep>=2.0"])
    _mk_wheel(wh, "conf-b", "1.0.0", requires_dist=["local-dep<1.5"])

    mgr = ProjectManager(config)
    proj = mgr.create_project("boundary-proj")
    env_info = inspect_python_env(Path(proj.env_path))

    # 1. Offline no_index=True fails natively without shelling out to pip
    called_pip: list[list[str]] = []
    import pyshare.resolver as resolver_mod

    orig_pip = resolver_mod._resolve_with_pip

    def spy_pip(**kwargs):
        called_pip.append(list(kwargs["requirements"]))
        return orig_pip(**kwargs)

    monkeypatch.setattr(resolver_mod, "_resolve_with_pip", spy_pip)

    with pytest.raises(ResolutionConflictError, match="missing-remote-pkg"):
        resolve_plan(
            project_name="boundary-proj",
            requirements=["missing-remote-pkg>=1.0"],
            env_info=env_info,
            config=config,
            store=mgr.store,
            find_links=[str(wh)],
            no_index=True,
            resolver="auto",
        )
    assert called_pip == []

    # 2. Local unsatisfiable version conflict under resolver="auto" (even with no_index=False)
    # raises immediately with conflict chains instead of invoking external pip!
    with pytest.raises(ResolutionConflictError) as exc_conf:
        resolve_plan(
            project_name="boundary-proj",
            requirements=["conf-a==1.0.0", "conf-b==1.0.0"],
            env_info=env_info,
            config=config,
            store=mgr.store,
            find_links=[str(wh)],
            no_index=False,
            resolver="auto",
        )
    assert any(c.reason_kind == "version_conflict" for c in exc_conf.value.conflicts)
    assert called_pip == []

    # 3. Missing local package with no_index=False and resolver="auto" delegates cleanly to external pip
    def mock_remote_pip(**kwargs):
        called_pip.append(list(kwargs["requirements"]))
        raise DependencyResolutionError("mocked remote pip delegation reached")

    monkeypatch.setattr(resolver_mod, "_resolve_with_pip", mock_remote_pip)
    with pytest.raises(DependencyResolutionError, match="mocked remote pip delegation reached"):
        resolve_plan(
            project_name="boundary-proj",
            requirements=["uncollected-pypi-pkg>=1.0"],
            env_info=env_info,
            config=config,
            store=mgr.store,
            find_links=[str(wh)],
            no_index=False,
            resolver="auto",
        )
    assert called_pip == [["uncollected-pypi-pkg>=1.0"]]
