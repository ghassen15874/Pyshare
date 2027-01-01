"""Focused tests for `pyshare build` CLI, GC/stats, and P1-L1 under Central Store Only."""

from __future__ import annotations

import io
import json
import shutil
import stat
import subprocess
import sys
import tarfile
import zipfile
from pathlib import Path

import pytest

from pyshare.build_engine import BuildEngine
from pyshare.cli import main as cli_main
from pyshare.config import PyShareConfig
from pyshare.exceptions import SdistError
from pyshare.gc import run_gc
from pyshare.journal import TransactionJournal
from pyshare.metadata import MetadataIndex
from pyshare.project import ProjectManager
from pyshare.sdist import extract_sdist_safe
from pyshare.stats import compute_storage_stats
from tests.conftest import find_base_interpreter_for_minor, resolve_base_interpreter


def _test_backend_code(
    *,
    pkg_name: str = "demo_pkg",
    version: str = "1.0.0",
    dynamic_reqs: list[str] | None = None,
) -> str:
    dyn_lit = repr(list(dynamic_reqs or []))
    return f'''
import base64
import hashlib
import io
import json
import sys
import tarfile
import zipfile
from pathlib import Path

def _b64(data: bytes) -> str:
    return base64.urlsafe_b64encode(hashlib.sha256(data).digest()).rstrip(b"=").decode("ascii")

def get_requires_for_build_wheel(config_settings=None):
    return {dyn_lit}

def get_requires_for_build_sdist(config_settings=None):
    return {dyn_lit}

def build_wheel(wheel_directory, config_settings=None, metadata_directory=None):
    print("backend stdout diagnostic line")
    print("backend stderr diagnostic line", file=sys.stderr)
    src_mod = Path("src_mod.py").read_text(encoding="utf-8") if Path("src_mod.py").is_file() else "VALUE = 1\\n"
    whl_name = "{pkg_name}-{version}-py3-none-any.whl"
    dist_info = "{pkg_name}-{version}.dist-info"
    entries = {{
        "{pkg_name}/__init__.py": (src_mod + f"\\nCFG = {{config_settings!r}}\\n").encode("utf-8"),
        f"{{dist_info}}/METADATA": b"Metadata-Version: 2.1\\nName: {pkg_name}\\nVersion: {version}\\n",
        f"{{dist_info}}/WHEEL": b"Wheel-Version: 1.0\\nGenerator: test-be\\nRoot-Is-Purelib: true\\nTag: py3-none-any\\n",
    }}
    rows = []
    for k, v in entries.items():
        rows.append(f"{{k}},sha256={{_b64(v)}},{{len(v)}}")
    rows.append(f"{{dist_info}}/RECORD,,")
    entries[f"{{dist_info}}/RECORD"] = ("\\n".join(rows) + "\\n").encode("utf-8")
    out = Path(wheel_directory) / whl_name
    with zipfile.ZipFile(out, "w", compression=zipfile.ZIP_DEFLATED) as zf:
        for k, v in entries.items():
            zf.writestr(k, v)
    return whl_name

def build_sdist(sdist_directory, config_settings=None):
    name = "{pkg_name}-{version}.tar.gz"
    out = Path(sdist_directory) / name
    files = {{
        f"{pkg_name}-{version}/pyproject.toml": Path("pyproject.toml").read_bytes(),
        f"{pkg_name}-{version}/src_mod.py": Path("src_mod.py").read_bytes(),
    }}
    for extra in sorted(Path(".").glob("be/*.py")):
        files[f"{pkg_name}-{version}/{{extra.as_posix()}}"] = extra.read_bytes()
    with tarfile.open(out, "w:gz") as tf:
        for arc, b in files.items():
            ti = tarfile.TarInfo(arc)
            ti.size = len(b)
            tf.addfile(ti, io.BytesIO(b))
    return name
'''


