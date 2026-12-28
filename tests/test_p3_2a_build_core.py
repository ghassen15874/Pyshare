"""Focused deterministic tests for PyShare P3.2a Native PEP 517/518 Build Core."""

from __future__ import annotations

import hashlib
import io
import json
import os
import stat
import sys
import tarfile
import time
import types
import zipfile
from pathlib import Path

import pytest

from pyshare.build_engine import BuildEngine
from pyshare.config import PyShareConfig
from pyshare.db import RegistryDB
from pyshare.env import inspect_python_env
from pyshare.exceptions import (
    BuildBackendError,
    BuildError,
    BuildTimeoutError,
    ConfigError,
    SdistError,
)
from pyshare.journal import TransactionJournal, recover_pending_transactions
from pyshare.pep517 import run_pep517_hook
from pyshare.project import ProjectManager
from pyshare.sdist import extract_sdist_safe, parse_build_system
from pyshare.toml_compat import (
    TOML_BACKEND_NAME,
    load_toml_file,
    loads_toml,
    select_toml_backend,
)
from tests.conftest import resolve_base_interpreter


def _synthetic_backend_module_code(
    *,
    pkg_name: str = "demo_pkg",
    version: str = "1.2.3",
    dynamic_reqs: list[str] | None = None,
    import_module_on_build: str | None = None,
    sleep_seconds: float = 0.0,
    raise_in_hook: str | None = None,
    noisy_stdout: bool = False,
    omit_optional_hooks: bool = False,
) -> str:
    dyn_literal = repr(list(dynamic_reqs or []))
    imp_check = (
        f"import {import_module_on_build}\n" if import_module_on_build else ""
    )
    raise_block = (
        f'if "{raise_in_hook}" == hook_name:\n        raise RuntimeError("synthetic backend failure in " + hook_name)\n'
        if raise_in_hook
        else ""
    )
    noise_block = (
        'print(\'{"ok": false, "fake": "stdout-poison"}\')\n'
        '    print("not-json warning line", file=sys.stderr)\n'
        if noisy_stdout
        else ""
    )
    sleep_block = f"time.sleep({sleep_seconds})\n" if sleep_seconds > 0 else ""

    optional_section = ""
    if not omit_optional_hooks:
        optional_section = f"""
def get_requires_for_build_wheel(config_settings=None):
    hook_name = "get_requires_for_build_wheel"
    {raise_block}
    {noise_block}
    _record_call(hook_name, config_settings)
    return {dyn_literal}

def get_requires_for_build_sdist(config_settings=None):
    hook_name = "get_requires_for_build_sdist"
    {raise_block}
    _record_call(hook_name, config_settings)
    return {dyn_literal}

def prepare_metadata_for_build_wheel(metadata_directory, config_settings=None):
    hook_name = "prepare_metadata_for_build_wheel"
    {raise_block}
    {noise_block}
    _record_call(hook_name, config_settings)
    dist_info = Path(metadata_directory) / "{pkg_name}-{version}.dist-info"
    dist_info.mkdir(parents=True, exist_ok=True)
    (dist_info / "METADATA").write_text(
        "Metadata-Version: 2.1\\nName: {pkg_name}\\nVersion: {version}\\n",
        encoding="utf-8",
    )
    return dist_info.name
"""

    return f'''
import base64
import hashlib
import json
import os
import sys
import tarfile
import time
import zipfile
from pathlib import Path

CALL_LOG_ENV = "PYSHARE_TEST_HOOK_LOG"

def _record_call(hook_name, config_settings):
    log_path = Path("hook_calls.jsonl")
    entry = {{
        "hook": hook_name,
        "config_settings": config_settings,
        "has_github_token": "GITHUB_TOKEN" in os.environ,
        "has_pythonpath": "PYTHONPATH" in os.environ,
        "isolated": getattr(sys.flags, "isolated", 0),
    }}
    with log_path.open("a", encoding="utf-8") as fh:
        fh.write(json.dumps(entry) + "\\n")

def _b64sha(data: bytes) -> str:
    return base64.urlsafe_b64encode(hashlib.sha256(data).digest()).rstrip(b"=").decode("ascii")

{optional_section}

def build_wheel(wheel_directory, config_settings=None, metadata_directory=None):
    hook_name = "build_wheel"
    {noise_block}
    {sleep_block}
    {raise_block}
    {imp_check}
    _record_call(hook_name, config_settings)
    whl_name = "{pkg_name}-{version}-py3-none-any.whl"
    whl_path = Path(wheel_directory) / whl_name
    dist_info = "{pkg_name}-{version}.dist-info"
    meta = f"Metadata-Version: 2.1\\nName: {pkg_name}\\nVersion: {version}\\n".encode("utf-8")
    wheel_meta = b"Wheel-Version: 1.0\\nGenerator: synth-pep517\\nRoot-Is-Purelib: true\\nTag: py3-none-any\\n"
    init_py = ("VALUE = 42\\nCONFIG = " + repr(config_settings) + "\\n").encode("utf-8")
    entries = {{
        "{pkg_name}/__init__.py": init_py,
        f"{{dist_info}}/METADATA": meta,
        f"{{dist_info}}/WHEEL": wheel_meta,
    }}
    if metadata_directory:
        (Path(wheel_directory) / ".used_metadata_dir").write_text(str(metadata_directory), encoding="utf-8")
    rec_lines = [f"{{p}},sha256={{_b64sha(b)}},{{len(b)}}" for p, b in entries.items()]
    rec_lines.append(f"{{dist_info}}/RECORD,,")
    entries[f"{{dist_info}}/RECORD"] = ("\\n".join(rec_lines) + "\\n").encode("utf-8")
    with zipfile.ZipFile(whl_path, "w") as zf:
        for p, b in entries.items():
            zi = zipfile.ZipInfo(p)
            zi.external_attr = 0o100644 << 16
            zf.writestr(zi, b)
    return whl_name

def build_sdist(sdist_directory, config_settings=None):
    hook_name = "build_sdist"
    {raise_block}
    _record_call(hook_name, config_settings)
    sdist_name = "{pkg_name}-{version}.tar.gz"
    sdist_path = Path(sdist_directory) / sdist_name
    import io
    with tarfile.open(sdist_path, "w:gz") as tf:
        payload = b"[project]\\nname = \\"{pkg_name}\\"\\nversion = \\"{version}\\"\\n"
        ti = tarfile.TarInfo("{pkg_name}-{version}/pyproject.toml")
        ti.size = len(payload)
        tf.addfile(ti, io.BytesIO(payload))
    return sdist_name
'''


def _make_tar_gz(path: Path, builder_fn) -> Path:
    with tarfile.open(path, "w:gz") as tf:
        builder_fn(tf)
    return path


def _add_tar_bytes(tf: tarfile.TarFile, name: str, data: bytes, mode: int = 0o644) -> None:
    ti = tarfile.TarInfo(name)
    ti.size = len(data)
    ti.mode = mode
    tf.addfile(ti, io.BytesIO(data))


# ---------------------------------------------------------------------------
# 1. TOML Compatibility
# ---------------------------------------------------------------------------


def test_toml_compatibility_versions_and_errors(tmp_path: Path) -> None:
    assert TOML_BACKEND_NAME == "tomllib"

    # Simulated Python 3.11+ chooses tomllib
    name_311, mod_311 = select_toml_backend(version_info=(3, 11, 0))
    assert name_311 == "tomllib"
    assert loads_toml('[build-system]\nrequires = ["setuptools"]\n', backend_module=mod_311)[
        "build-system"
    ]["requires"] == ["setuptools"]

    # Simulated Python 3.10 chooses tomli>=2 cleanly via centralized selector
    fake_tomli = types.ModuleType("tomli")
    fake_tomli.loads = lambda s: {"parsed_by": "tomli", "len": len(s)}
    fake_tomli.load = lambda fh: {"parsed_by": "tomli", "bytes": len(fh.read())}
    name_310, mod_310 = select_toml_backend(
        version_info=(3, 10, 12),
        importer=lambda mod_name: fake_tomli if mod_name == "tomli" else (_ for _ in ()).throw(ImportError(mod_name)),
    )
    assert name_310 == "tomli"
    assert loads_toml("a = 1\n", backend_module=mod_310)["parsed_by"] == "tomli"

    # Simulated Python 3.10 without tomli raises actionable ConfigError
    def _missing(_name: str):
        raise ImportError(_name)

    with pytest.raises(ConfigError, match="tomli>=2.0"):
        select_toml_backend(version_info=(3, 10, 9), importer=_missing)

    # Valid file & malformed TOML / non-UTF-8 / missing file checks
    good = tmp_path / "good.toml"
    good.write_text('[project]\nname = "alpha"\n', encoding="utf-8")
    assert load_toml_file(good)["project"]["name"] == "alpha"

    bad = tmp_path / "bad.toml"
    bad.write_text("[build-system\nrequires = [\n", encoding="utf-8")
    with pytest.raises(ConfigError, match="Invalid TOML"):
        load_toml_file(bad)

    bad_utf8 = tmp_path / "bad_utf8.toml"
    bad_utf8.write_bytes(b"\xff\xfe\x00\x00")
    with pytest.raises(ConfigError, match="not valid UTF-8"):
        load_toml_file(bad_utf8)

    with pytest.raises(ConfigError, match="not found"):
        load_toml_file(tmp_path / "missing.toml")