def _create_project_tree(root: Path) -> Path:
    root.mkdir(parents=True, exist_ok=True)
    (root / "src_mod.py").write_text("VALUE = 1\n", encoding="utf-8")
    (root / "be").mkdir(exist_ok=True)
    (root / "be" / "demo_be.py").write_text(_test_backend_code(), encoding="utf-8")
    (root / "pyproject.toml").write_text(
        '[build-system]\nrequires = []\nbuild-backend = "demo_be"\nbackend-path = ["be"]\n',
        encoding="utf-8",
    )
    return root


def test_cli_build_e2e_flags_precedence_and_errors(
    pyshare_home: Path, config: PyShareConfig, tmp_path: Path, capsys
) -> None:
    base_py = resolve_base_interpreter()
    src = _create_project_tree(tmp_path / "cli_src")

    # 1. Works in standalone source dir (no pyshare.json), --sdist + --wheel, -C repeated, --json
    rc = cli_main(
        [
            "--home",
            str(pyshare_home),
            "build",
            str(src),
            "--sdist",
            "--wheel",
            "-C",
            "mode=rel",
            "-C",
            "tag=a",
            "-C",
            "tag=b",
            "--json",
        ]
    )
    assert rc == 0
    payload = json.loads(capsys.readouterr().out)
    assert payload["ok"] is True
    assert len(payload["artifacts"]) == 2
    assert [a["kind"] for a in payload["artifacts"]] == ["sdist", "wheel"]
    for a in payload["artifacts"]:
        assert Path(a["path"]).is_file()
        assert "cache_hit" not in a
        assert "cache_key" not in a
        assert a["config_settings"] == {"mode": "rel", "tag": ["a", "b"]}

    # No persistent internal cache directories created
    assert not (config.cache_dir / "builds").exists()
    assert not (config.cache_dir / "wheels").exists()
    assert list(config.tmp_dir.iterdir()) == []

    # Verbose + console summary reports isolation mode cleanly (no cache-hit/miss language)
    rc2 = cli_main(
        [
            "--home",
            str(pyshare_home),
            "build",
            str(src),
            "--out-dir",
            str(tmp_path / "out_cli2"),
            "--verbose",
        ]
    )
    assert rc2 == 0
    out2 = capsys.readouterr().out
    assert "Built wheel:" in out2
    assert "[isolated," in out2
    assert "cache" not in out2.lower()

    # Deprecated --no-cache remains non-breaking while warning clearly to stderr & keeping JSON valid
    rc_nc = cli_main(
        [
            "--home",
            str(pyshare_home),
            "build",
            str(src),
            "--out-dir",
            str(tmp_path / "out_nc"),
            "--no-cache",
            "--json",
        ]
    )
    assert rc_nc == 0
    captured_nc = capsys.readouterr()
    assert "deprecated" in captured_nc.err.lower()
    assert json.loads(captured_nc.out)["ok"] is True

    # 2. Target Python precedence: `.python-version` vs `--python` without mutating python_interpreters DB
    cur_mm = f"{sys.version_info.major}.{sys.version_info.minor}"
    alt_mm = "3.13" if cur_mm == "3.14" else "3.14"
    alt_py = find_base_interpreter_for_minor(alt_mm)
    pm = ProjectManager(config)
    before_interps = len(pm.db.list_python_interpreters())
    if alt_py is not None:
        pv_src = _create_project_tree(tmp_path / "pv_src")
        (pv_src / ".python-version").write_text(f"{alt_mm}\n", encoding="utf-8")
        rc_pv = cli_main(
            [
                "--home",
                str(pyshare_home),
                "build",
                str(pv_src),
                "--out-dir",
                str(tmp_path / "out_pv"),
                "--json",
            ]
        )
        assert rc_pv == 0

        rc_override = cli_main(
            [
                "--home",
                str(pyshare_home),
                "build",
                str(pv_src),
                "--python",
                str(base_py),
                "--out-dir",
                str(tmp_path / "out_ovr"),
                "--json",
            ]
        )
        assert rc_override == 0
        assert len(pm.db.list_python_interpreters()) == before_interps

    # `-p/--project` uses project env without mutating project links/manifest
    proj_dir = tmp_path / "myproj"
    proj = pm.create_project("myproj", project_dir=proj_dir, python=base_py)
    rc_proj = cli_main(
        [
            "--home",
            str(pyshare_home),
            "build",
            str(src),
            "-p",
            "myproj",
            "--out-dir",
            str(tmp_path / "out_proj"),
            "--json",
        ]
    )
    assert rc_proj == 0
    assert pm.db.get_project_packages(proj.id) == []

    # 3. Incompatible option validation returns exit code 1 cleanly
    bad_invocations = [
        ["--home", str(pyshare_home), "build", str(src), "--python", cur_mm, "-p", "myproj"],
        ["--home", str(pyshare_home), "build", str(src), "--no-index", "--index-url", "https://example.invalid/simple"],
        ["--home", str(pyshare_home), "build", str(src), "-C", "missing_equals"],
        ["--home", str(pyshare_home), "build", str(tmp_path / "nonexistent_dir")],
    ]
    for argv in bad_invocations:
        rc_bad = cli_main(argv)
        err_txt = capsys.readouterr().err
        assert rc_bad == 1
        assert "Error:" in err_txt