# ---------------------------------------------------------------------------
# 2. Valid and invalid [build-system] declarations
# ---------------------------------------------------------------------------


def test_build_system_declarations_valid_and_invalid(tmp_path: Path) -> None:
    # Missing pyproject.toml -> PEP 517 legacy defaults
    src_missing = tmp_path / "no_pyproject"
    src_missing.mkdir()
    spec = parse_build_system(src_missing)
    assert spec.is_legacy_default is True
    assert spec.requires == ("setuptools>=40.8.0",)
    assert spec.build_backend == "setuptools.build_meta:__legacy__"

    # Present pyproject.toml without [build-system] -> legacy defaults
    src_no_bs = tmp_path / "no_bs"
    src_no_bs.mkdir()
    (src_no_bs / "pyproject.toml").write_text('[project]\nname = "demo"\n', encoding="utf-8")
    spec2 = parse_build_system(src_no_bs)
    assert spec2.is_legacy_default is True
    assert spec2.project_name == "demo"

    # Valid explicit [build-system] with backend-path
    src_valid = tmp_path / "valid"
    (src_valid / "be").mkdir(parents=True)
    (src_valid / "pyproject.toml").write_text(
        '[build-system]\n'
        'requires = ["custom-backend>=1.0"]\n'
        'build-backend = "mybe:api"\n'
        'backend-path = ["be"]\n',
        encoding="utf-8",
    )
    spec3 = parse_build_system(src_valid)
    assert spec3.is_legacy_default is False
    assert spec3.requires == ("custom-backend>=1.0",)
    assert spec3.build_backend == "mybe:api"
    assert spec3.backend_path == ("be",)

    # Invalid cases
    bad_cases = [
        'build-system = "oops"\n',
        '[build-system]\nbuild-backend = "pkg.mod"\n',  # missing requires
        '[build-system]\nrequires = "setuptools"\n',
        '[build-system]\nrequires = [""]\n',
        '[build-system]\nrequires = ["bad pkg >= ?"]\n',
        '[build-system]\nrequires = []\nbuild-backend = "bad/backend"\n',
        '[build-system]\nrequires = []\nbackend-path = "be"\n',
    ]
    for idx, content in enumerate(bad_cases):
        bad_dir = tmp_path / f"bad_{idx}"
        bad_dir.mkdir(exist_ok=True)
        (bad_dir / "pyproject.toml").write_text(content, encoding="utf-8")
        with pytest.raises(SdistError):
            parse_build_system(bad_dir)


# ---------------------------------------------------------------------------
# 3, 4, 5, 6. Hooks, Static Reqs, Dynamic Reqs, config_settings & Env Isolation
# ---------------------------------------------------------------------------


def test_build_engine_hooks_static_dynamic_config_and_store_reuse(
    config: PyShareConfig, build_wheel, wheelhouse: Path, tmp_path: Path
) -> None:
    base_py = resolve_base_interpreter()

    # Build backend + dynamic helper wheels inside local wheelhouse (no PyPI)
    build_wheel(
        "dyn-helper",
        "1.0.0",
        files={"dyn_helper/__init__.py": "HELPER_MAGIC = 'ok'\n"},
    )
    build_wheel(
        "synth-backend",
        "1.0.0",
        files={
            "synth_backend/__init__.py": _synthetic_backend_module_code(
                pkg_name="demo_pkg",
                version="1.2.3",
                dynamic_reqs=["dyn-helper>=1.0"],
                import_module_on_build="dyn_helper",
                noisy_stdout=True,
            )
        },
    )

    src_dir = tmp_path / "demo_src"
    src_dir.mkdir()
    (src_dir / "pyproject.toml").write_text(
        '[build-system]\n'
        'requires = ["synth-backend>=1.0"]\n'
        'build-backend = "synth_backend"\n',
        encoding="utf-8",
    )

    engine = BuildEngine(config)
    cfg_settings = {"mode": "fast", "flag": ["one", "two"]}
    res_whl = engine.build(
        src_dir,
        out_dir=tmp_path / "dist_out",
        target_python=base_py,
        artifact_kind="wheel",
        config_settings=cfg_settings,
        find_links=[str(wheelhouse)],
        no_index=True,
        prepare_metadata=True,
    )

    assert res_whl.artifact_kind == "wheel"
    assert res_whl.artifact_path.is_file()
    assert res_whl.wheel_info is not None
    assert res_whl.wheel_info.name == "demo-pkg"
    assert res_whl.wheel_info.version == "1.2.3"
    assert res_whl.metadata_dir_name == "demo_pkg-1.2.3.dist-info"
    assert res_whl.dynamic_requires == ("dyn-helper>=1.0",)
    assert res_whl.stored_build_deps  # first build stores build deps centrally
    # Control channel isolated from noisy stdout/stderr:
    assert "fake" in res_whl.stdout
    assert "not-json warning line" in res_whl.stderr

    calls = [
        json.loads(line)
        for line in (src_dir / "hook_calls.jsonl").read_text(encoding="utf-8").splitlines()
    ]
    assert [c["hook"] for c in calls] == [
        "get_requires_for_build_wheel",
        "prepare_metadata_for_build_wheel",
        "build_wheel",
    ]
    for c in calls:
        assert c["config_settings"] == cfg_settings
        assert c["isolated"] == 1

    # Second build must REUSE both build deps from central store and build sdist cleanly
    res_sdist = engine.build(
        src_dir,
        out_dir=tmp_path / "dist_out_2",
        target_python=base_py,
        artifact_kind="sdist",
        config_settings={"sdist_opt": "yes"},
        find_links=[str(wheelhouse)],
        no_index=True,
    )
    assert res_sdist.artifact_kind == "sdist"
    assert res_sdist.artifact_path.name == "demo_pkg-1.2.3.tar.gz"
    assert res_sdist.reused_build_deps
    assert not res_sdist.stored_build_deps


def test_optional_hooks_omitted_and_pep660_rejected(
    config: PyShareConfig, tmp_path: Path
) -> None:
    base_py = resolve_base_interpreter()
    src_dir = tmp_path / "minimal_be_src"
    (src_dir / "in_tree_be").mkdir(parents=True)
    (src_dir / "in_tree_be" / "minbe.py").write_text(
        _synthetic_backend_module_code(
            pkg_name="min_pkg",
            version="0.5.0",
            omit_optional_hooks=True,
        ),
        encoding="utf-8",
    )
    (src_dir / "pyproject.toml").write_text(
        '[build-system]\n'
        'requires = []\n'
        'build-backend = "minbe"\n'
        'backend-path = ["in_tree_be"]\n',
        encoding="utf-8",
    )

    engine = BuildEngine(config)
    res = engine.build(
        src_dir,
        out_dir=tmp_path / "out_min",
        target_python=base_py,
        prepare_metadata=True,
    )
    assert res.artifact_path.is_file()
    assert res.metadata_dir_name is None  # prepare_metadata gracefully skipped
    assert res.dynamic_requires == ()

    # PEP 660 editable hooks must be rejected in P3.2a
    with pytest.raises(BuildBackendError, match="reserved for P3.3"):
        run_pep517_hook(
            python_executable=base_py,
            source_dir=src_dir,
            build_backend="minbe",
            hook="build_editable",
            backend_path=["in_tree_be"],
        )


# ---------------------------------------------------------------------------
# 7, 8, 9, 10. backend-path Validation, Channel/Env Isolation, Errors, Timeout
# ---------------------------------------------------------------------------


def test_backend_path_security_and_worker_enforcement(tmp_path: Path) -> None:
    base_py = resolve_base_interpreter()
    outside = tmp_path / "outside_dir"
    outside.mkdir()
    src = tmp_path / "pkg_src"
    src.mkdir()
    (src / "good_sub").mkdir()
    (src / "sym_escape").symlink_to(outside)

    for bad_bp in (["../outside_dir"], ["/etc"], ["sym_escape"], ["missing_dir"]):
        (src / "pyproject.toml").write_text(
            '[build-system]\nrequires = []\nbuild-backend = "be"\n'
            + f"backend-path = {json.dumps(bad_bp)}\n",
            encoding="utf-8",
        )
        with pytest.raises(SdistError):
            parse_build_system(src)

        # Defense-in-depth inside worker too
        with pytest.raises(BuildBackendError):
            run_pep517_hook(
                python_executable=base_py,
                source_dir=src,
                build_backend="be",
                hook="get_requires_for_build_wheel",
                backend_path=bad_bp,
            )