def test_cli_build_real_local_setuptools_offline(
    pyshare_home: Path, config: PyShareConfig, tmp_path: Path, capsys
) -> None:
    """Smoke-test real PEP 517 `setuptools.build_meta` using existing local wheelhouse (no network)."""
    sys_wheels = sorted(Path("/usr/share/python-wheels").glob("setuptools-*.whl"))
    if not sys_wheels:
        pytest.skip("No local /usr/share/python-wheels/setuptools-*.whl on host")

    wh = tmp_path / "local_wh"
    wh.mkdir()
    shutil.copy2(sys_wheels[0], wh / sys_wheels[0].name)

    pkg = tmp_path / "real_pkg"
    (pkg / "hello_real").mkdir(parents=True)
    (pkg / "hello_real" / "__init__.py").write_text("MSG = 'real-setuptools'\n", encoding="utf-8")
    (pkg / "pyproject.toml").write_text(
        '[build-system]\n'
        'requires = ["setuptools>=40.8.0"]\n'
        'build-backend = "setuptools.build_meta"\n'
        '\n'
        '[project]\n'
        'name = "hello-real"\n'
        'version = "0.2.0"\n'
        '\n'
        '[tool.setuptools.packages.find]\n'
        'include = ["hello_real*"]\n',
        encoding="utf-8",
    )

    rc = cli_main(
        [
            "--home",
            str(pyshare_home),
            "build",
            str(pkg),
            "--find-links",
            str(wh),
            "--no-index",
            "--json",
        ]
    )
    assert rc == 0
    out = json.loads(capsys.readouterr().out)
    whl_path = Path(out["artifacts"][0]["path"])
    assert whl_path.is_file()
    with zipfile.ZipFile(whl_path) as zf:
        assert "hello_real/__init__.py" in zf.namelist()
    # setuptools build dep was ingested once into Central Store, never duplicated in cache/builds or cache/wheels
    assert not (config.cache_dir / "builds").exists()
    assert not (config.cache_dir / "wheels").exists()
    assert "setuptools" in [sp.name for sp in ProjectManager(config).db.list_store_packages()]


def test_gc_and_stats_without_persistent_artifact_caches(
    pyshare_home: Path, config: PyShareConfig, tmp_path: Path, capsys, monkeypatch: pytest.MonkeyPatch
) -> None:
    base_py = resolve_base_interpreter()
    engine = BuildEngine(config)

    # Stats never expose build_cache_bytes and do not create cache/builds or cache/wheels
    st = compute_storage_stats(config, engine.db)
    assert not hasattr(st, "build_cache_bytes")
    assert cli_main(["--home", str(pyshare_home), "stats", "--json"]) == 0
    stats_json = json.loads(capsys.readouterr().out)
    assert "build_cache_bytes" not in stats_json
    assert not (config.cache_dir / "builds").exists()
    assert not (config.cache_dir / "wheels").exists()

    # General metadata cache cleanup works with gc --cache while live build staging stays protected
    meta_idx = MetadataIndex(config.cache_dir / "metadata")
    meta_file = config.cache_dir / "metadata" / "dummy.json"
    meta_file.parent.mkdir(parents=True, exist_ok=True)
    meta_file.write_text('{"ok": true}', encoding="utf-8")
    assert meta_idx.cache_dir == config.cache_dir / "metadata"

    live_build_dir = config.tmp_dir / "build-env-liveactive"
    live_build_dir.mkdir()
    (live_build_dir / "in_use.txt").write_text("active", encoding="utf-8")
    live_proc = subprocess.Popen([str(base_py), "-c", "import time; time.sleep(10)"])
    try:
        from pyshare.locks import get_proc_starttime

        journal = TransactionJournal(config)
        tx = journal.begin("package_build", "running_backend", {"owned_dirs": [str(live_build_dir)]})
        jp = journal.path_for(tx["tx_id"])
        jraw = json.loads(jp.read_text(encoding="utf-8"))
        jraw["pid"] = live_proc.pid
        jraw["proc_starttime"] = get_proc_starttime(live_proc.pid)
        jp.write_text(json.dumps(jraw), encoding="utf-8")

        rep_no_cache = run_gc(config, engine.db, include_cache=False)
        assert meta_file.is_file()
        assert (live_build_dir / "in_use.txt").is_file()
        assert rep_no_cache.reclaimed_cache_bytes == 0

        rep_dry = run_gc(config, engine.db, dry_run=True, include_cache=True)
        assert rep_dry.reclaimed_cache_bytes >= len('{"ok": true}')
        assert meta_file.is_file()

        rep_real = run_gc(config, engine.db, dry_run=False, include_cache=True)
        assert rep_real.errors == ()
        assert not meta_file.exists()
        assert (live_build_dir / "in_use.txt").is_file()
    finally:
        live_proc.terminate()
        live_proc.wait(timeout=2.0)

    # Error handling when deleting metadata cache files
    meta_file.write_text("{}", encoding="utf-8")
    monkeypatch.setattr("pyshare.gc.Path.unlink", lambda *_a, **_k: (_ for _ in ()).throw(PermissionError("eperm")))
    rep_err = run_gc(config, engine.db, include_cache=True)
    assert rep_err.errors
    assert any("Failed removing metadata cache file" in e for e in rep_err.errors)


def test_p1_l1_nondir_matching_stripped_prefix_rejected_tar_and_zip(tmp_path: Path) -> None:
    bad_tar = tmp_path / "p1_l1.tar.gz"
    with tarfile.open(bad_tar, "w:gz") as tf:
        payload = b"x = 1\n"
        ti_file = tarfile.TarInfo("pkg-1.0/sub/mod.py")
        ti_file.size = len(payload)
        tf.addfile(ti_file, io.BytesIO(payload))
        ti_sym = tarfile.TarInfo("pkg-1.0")
        ti_sym.type = tarfile.SYMTYPE
        ti_sym.linkname = "/etc"
        tf.addfile(ti_sym)

    with pytest.raises(SdistError, match="non-directory archive entry matching top-level prefix"):
        extract_sdist_safe(bad_tar, tmp_path / "out_tar")

    bad_zip = tmp_path / "p1_l1.zip"
    with zipfile.ZipFile(bad_zip, "w") as zf:
        zf.writestr("pkg-1.0/sub/mod.py", b"x = 1\n")
        zi = zipfile.ZipInfo("pkg-1.0")
        zi.external_attr = (stat.S_IFLNK | 0o777) << 16
        zf.writestr(zi, "sub")

    with pytest.raises(SdistError, match="non-directory zip entry matching top-level prefix"):
        extract_sdist_safe(bad_zip, tmp_path / "out_zip")