def test_control_channel_env_scrubbing_exceptions_and_timeout(
    config: PyShareConfig, tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    base_py = resolve_base_interpreter()
    monkeypatch.setenv("GITHUB_TOKEN", "secret-token-should-not-leak")
    monkeypatch.setenv("PYTHONPATH", "/tmp/evil-pythonpath")

    src = tmp_path / "src_ctrl"
    (src / "be").mkdir(parents=True)
    (src / "be" / "goodbe.py").write_text(
        _synthetic_backend_module_code(noisy_stdout=True),
        encoding="utf-8",
    )
    (src / "be" / "failbe.py").write_text(
        _synthetic_backend_module_code(raise_in_hook="build_wheel", noisy_stdout=True),
        encoding="utf-8",
    )
    (src / "be" / "slowbe.py").write_text(
        _synthetic_backend_module_code(sleep_seconds=10.0),
        encoding="utf-8",
    )

    out_dir = tmp_path / "out"
    out_dir.mkdir()

    # Env scrubbing + separate control channel
    res = run_pep517_hook(
        python_executable=base_py,
        source_dir=src,
        build_backend="goodbe",
        hook="build_wheel",
        backend_path=["be"],
        wheel_directory=out_dir,
    )
    assert res.result == "demo_pkg-1.2.3-py3-none-any.whl"
    assert '"fake": "stdout-poison"' in res.stdout
    call_rec = json.loads((src / "hook_calls.jsonl").read_text(encoding="utf-8").splitlines()[-1])
    assert call_rec["has_github_token"] is False
    assert call_rec["has_pythonpath"] is False
    assert call_rec["isolated"] == 1

    # Backend exception surfaced cleanly with stdout/stderr diagnostics
    with pytest.raises(BuildBackendError, match="synthetic backend failure in build_wheel") as exc_info:
        run_pep517_hook(
            python_executable=base_py,
            source_dir=src,
            build_backend="failbe",
            hook="build_wheel",
            backend_path=["be"],
            wheel_directory=out_dir,
        )
    assert exc_info.value.error_type == "RuntimeError"
    assert "stdout-poison" in exc_info.value.stdout
    assert "not-json warning line" in exc_info.value.stderr

    # Hard nonzero subprocess exit (os._exit) without control response
    (src / "be" / "crashbe.py").write_text(
        "import os\ndef build_wheel(wheel_directory, config_settings=None, metadata_directory=None):\n    os._exit(42)\n",
        encoding="utf-8",
    )
    with pytest.raises(BuildBackendError, match="exited with code 42") as crash_exc:
        run_pep517_hook(
            python_executable=base_py,
            source_dir=src,
            build_backend="crashbe",
            hook="build_wheel",
            backend_path=["be"],
            wheel_directory=out_dir,
        )
    assert crash_exc.value.returncode == 42

    # Subprocess timeout kills backend + cleans task dirs via BuildEngine
    (src / "pyproject.toml").write_text(
        '[build-system]\nrequires = []\nbuild-backend = "slowbe"\nbackend-path = ["be"]\n',
        encoding="utf-8",
    )
    engine = BuildEngine(config)
    with pytest.raises(BuildTimeoutError):
        engine.build(src, out_dir=tmp_path / "dist_to", target_python=base_py, timeout=0.4)
    assert not any(p.name.startswith("build-") for p in config.tmp_dir.iterdir())


# ---------------------------------------------------------------------------
# 11 & 12. Malicious Archive Traversal, Symlink/Hardlink Escapes, Safe Unpack
# ---------------------------------------------------------------------------


def test_malicious_sdist_archives_rejected(tmp_path: Path) -> None:
    # 1. Path traversal tar
    tar_trav = _make_tar_gz(
        tmp_path / "trav.tar.gz",
        lambda tf: _add_tar_bytes(tf, "pkg-1.0/../../escape.txt", b"evil"),
    )
    with pytest.raises(SdistError, match="traversal"):
        extract_sdist_safe(tar_trav, tmp_path / "out_1")

    # 2. Absolute path tar
    tar_abs = _make_tar_gz(
        tmp_path / "abs.tar.gz",
        lambda tf: _add_tar_bytes(tf, "/etc/evil", b"evil"),
    )
    with pytest.raises(SdistError, match="Absolute"):
        extract_sdist_safe(tar_abs, tmp_path / "out_2")

    # 3. Symlink escape tar
    def _build_sym_escape(tf: tarfile.TarFile) -> None:
        _add_tar_bytes(tf, "pkg-1.0/pyproject.toml", b"[project]\nname='x'\n")
        ti = tarfile.TarInfo("pkg-1.0/escape_link")
        ti.type = tarfile.SYMTYPE
        ti.linkname = "../../etc/passwd"
        tf.addfile(ti)

    tar_sym = _make_tar_gz(tmp_path / "sym.tar.gz", _build_sym_escape)
    with pytest.raises(SdistError, match="Symlink escape"):
        extract_sdist_safe(tar_sym, tmp_path / "out_3")

    # 4. Writing through symlink ancestor inside archive
    def _build_sym_traverse(tf: tarfile.TarFile) -> None:
        ti = tarfile.TarInfo("pkg-1.0/sub")
        ti.type = tarfile.SYMTYPE
        ti.linkname = "."
        tf.addfile(ti)
        _add_tar_bytes(tf, "pkg-1.0/sub/file.txt", b"hi")

    tar_sym_walk = _make_tar_gz(tmp_path / "sym_walk.tar.gz", _build_sym_traverse)
    with pytest.raises(SdistError, match="symlink ancestor"):
        extract_sdist_safe(tar_sym_walk, tmp_path / "out_4")

    # 5. Hardlink escape tar
    def _build_hardlink_escape(tf: tarfile.TarFile) -> None:
        _add_tar_bytes(tf, "pkg-1.0/pyproject.toml", b"[project]\nname='x'\n")
        ti = tarfile.TarInfo("pkg-1.0/evil_hardlink")
        ti.type = tarfile.LNKTYPE
        ti.linkname = "../../etc/passwd"
        tf.addfile(ti)

    tar_hl = _make_tar_gz(tmp_path / "hardlink.tar.gz", _build_hardlink_escape)
    with pytest.raises(SdistError, match="Hardlink escape|traversal"):
        extract_sdist_safe(tar_hl, tmp_path / "out_5")

    # 6. Device node tar
    def _build_fifo(tf: tarfile.TarFile) -> None:
        ti = tarfile.TarInfo("pkg-1.0/devfifo")
        ti.type = tarfile.FIFOTYPE
        tf.addfile(ti)

    tar_dev = _make_tar_gz(tmp_path / "fifo.tar.gz", _build_fifo)
    with pytest.raises(SdistError, match="special/device"):
        extract_sdist_safe(tar_dev, tmp_path / "out_6")

    # 7. Duplicate/conflicting entries tar
    def _build_dup(tf: tarfile.TarFile) -> None:
        _add_tar_bytes(tf, "pkg-1.0/a.py", b"1")
        _add_tar_bytes(tf, "pkg-1.0/a.py", b"2")

    tar_dup = _make_tar_gz(tmp_path / "dup.tar.gz", _build_dup)
    with pytest.raises(SdistError, match="Duplicate"):
        extract_sdist_safe(tar_dup, tmp_path / "out_7")

    # 8. Size bomb cap check
    tar_big = _make_tar_gz(
        tmp_path / "big.tar.gz",
        lambda tf: _add_tar_bytes(tf, "pkg-1.0/big.bin", b"A" * 2048),
    )
    with pytest.raises(SdistError, match="exceeds limit"):
        extract_sdist_safe(tar_big, tmp_path / "out_8", max_member_bytes=1024)

    # 9. Malicious zip symlink escape
    zip_sym = tmp_path / "bad_sym.zip"
    with zipfile.ZipFile(zip_sym, "w") as zf:
        zi = zipfile.ZipInfo("pkg-1.0/link")
        zi.external_attr = (stat.S_IFLNK | 0o777) << 16
        zf.writestr(zi, "../outside")
    with pytest.raises(SdistError, match="Symlink escape"):
        extract_sdist_safe(zip_sym, tmp_path / "out_9")


def test_safe_sdist_extraction_preserves_archive_and_strips_wrapper(tmp_path: Path) -> None:
    def _build_valid(tf: tarfile.TarFile) -> None:
        _add_tar_bytes(tf, "pkg-1.0/pyproject.toml", b"[build-system]\nrequires = []\n")
        _add_tar_bytes(tf, "pkg-1.0/pkg/__init__.py", b"x = 1\n")
        ti = tarfile.TarInfo("pkg-1.0/pkg/__init_alias__.py")
        ti.type = tarfile.LNKTYPE
        ti.linkname = "pkg-1.0/pkg/__init__.py"
        tf.addfile(ti)

    archive = _make_tar_gz(tmp_path / "pkg-1.0.tar.gz", _build_valid)
    before_sha = hashlib.sha256(archive.read_bytes()).hexdigest()

    dest = tmp_path / "unpacked"
    res = extract_sdist_safe(archive, dest)
    assert res.stripped_prefix == "pkg-1.0"
    assert (dest / "pyproject.toml").is_file()
    assert (dest / "pkg" / "__init__.py").is_file()
    assert (dest / "pkg" / "__init_alias__.py").read_text(encoding="utf-8") == "x = 1\n"
    assert hashlib.sha256(archive.read_bytes()).hexdigest() == before_sha


def test_build_engine_from_sdist_archive_end_to_end(
    config: PyShareConfig, tmp_path: Path
) -> None:
    base_py = resolve_base_interpreter()
    be_code = _synthetic_backend_module_code(pkg_name="arc_pkg", version="0.9.1")
    pyproject = (
        '[build-system]\nrequires = []\nbuild-backend = "arcbe"\nbackend-path = ["_be"]\n'
    ).encode("utf-8")

    sdist_tar = _make_tar_gz(
        tmp_path / "arc_pkg-0.9.1.tar.gz",
        lambda tf: (
            _add_tar_bytes(tf, "arc_pkg-0.9.1/pyproject.toml", pyproject),
            _add_tar_bytes(tf, "arc_pkg-0.9.1/_be/arcbe.py", be_code.encode("utf-8")),
        ),
    )

    engine = BuildEngine(config)
    res = engine.build(
        sdist_tar,
        out_dir=tmp_path / "arc_dist",
        target_python=base_py,
    )
    assert res.extraction is not None
    assert res.extraction.stripped_prefix == "arc_pkg-0.9.1"
    assert res.artifact_filename == "arc_pkg-0.9.1-py3-none-any.whl"
    assert res.artifact_path.is_file()
    assert not any(p.name.startswith("build-") for p in config.tmp_dir.iterdir())


# ---------------------------------------------------------------------------
# 13, 14, 15, 16. Cleanup Ownership, Recovery, Zero Project/Store Side Effects
# ---------------------------------------------------------------------------


def test_cleanup_ownership_and_interrupted_build_recovery(
    config: PyShareConfig, tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    base_py = resolve_base_interpreter()
    unrelated_in_tmp = config.tmp_dir / "keep-unrelated-work"
    unrelated_in_tmp.mkdir(parents=True)
    (unrelated_in_tmp / "notes.txt").write_text("do not delete", encoding="utf-8")

    unrelated_outside = tmp_path / "outside-important"
    unrelated_outside.mkdir()
    (unrelated_outside / "keep.txt").write_text("precious", encoding="utf-8")

    # Simulate crashed package_build journal with BOTH task dirs and a bogus out-of-scope dir
    task_env = config.tmp_dir / "build-env-deadbeef"
    task_out = config.tmp_dir / "build-out-deadbeef"
    task_env.mkdir()
    task_out.mkdir()
    (task_out / "partial.whl").write_bytes(b"corrupt")

    journal = TransactionJournal(config)
    tx = journal.begin(
        "package_build",
        "running_backend",
        {
            "owned_dirs": [
                str(task_env),
                str(task_out),
                str(unrelated_in_tmp),
                str(unrelated_outside),
            ]
        },
    )
    # Mark dead PID so recovery processes it immediately
    journal.advance(tx, "running_backend")
    j_path = journal.path_for(tx["tx_id"])
    raw = json.loads(j_path.read_text(encoding="utf-8"))
    raw["pid"] = 999999
    raw["proc_starttime"] = "1"
    j_path.write_text(json.dumps(raw), encoding="utf-8")

    db = RegistryDB(config)
    report = recover_pending_transactions(config, db)
    assert report.ok
    assert any(a.kind == "package_build" and a.outcome == "rolled_back" for a in report.actions)
    assert not task_env.exists()
    assert not task_out.exists()
    assert (unrelated_in_tmp / "notes.txt").is_file()
    assert (unrelated_outside / "keep.txt").is_file()
    assert not j_path.exists()

    # Idempotent re-run
    report2 = recover_pending_transactions(config, db)
    assert report2.ok
    assert report2.actions == []

    # Simulated disk-full cleans own dirs and journal cleanly
    src = tmp_path / "diskfull_src"
    src.mkdir()
    (src / "pyproject.toml").write_text("[build-system]\nrequires = []\n", encoding="utf-8")
    engine = BuildEngine(config)
    Usage = type("Usage", (), {"total": 100, "used": 99, "free": 1})
    monkeypatch.setattr("shutil.disk_usage", lambda _p: Usage())
    with pytest.raises(BuildError, match="Insufficient free space"):
        engine.build(src, target_python=base_py, min_free_bytes=1024)
    assert not list(config.journal_dir.glob("package_build-*.json"))
    assert (unrelated_in_tmp / "notes.txt").is_file()


def test_no_target_env_leak_and_no_partial_store_registration(
    config: PyShareConfig, build_wheel, wheelhouse: Path, tmp_path: Path
) -> None:
    base_py = resolve_base_interpreter()
    build_wheel("app-lib", "0.1.0")
    build_wheel(
        "isolated-only-be",
        "1.0.0",
        files={
            "isolated_only_be/__init__.py": _synthetic_backend_module_code(
                pkg_name="built_pkg", version="2.0.0"
            )
        },
    )
    build_wheel(
        "broken-be",
        "1.0.0",
        files={
            "broken_be/__init__.py": _synthetic_backend_module_code(
                pkg_name="never_stored", version="1.0.0", raise_in_hook="build_wheel"
            )
        },
    )

    pm = ProjectManager(config)
    proj_dir = tmp_path / "myproj"
    proj = pm.create_project("myproj", project_dir=proj_dir, python=base_py)
    pm.install(proj, specs=["app-lib==0.1.0"], find_links=[str(wheelhouse)], no_index=True)

    proj_env = inspect_python_env(Path(proj.env_path))
    manifest_before = (proj_dir / "pyshare.json").read_text(encoding="utf-8")
    lock_before = (proj_dir / "pyshare.lock").read_text(encoding="utf-8")
    proj_links_before = pm.db.get_project_packages(proj.id)

    src = tmp_path / "built_src"
    src.mkdir()
    (src / "pyproject.toml").write_text(
        '[build-system]\nrequires = ["isolated-only-be==1.0.0"]\nbuild-backend = "isolated_only_be"\n',
        encoding="utf-8",
    )

    engine = BuildEngine(config)
    res = engine.build(
        src,
        out_dir=tmp_path / "built_dist",
        target_env_info=proj_env,
        find_links=[str(wheelhouse)],
        no_index=True,
    )
    assert res.artifact_path.is_file()

    # Target project environment, manifest, lockfile, and links untouched
    assert not (proj_env.site_packages / "isolated_only_be").exists()
    assert (proj_dir / "pyshare.json").read_text(encoding="utf-8") == manifest_before
    assert (proj_dir / "pyshare.lock").read_text(encoding="utf-8") == lock_before
    assert pm.db.get_project_packages(proj.id) == proj_links_before

    # Built output wheel itself must NOT be registered into ~/.pyshare/store/
    store_names = {sp.name for sp in pm.db.list_store_packages()}
    assert "built-pkg" not in store_names
    assert "isolated-only-be" in store_names  # build dep stored cleanly

    # Failing build must also register ZERO built artifacts
    bad_src = tmp_path / "bad_built_src"
    bad_src.mkdir()
    (bad_src / "pyproject.toml").write_text(
        '[build-system]\nrequires = ["broken-be==1.0.0"]\nbuild-backend = "broken_be"\n',
        encoding="utf-8",
    )
    with pytest.raises(BuildBackendError):
        engine.build(
            bad_src,
            out_dir=tmp_path / "bad_dist",
            target_env_info=proj_env,
            find_links=[str(wheelhouse)],
            no_index=True,
        )
    assert "never-stored" not in {sp.name for sp in pm.db.list_store_packages()}
    assert not any((tmp_path / "bad_dist").glob("*.whl")) if (tmp_path / "bad_dist").exists() else True
