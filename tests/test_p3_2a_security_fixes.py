"""Regression tests for PyShare P3.2a mandatory security & correctness fixes (F-01 to F-06)."""

from __future__ import annotations

import base64
import hashlib
import io
import json
import os
import signal
import stat
import subprocess
import sys
import tarfile
import threading
import time
import types
import zipfile
from pathlib import Path

import pytest

from pyshare.build_engine import BuildEngine
from pyshare.config import PyShareConfig
from pyshare.db import RegistryDB
from pyshare.exceptions import (
    BuildBackendError,
    BuildTimeoutError,
    CompatibilityError,
    ConfigError,
    LockTimeoutError,
    SdistError,
)
from pyshare.gc import run_gc
from pyshare.journal import TransactionJournal, recover_pending_transactions
from pyshare.locks import LockManager
from pyshare.pep517 import run_pep517_hook
from pyshare.sdist import extract_sdist_safe
from pyshare.toml_compat import loads_toml, select_toml_backend
from tests.conftest import find_base_interpreter_for_minor, resolve_base_interpreter


def _make_tar_gz(path: Path, builder_fn) -> Path:
    with tarfile.open(path, "w:gz") as tf:
        builder_fn(tf)
    return path


def _add_tar_bytes(tf: tarfile.TarFile, name: str, data: bytes, mode: int = 0o644) -> None:
    ti = tarfile.TarInfo(name)
    ti.size = len(data)
    ti.mode = mode
    tf.addfile(ti, io.BytesIO(data))


def _add_tar_sym(tf: tarfile.TarFile, name: str, linkname: str) -> None:
    ti = tarfile.TarInfo(name)
    ti.type = tarfile.SYMTYPE
    ti.linkname = linkname
    tf.addfile(ti)


def _add_tar_dir(tf: tarfile.TarFile, name: str) -> None:
    ti = tarfile.TarInfo(name)
    ti.type = tarfile.DIRTYPE
    ti.mode = 0o755
    tf.addfile(ti)


def _spoof_zip_declared_size(zip_path: Path, spoof_size: int = 1) -> None:
    """Rewrite declared uncompressed file_size fields in a single-entry ZIP to spoof size."""
    import struct

    data = bytearray(zip_path.read_bytes())
    # Patch Local File Header uncompressed size (offset 22, 4 bytes little-endian)
    assert data[:4] == b"PK\x03\x04"
    struct.pack_into("<I", data, 22, spoof_size)
    # Patch Central Directory header uncompressed size (offset 24 from PK\x01\x02)
    cd_idx = data.index(b"PK\x01\x02")
    struct.pack_into("<I", data, cd_idx + 24, spoof_size)
    zip_path.write_bytes(bytes(data))


def _b64sha(data: bytes) -> str:
    return base64.urlsafe_b64encode(hashlib.sha256(data).digest()).rstrip(b"=").decode("ascii")


# ---------------------------------------------------------------------------
# F-01: Archive Symlink-Ancestor Bypass & Order-Independent Validation
# ---------------------------------------------------------------------------


def test_f01_tar_and_zip_order_independent_conflicts_and_symlink_escapes(tmp_path: Path) -> None:
    # 1. Child entry appears BEFORE symlink ancestor (tar)
    tar_child_first = _make_tar_gz(
        tmp_path / "child_first.tar.gz",
        lambda tf: (
            _add_tar_bytes(tf, "pkg-1.0/sub/payload.py", b"evil = 1\n"),
            _add_tar_sym(tf, "pkg-1.0/sub", "."),
        ),
    )
    with pytest.raises(SdistError, match="symlink ancestor"):
        extract_sdist_safe(tar_child_first, tmp_path / "out_1")

    # 2. Child entry appears BEFORE symlink ancestor (zip)
    zip_child_first = tmp_path / "child_first.zip"
    with zipfile.ZipFile(zip_child_first, "w") as zf:
        zf.writestr("pkg-1.0/sub/payload.py", b"evil = 1\n")
        zi = zipfile.ZipInfo("pkg-1.0/sub")
        zi.external_attr = (stat.S_IFLNK | 0o777) << 16
        zf.writestr(zi, ".")
    with pytest.raises(SdistError, match="symlink ancestor"):
        extract_sdist_safe(zip_child_first, tmp_path / "out_2")

    # 3. Symlink appears BEFORE child entry
    tar_sym_first = _make_tar_gz(
        tmp_path / "sym_first.tar.gz",
        lambda tf: (
            _add_tar_sym(tf, "pkg-1.0/sub", "."),
            _add_tar_bytes(tf, "pkg-1.0/sub/payload.py", b"evil = 1\n"),
        ),
    )
    with pytest.raises(SdistError, match="symlink ancestor"):
        extract_sdist_safe(tar_sym_first, tmp_path / "out_3")

    # 4. Multi-segment symlink prefix + escape chain:
    #    d1/d2/d3/l1 -> ../../.. (lands at root `.`, looks safe lexically!)
    #    l2 -> d1/d2/d3/l1/../../outside (lexically normalizes to d1/d2/outside, ACTUALLY escapes root!)
    tar_chain_escape = _make_tar_gz(
        tmp_path / "chain_escape.tar.gz",
        lambda tf: (
            _add_tar_sym(tf, "pkg-1.0/l2", "d1/d2/d3/l1/../../outside"),
            _add_tar_sym(tf, "pkg-1.0/d1/d2/d3/l1", "../../.."),
        ),
    )
    with pytest.raises(SdistError, match="escape"):
        extract_sdist_safe(tar_chain_escape, tmp_path / "out_4")

    # 5. Symlink cycle
    tar_cycle = _make_tar_gz(
        tmp_path / "cycle.tar.gz",
        lambda tf: (
            _add_tar_sym(tf, "pkg-1.0/a", "b"),
            _add_tar_sym(tf, "pkg-1.0/b", "a"),
        ),
    )
    with pytest.raises(SdistError, match="Cyclic|deep symlink"):
        extract_sdist_safe(tar_cycle, tmp_path / "out_5")

    # 6. File-as-ancestor collision (file before child, and child before file)
    for idx, order in enumerate(("file_first", "child_first")):
        p = _make_tar_gz(
            tmp_path / f"file_anc_{order}.tar.gz",
            lambda tf, o=order: (
                (
                    _add_tar_bytes(tf, "pkg-1.0/sub", b"notadir"),
                    _add_tar_bytes(tf, "pkg-1.0/sub/file.txt", b"x"),
                )
                if o == "file_first"
                else (
                    _add_tar_bytes(tf, "pkg-1.0/sub/file.txt", b"x"),
                    _add_tar_bytes(tf, "pkg-1.0/sub", b"notadir"),
                )
            ),
        )
        with pytest.raises(SdistError, match="collides|non-directory"):
            extract_sdist_safe(p, tmp_path / f"out_6_{idx}")

    # 7. Duplicate normalized paths (e.g., `./pkg-1.0/a.py` and `pkg-1.0/a.py`)
    tar_dup_norm = _make_tar_gz(
        tmp_path / "dup_norm.tar.gz",
        lambda tf: (
            _add_tar_bytes(tf, "pkg-1.0/a.py", b"1"),
            _add_tar_bytes(tf, "./pkg-1.0/a.py", b"2"),
        ),
    )
    with pytest.raises(SdistError, match="Duplicate"):
        extract_sdist_safe(tar_dup_norm, tmp_path / "out_7")

    # 8. Valid ordinary archive with explicit + implicit dirs & valid relative symlink extracts cleanly
    valid_tar = _make_tar_gz(
        tmp_path / "valid.tar.gz",
        lambda tf: (
            _add_tar_dir(tf, "pkg-1.0/sub"),
            _add_tar_bytes(tf, "pkg-1.0/sub/mod.py", b"OK = True\n"),
            _add_tar_bytes(tf, "pkg-1.0/deep/nested/item.py", b"X = 1\n"),
            _add_tar_sym(tf, "pkg-1.0/alias.py", "sub/mod.py"),
        ),
    )
    res = extract_sdist_safe(valid_tar, tmp_path / "valid_out")
    assert res.file_count == 2
    assert (tmp_path / "valid_out" / "alias.py").resolve() == (
        tmp_path / "valid_out" / "sub" / "mod.py"
    ).resolve()


# ---------------------------------------------------------------------------
# F-02: Zip Symlink Memory Bounding & Normalized Archive Exceptions
# ---------------------------------------------------------------------------


def test_f02_zip_symlink_bounds_and_corrupt_archives_raise_sdist_error(tmp_path: Path) -> None:
    # 1. ZIP symlink with oversized decompressed payload AND spoofed declared file_size=1
    oversized_target = "a/" * 2500 + "end"  # > 4096 bytes
    spoof_zip = tmp_path / "spoof_sym.zip"
    with zipfile.ZipFile(spoof_zip, "w", compression=zipfile.ZIP_DEFLATED) as zf:
        zi = zipfile.ZipInfo("pkg-1.0/biglink")
        zi.external_attr = (stat.S_IFLNK | 0o777) << 16
        zf.writestr(zi, oversized_target.encode("utf-8"))
    _spoof_zip_declared_size(spoof_zip, spoof_size=1)
    with pytest.raises(SdistError, match="actual limit|BadZipFile|CRC|Corrupt"):
        extract_sdist_safe(spoof_zip, tmp_path / "out_spoof")

    # 2. Honest oversized zip symlink (> 4096 bytes)
    big_sym_zip = tmp_path / "big_sym.zip"
    with zipfile.ZipFile(big_sym_zip, "w") as zf:
        zi = zipfile.ZipInfo("pkg-1.0/biglink")
        zi.external_attr = (stat.S_IFLNK | 0o777) << 16
        zf.writestr(zi, ("x" * 5000).encode("utf-8"))
    with pytest.raises(SdistError, match="Excessive zip symlink target size"):
        extract_sdist_safe(big_sym_zip, tmp_path / "out_bigsym")

    # 3. Invalid UTF-8 symlink target encoding in ZIP
    bad_utf8_zip = tmp_path / "bad_utf8.zip"
    with zipfile.ZipFile(bad_utf8_zip, "w") as zf:
        zi = zipfile.ZipInfo("pkg-1.0/badlink")
        zi.external_attr = (stat.S_IFLNK | 0o777) << 16
        zf.writestr(zi, b"\xff\xfe\xfd")
    with pytest.raises(SdistError, match="Invalid UTF-8 symlink target"):
        extract_sdist_safe(bad_utf8_zip, tmp_path / "out_utf8")

    # 4. Corrupt ZIP central directory (EOCD points to truncated/corrupt CD offset)
    import struct

    bad_cd_zip = tmp_path / "corrupt_cd.zip"
    eocd = struct.pack("<IHHHHIIH", 0x06054B50, 0, 0, 1, 1, 64, 9999, 0)
    bad_cd_zip.write_bytes(b"garbage_prefix" + eocd)
    with pytest.raises(SdistError):
        extract_sdist_safe(bad_cd_zip, tmp_path / "out_cd")

    # 5. Corrupt ZIP member data (bit-flip compressed member payload)
    corrupt_member_zip = tmp_path / "corrupt_member.zip"
    with zipfile.ZipFile(corrupt_member_zip, "w", compression=zipfile.ZIP_DEFLATED) as zf:
        zf.writestr("pkg-1.0/hello.py", b"print('hello world') * 20\n" * 30)
    raw_z = bytearray(corrupt_member_zip.read_bytes())
    raw_z[40] ^= 0xFF
    corrupt_member_zip.write_bytes(bytes(raw_z))
    with pytest.raises(SdistError):
        extract_sdist_safe(corrupt_member_zip, tmp_path / "out_cmem")

    # 6. Truncated TAR archive
    valid_tar = _make_tar_gz(
        tmp_path / "full.tar.gz",
        lambda tf: _add_tar_bytes(tf, "pkg-1.0/mod.py", b"data = 'hello'\n" * 200),
    )
    trunc_tar = tmp_path / "trunc.tar.gz"
    raw_t = valid_tar.read_bytes()
    trunc_tar.write_bytes(raw_t[: max(10, len(raw_t) // 2)])
    with pytest.raises(SdistError):
        extract_sdist_safe(trunc_tar, tmp_path / "out_trunc")

    # 7. Corrupt gzip payload in TAR
    bad_tar = tmp_path / "corrupt.tar.gz"
    bad_tar.write_bytes(b"\x1f\x8b\x08\x00" + b"\xff" * 64)
    with pytest.raises(SdistError):
        extract_sdist_safe(bad_tar, tmp_path / "out_corrupt_tar")

    # 8. Valid compressed ZIP still extracts cleanly
    ok_zip = tmp_path / "valid.zip"
    with zipfile.ZipFile(ok_zip, "w", compression=zipfile.ZIP_DEFLATED) as zf:
        zf.writestr("pkg-1.0/mod.py", b"VAL = 99\n")
    res = extract_sdist_safe(ok_zip, tmp_path / "out_ok_zip")
    assert res.file_count == 1
    assert (tmp_path / "out_ok_zip" / "mod.py").read_text(encoding="utf-8") == "VAL = 99\n"


# ---------------------------------------------------------------------------
# F-03: Worker Early-Exit, BrokenPipeError & Control FD Non-Inheritance
# ---------------------------------------------------------------------------


def test_f03_worker_early_exit_broken_pipe_and_control_fd_cloexec(tmp_path: Path) -> None:
    base_py = resolve_base_interpreter()
    src = tmp_path / "src_f03"
    (src / "be").mkdir(parents=True)

    # Wrapper script posing as Python executable: emits diagnostics, ignores request-fd, exits 7 immediately
    early_exit_wrapper = tmp_path / "early_exit_py.sh"
    early_exit_wrapper.write_text(
        "#!/bin/sh\n"
        "echo 'wrapper stdout hint'\n"
        "echo 'wrapper stderr failure' >&2\n"
        "exit 7\n",
        encoding="utf-8",
    )
    os.chmod(early_exit_wrapper, 0o755)

    # Pass large config_settings (>128 KiB) so parent os.write hits BrokenPipeError deterministically
    big_cfg = {"blob": "X" * 200_000}
    with pytest.raises(BuildBackendError) as exc_info:
        run_pep517_hook(
            python_executable=early_exit_wrapper,
            source_dir=src,
            build_backend="unused",
            hook="build_wheel",
            config_settings=big_cfg,
            wheel_directory=tmp_path,
        )
    assert exc_info.value.returncode == 7
    assert "wrapper stdout hint" in exc_info.value.stdout
    assert "wrapper stderr failure" in exc_info.value.stderr

    # Verify grandchild spawned by backend CANNOT retain or write to worker's control pipe FD
    (src / "be" / "fdcheck_be.py").write_text(
        """
import json, os, subprocess, sys
from pathlib import Path

def _fd_targets():
    targets = {}
    for entry in os.listdir("/proc/self/fd"):
        if not entry.isdigit():
            continue
        fd = int(entry)
        if fd <= 2:
            continue
        try:
            targets[fd] = os.readlink(f"/proc/self/fd/{fd}")
        except OSError:
            pass
    return targets

def get_requires_for_build_wheel(config_settings=None):
    worker_targets = _fd_targets()
    child_code = (
        "import json, os\\n"
        "targets = {}\\n"
        "for e in os.listdir('/proc/self/fd'):\\n"
        "    if e.isdigit() and int(e) > 2:\\n"
        "        try: targets[e] = os.readlink(f'/proc/self/fd/{e}')\\n"
        "        except OSError: pass\\n"
        "print(json.dumps(targets))\\n"
    )
    out = subprocess.check_output([sys.executable, "-c", child_code], text=True)
    child_targets = json.loads(out.strip())
    Path("fd_audit.json").write_text(
        json.dumps({"worker_targets": worker_targets, "child_targets": child_targets}),
        encoding="utf-8",
    )
    return []
""",
        encoding="utf-8",
    )
    res = run_pep517_hook(
        python_executable=base_py,
        source_dir=src,
        build_backend="fdcheck_be",
        hook="get_requires_for_build_wheel",
        backend_path=["be"],
    )
    assert res.result == []
    fd_audit = json.loads((src / "fd_audit.json").read_text(encoding="utf-8"))
    worker_pipes = {v for v in fd_audit["worker_targets"].values() if v.startswith("pipe:")}
    child_pipes = {v for v in fd_audit["child_targets"].values() if v.startswith("pipe:")}
    assert worker_pipes  # worker holds control pipe FD open
    assert worker_pipes.isdisjoint(child_pipes)  # child subprocess NEVER inherits control pipe FD

    # Timeout kills complete process group including grandchild process
    pg_pid_file = tmp_path / "grandchild.pid"
    (src / "be" / "pg_slow_be.py").write_text(
        f"""
import subprocess, sys, time
def get_requires_for_build_wheel(config_settings=None):
    child = subprocess.Popen([sys.executable, "-c", "import time; time.sleep(30)"])
    with open({str(pg_pid_file)!r}, "w") as fh:
        fh.write(str(child.pid))
    time.sleep(30)
    return []
""",
        encoding="utf-8",
    )
    with pytest.raises(BuildTimeoutError):
        run_pep517_hook(
            python_executable=base_py,
            source_dir=src,
            build_backend="pg_slow_be",
            hook="get_requires_for_build_wheel",
            backend_path=["be"],
            timeout=0.5,
        )
    grandchild_pid = int(pg_pid_file.read_text(encoding="utf-8"))
    # Wait briefly for SIGKILL reaping of grandchild
    deadline = time.monotonic() + 2.0
    alive = True
    while time.monotonic() < deadline:
        try:
            os.kill(grandchild_pid, 0)
            time.sleep(0.05)
        except ProcessLookupError:
            alive = False
            break
    assert alive is False


# ---------------------------------------------------------------------------
# F-04: Concurrent Builds & Non-Blocking Startup Recovery
# ---------------------------------------------------------------------------


def test_f04_concurrent_builds_overlap_and_preserve_live_recovery(
    config: PyShareConfig, build_wheel, wheelhouse: Path, tmp_path: Path
) -> None:
    base_py = resolve_base_interpreter()

    started_flag = tmp_path / "build_a_started"
    release_flag = tmp_path / "release_build_a"

    src_a = tmp_path / "src_a"
    (src_a / "be").mkdir(parents=True)
    (src_a / "be" / "sync_be.py").write_text(
        f"""
import base64, hashlib, time, zipfile
from pathlib import Path

def build_wheel(wheel_directory, config_settings=None, metadata_directory=None):
    Path({str(started_flag)!r}).write_text("1", encoding="utf-8")
    deadline = time.monotonic() + 5.0
    while not Path({str(release_flag)!r}).exists():
        if time.monotonic() > deadline:
            raise RuntimeError("Build B failed to complete while Build A was running")
        time.sleep(0.02)
    name = "pkg_a-1.0.0-py3-none-any.whl"
    entries = {{
        "pkg_a/__init__.py": b"A = 1\\n",
        "pkg_a-1.0.0.dist-info/METADATA": b"Metadata-Version: 2.1\\nName: pkg_a\\nVersion: 1.0.0\\n",
        "pkg_a-1.0.0.dist-info/WHEEL": b"Wheel-Version: 1.0\\nGenerator: synth\\nRoot-Is-Purelib: true\\nTag: py3-none-any\\n",
        "pkg_a-1.0.0.dist-info/RECORD": b"pkg_a-1.0.0.dist-info/RECORD,,\\n",
    }}
    with zipfile.ZipFile(Path(wheel_directory) / name, "w") as zf:
        for k, v in entries.items():
            zf.writestr(k, v)
    return name
""",
        encoding="utf-8",
    )
    (src_a / "pyproject.toml").write_text(
        '[build-system]\nrequires = []\nbuild-backend = "sync_be"\nbackend-path = ["be"]\n',
        encoding="utf-8",
    )

    src_b = tmp_path / "src_b"
    (src_b / "be").mkdir(parents=True)
    (src_b / "be" / "fast_be.py").write_text(
        """
import zipfile
from pathlib import Path

def build_wheel(wheel_directory, config_settings=None, metadata_directory=None):
    name = "pkg_b-1.0.0-py3-none-any.whl"
    entries = {
        "pkg_b/__init__.py": b"B = 2\\n",
        "pkg_b-1.0.0.dist-info/METADATA": b"Metadata-Version: 2.1\\nName: pkg_b\\nVersion: 1.0.0\\n",
        "pkg_b-1.0.0.dist-info/WHEEL": b"Wheel-Version: 1.0\\nGenerator: synth\\nRoot-Is-Purelib: true\\nTag: py3-none-any\\n",
        "pkg_b-1.0.0.dist-info/RECORD": b"pkg_b-1.0.0.dist-info/RECORD,,\\n",
    }
    with zipfile.ZipFile(Path(wheel_directory) / name, "w") as zf:
        for k, v in entries.items():
            zf.writestr(k, v)
    return name
""",
        encoding="utf-8",
    )
    (src_b / "pyproject.toml").write_text(
        '[build-system]\nrequires = []\nbuild-backend = "fast_be"\nbackend-path = ["be"]\n',
        encoding="utf-8",
    )

    engine = BuildEngine(config)
    results: dict[str, object] = {}
    errors: list[Exception] = []

    def _run_a() -> None:
        try:
            results["a"] = engine.build(src_a, out_dir=tmp_path / "dist_a", target_python=base_py)
        except Exception as exc:
            errors.append(exc)

    t_a = threading.Thread(target=_run_a)
    t_a.start()

    # Wait until Build A is inside its hook (holding gc_shared with active package_build journal & tmp dirs)
    wait_start = time.monotonic() + 5.0
    while not started_flag.exists() and time.monotonic() < wait_start:
        time.sleep(0.02)
    assert started_flag.exists()

    # Build B MUST succeed while Build A is actively paused inside its hook
    res_b = engine.build(src_b, out_dir=tmp_path / "dist_b", target_python=base_py)
    assert res_b.artifact_path.is_file()

    # Build A's live journal and dirs must still be intact, and now allow Build A to finish
    assert list(config.journal_dir.glob("package_build-*.json"))
    release_flag.write_text("go", encoding="utf-8")
    t_a.join(timeout=5.0)
    assert not errors
    assert results["a"].artifact_path.is_file()  # type: ignore[attr-defined]


def test_f04_concurrent_gc_and_simultaneous_stale_recovery(
    config: PyShareConfig, tmp_path: Path
) -> None:
    base_py = resolve_base_interpreter()
    db = RegistryDB(config)

    # Create stale interrupted build + multiple concurrent recovery startups
    stale_dir = config.tmp_dir / "build-src-stale111"
    stale_dir.mkdir(parents=True)
    (stale_dir / "leftover.txt").write_text("stale", encoding="utf-8")
    journal = TransactionJournal(config)
    tx = journal.begin("package_build", "extracting_source", {"owned_dirs": [str(stale_dir)]})
    j_path = journal.path_for(tx["tx_id"])
    raw = json.loads(j_path.read_text(encoding="utf-8"))
    raw["pid"] = 999999
    raw["proc_starttime"] = "1"
    j_path.write_text(json.dumps(raw), encoding="utf-8")

    # Also verify a live external child process's build journal is NOT touched by recovery
    live_dir = config.tmp_dir / "build-out-liveproc"
    live_dir.mkdir(parents=True)
    (live_dir / "keep.txt").write_text("live", encoding="utf-8")
    live_proc = subprocess.Popen([str(base_py), "-c", "import time; time.sleep(10)"])
    try:
        tx_live = journal.begin("package_build", "running_backend", {"owned_dirs": [str(live_dir)]})
        live_jp = journal.path_for(tx_live["tx_id"])
        live_raw = json.loads(live_jp.read_text(encoding="utf-8"))
        live_raw["pid"] = live_proc.pid
        from pyshare.locks import get_proc_starttime

        live_raw["proc_starttime"] = get_proc_starttime(live_proc.pid)
        live_jp.write_text(json.dumps(live_raw), encoding="utf-8")

        barrier = threading.Barrier(4)
        rep_errors: list[Exception] = []

        def _worker() -> None:
            try:
                barrier.wait(timeout=3.0)
                recover_pending_transactions(config, db, wait_for_lock=False)
            except Exception as exc:
                rep_errors.append(exc)

        threads = [threading.Thread(target=_worker) for _ in range(4)]
        for t in threads:
            t.start()
        for t in threads:
            t.join(timeout=5.0)

        assert not rep_errors
        assert not stale_dir.exists()
        assert not j_path.exists()
        assert (live_dir / "keep.txt").is_file()
        assert live_jp.exists()

        # Lock hierarchy inversion check still enforced + non-blocking GC lock busy check
        lm = LockManager(config, timeout=0.2)
        with lm.gc_shared(operation="build"):
            with pytest.raises(LockTimeoutError):
                with lm.gc_exclusive(operation="gc", blocking=False):
                    pass
        with lm.registry_lock(operation="test"):
            with pytest.raises(LockTimeoutError, match="Lock order violation"):
                with lm.gc_shared(operation="bad_order"):
                    pass
    finally:
        live_proc.terminate()
        live_proc.wait(timeout=2.0)


def test_f04_build_concurrent_with_gc_collect(
    config: PyShareConfig, tmp_path: Path
) -> None:
    base_py = resolve_base_interpreter()
    started = tmp_path / "gc_build_started"
    release = tmp_path / "gc_build_release"

    src = tmp_path / "src_gc"
    (src / "be").mkdir(parents=True)
    (src / "be" / "be.py").write_text(
        f"""
import time, zipfile
from pathlib import Path

def build_wheel(wheel_directory, config_settings=None, metadata_directory=None):
    Path({str(started)!r}).write_text("1", encoding="utf-8")
    while not Path({str(release)!r}).exists():
        time.sleep(0.02)
    name = "pkg_gc-1.0.0-py3-none-any.whl"
    with zipfile.ZipFile(Path(wheel_directory) / name, "w") as zf:
        zf.writestr("pkg_gc/__init__.py", b"X = 1\\n")
        zf.writestr("pkg_gc-1.0.0.dist-info/METADATA", b"Metadata-Version: 2.1\\nName: pkg_gc\\nVersion: 1.0.0\\n")
        zf.writestr("pkg_gc-1.0.0.dist-info/WHEEL", b"Wheel-Version: 1.0\\nGenerator: s\\nRoot-Is-Purelib: true\\nTag: py3-none-any\\n")
        zf.writestr("pkg_gc-1.0.0.dist-info/RECORD", b"pkg_gc-1.0.0.dist-info/RECORD,,\\n")
    return name
""",
        encoding="utf-8",
    )
    (src / "pyproject.toml").write_text(
        '[build-system]\nrequires = []\nbuild-backend = "be"\nbackend-path = ["be"]\n',
        encoding="utf-8",
    )

    engine = BuildEngine(config)
    gc_done = threading.Event()
    gc_res: dict[str, object] = {}

    t_build = threading.Thread(
        target=lambda: engine.build(src, out_dir=tmp_path / "dist_gc", target_python=base_py)
    )
    t_build.start()
    while not started.exists():
        time.sleep(0.02)

    def _run_gc() -> None:
        gc_res["report"] = run_gc(config, engine.db)
        gc_done.set()

    t_gc = threading.Thread(target=_run_gc)
    t_gc.start()
    # GC must wait for active build's gc_shared lock rather than clearing while running
    assert not gc_done.wait(timeout=0.15)
    release.write_text("1", encoding="utf-8")
    t_build.join(timeout=5.0)
    t_gc.join(timeout=5.0)
    assert gc_done.is_set()


# ---------------------------------------------------------------------------
# F-05 & F-06: Symlink-Safe Recovery & Read-Only Owned Cleanup
# ---------------------------------------------------------------------------


def test_f05_symlink_safe_journal_recovery_cleanup(config: PyShareConfig, tmp_path: Path) -> None:
    ext_target = tmp_path / "external_precious_dir"
    ext_target.mkdir()
    (ext_target / "secret.txt").write_text("untouched", encoding="utf-8")

    # 1. Valid owned symlink inside tmp_dir pointing outside: symlink unlinked, target untouched
    owned_sym = config.tmp_dir / "build-env-sym123"
    owned_sym.symlink_to(ext_target)

    # 2. Valid owned directory inside tmp_dir: deleted
    owned_dir = config.tmp_dir / "build-out-dir123"
    owned_dir.mkdir()
    (owned_dir / "artifact.tmp").write_text("tmp", encoding="utf-8")

    # 3. External symlink sitting OUTSIDE tmp_dir pointing INSIDE tmp_dir: MUST NOT be unlinked
    (config.tmp_dir / "build-env-real").mkdir()
    ext_sym = tmp_path / "build-env-extlink"
    ext_sym.symlink_to(config.tmp_dir / "build-env-real")

    # 4. Parent directory escaping tmp_dir via symlink
    sym_parent = config.tmp_dir / "escape_parent"
    sym_parent.symlink_to(ext_target)
    escaped_child = sym_parent / "build-env-inside_ext"
    (ext_target / "build-env-inside_ext").mkdir()

    # 5. Unapproved prefix inside tmp_dir
    unapproved = config.tmp_dir / "user-keep-dir"
    unapproved.mkdir()
    (unapproved / "keep.txt").write_text("keep", encoding="utf-8")

    journal = TransactionJournal(config)
    tx = journal.begin(
        "package_build",
        "running_backend",
        {
            "owned_dirs": [
                str(owned_sym),
                str(owned_dir),
                str(ext_sym),
                str(escaped_child),
                str(unapproved),
            ]
        },
    )
    jp = journal.path_for(tx["tx_id"])
    raw = json.loads(jp.read_text(encoding="utf-8"))
    raw["pid"] = 999999
    raw["proc_starttime"] = "1"
    jp.write_text(json.dumps(raw), encoding="utf-8")

    db = RegistryDB(config)
    r1 = recover_pending_transactions(config, db)
    assert r1.ok
    assert not owned_sym.is_symlink() and not owned_sym.exists()
    assert not owned_dir.exists()
    # Preserved external targets & unapproved paths
    assert (ext_target / "secret.txt").is_file()
    assert ext_sym.is_symlink()
    assert (ext_target / "build-env-inside_ext").is_dir()
    assert (unapproved / "keep.txt").is_file()

    # Repeated recovery is idempotent
    r2 = recover_pending_transactions(config, db)
    assert r2.ok and r2.actions == []


def test_f06_readonly_owned_cleanup_and_non_masking_failure(
    config: PyShareConfig, tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    base_py = resolve_base_interpreter()
    unrelated_ro = config.tmp_dir / "unrelated-readonly"
    unrelated_ro.mkdir()
    (unrelated_ro / "precious.txt").write_text("keep", encoding="utf-8")
    os.chmod(unrelated_ro / "precious.txt", 0o444)
    os.chmod(unrelated_ro, 0o555)

    ext_file = tmp_path / "ext_target.txt"
    ext_file.write_text("dont_chmod_or_delete", encoding="utf-8")
    os.chmod(ext_file, 0o400)

    src = tmp_path / "ro_src"
    (src / "be").mkdir(parents=True)
    # Backend creates read-only output files/dirs inside wheel_directory AND symlinks ext_file before failing
    (src / "be" / "ro_be.py").write_text(
        f"""
import os
from pathlib import Path

def build_wheel(wheel_directory, config_settings=None, metadata_directory=None):
    wd = Path(wheel_directory)
    nested = wd / "nested" / "deep"
    nested.mkdir(parents=True)
    ro_file = nested / "locked.bin"
    ro_file.write_text("locked", encoding="utf-8")
    os.chmod(ro_file, 0o444)
    (wd / "link_to_ext").symlink_to({str(ext_file)!r})
    os.chmod(nested, 0o400)
    os.chmod(wd / "nested", 0o555)
    os.chmod(wd, 0o555)
    raise RuntimeError("boom after creating read-only staging")
""",
        encoding="utf-8",
    )
    (src / "pyproject.toml").write_text(
        '[build-system]\nrequires = []\nbuild-backend = "ro_be"\nbackend-path = ["be"]\n',
        encoding="utf-8",
    )

    engine = BuildEngine(config)
    with pytest.raises(BuildBackendError, match="boom after creating read-only staging"):
        engine.build(src, out_dir=tmp_path / "dist_ro", target_python=base_py)

    # All build-* directories removed cleanly despite 0400/0555/0444 + symlinks; journal removed
    assert not any(p.name.startswith("build-") for p in config.tmp_dir.iterdir())
    assert not list(config.journal_dir.glob("package_build-*.json"))
    # External target untouched (still mode 0400 and intact)
    assert ext_file.read_text(encoding="utf-8") == "dont_chmod_or_delete"
    assert stat.S_IMODE(ext_file.stat().st_mode) == 0o400
    # Unrelated read-only directory inside tmp_dir untouched
    assert (unrelated_ro / "precious.txt").is_file()
    os.chmod(unrelated_ro, 0o755)
    os.chmod(unrelated_ro / "precious.txt", 0o644)

    # Verify cleanup failure NEVER masks the primary BuildBackendError
    def _fail_cleanup(*args, **kwargs):
        raise PermissionError("simulated cleanup EPERM")

    monkeypatch.setattr("pyshare.build_engine.remove_owned_build_path", _fail_cleanup)
    with pytest.raises(BuildBackendError, match="boom after creating read-only staging"):
        engine.build(src, out_dir=tmp_path / "dist_ro2", target_python=base_py)
    assert list(config.journal_dir.glob("package_build-*.json"))


# ---------------------------------------------------------------------------
# Cross-Version, ABI Mismatch Rejection & Dynamic need_rebuild=True
# ---------------------------------------------------------------------------


def test_cross_version_build_abi_mismatch_and_dynamic_env_rebuild(
    config: PyShareConfig, build_wheel, wheelhouse: Path, tmp_path: Path
) -> None:
    cur_mm = f"{sys.version_info.major}.{sys.version_info.minor}"
    alt_mm = "3.13" if cur_mm == "3.14" else "3.14"
    alt_py = find_base_interpreter_for_minor(alt_mm)
    assert alt_py is not None, f"Expected alternate host Python {alt_mm} for cross-version test"

    # Build targeting alternate interpreter (e.g. 3.14 host -> 3.13 target, or 3.13 host -> 3.14 target)
    alt_cp = f"cp{alt_mm.replace('.', '')}"
    cur_cp = f"cp{cur_mm.replace('.', '')}"
    arch = os.uname().machine or "x86_64"
    alt_tag = f"{alt_cp}-{alt_cp}-linux_{arch}"
    wrong_tag = f"{cur_cp}-{cur_cp}-linux_{arch}"

    src = tmp_path / "cross_src"
    (src / "be").mkdir(parents=True)
    (src / "be" / "cross_be.py").write_text(
        f"""
import sys, zipfile
from pathlib import Path

def build_wheel(wheel_directory, config_settings=None, metadata_directory=None):
    ver = f"{{sys.version_info.major}}.{{sys.version_info.minor}}"
    mode = (config_settings or {{}}).get("force_tag")
    tag = mode if mode else f"cp{{ver.replace('.', '')}}-cp{{ver.replace('.', '')}}-linux_{arch}"
    whl_name = f"cross_pkg-1.0.0-{{tag}}.whl"
    entries = {{
        "cross_pkg/__init__.py": f"BUILT_PY = {{ver!r}}\\n".encode("utf-8"),
        "cross_pkg-1.0.0.dist-info/METADATA": b"Metadata-Version: 2.1\\nName: cross_pkg\\nVersion: 1.0.0\\n",
        "cross_pkg-1.0.0.dist-info/WHEEL": (
            f"Wheel-Version: 1.0\\nGenerator: cross\\nRoot-Is-Purelib: false\\nTag: {{tag}}\\n".encode("utf-8")
        ),
        "cross_pkg-1.0.0.dist-info/RECORD": b"cross_pkg-1.0.0.dist-info/RECORD,,\\n",
    }}
    with zipfile.ZipFile(Path(wheel_directory) / whl_name, "w") as zf:
        for k, v in entries.items():
            zf.writestr(k, v)
    return whl_name
""",
        encoding="utf-8",
    )
    (src / "pyproject.toml").write_text(
        '[build-system]\nrequires = []\nbuild-backend = "cross_be"\nbackend-path = ["be"]\n',
        encoding="utf-8",
    )

    engine = BuildEngine(config)
    res_cross = engine.build(src, out_dir=tmp_path / "cross_dist", target_python=alt_py)
    assert res_cross.wheel_info is not None
    assert alt_tag in res_cross.wheel_info.wheel_tags
    with zipfile.ZipFile(res_cross.artifact_path) as zf:
        assert f"BUILT_PY = {alt_mm!r}" in zf.read("cross_pkg/__init__.py").decode("utf-8")

    # ABI mismatch rejection: producing host tag for alternate target interpreter must fail CompatibilityError
    with pytest.raises(CompatibilityError, match="not compatible with target Python"):
        engine.build(
            src,
            out_dir=tmp_path / "bad_abi_dist",
            target_python=alt_py,
            config_settings={"force_tag": wrong_tag},
        )
    assert not (tmp_path / "bad_abi_dist").exists()

    # Dynamic build-dep conflict forcing need_rebuild=True inside build-env:
    # Static spec <= 2.0.0 picks 2.0.0 initially; get_requires_for_build_wheel pins ==1.0.0 -> env rebuilt with 1.0.0!
    base_py = resolve_base_interpreter()
    build_wheel("dyn-pin", "1.0.0", files={"dyn_pin/__init__.py": "PIN = '1.0.0'\n"})
    build_wheel("dyn-pin", "2.0.0", files={"dyn_pin/__init__.py": "PIN = '2.0.0'\n"})
    build_wheel(
        "reb-be",
        "1.0.0",
        files={
            "reb_be/__init__.py": """
import zipfile
from pathlib import Path

def get_requires_for_build_wheel(config_settings=None):
    return ["dyn-pin==1.0.0"]

def build_wheel(wheel_directory, config_settings=None, metadata_directory=None):
    import dyn_pin
    assert dyn_pin.PIN == "1.0.0", f"Expected rebuilt 1.0.0, got {dyn_pin.PIN}"
    whl = "reb_pkg-1.0.0-py3-none-any.whl"
    with zipfile.ZipFile(Path(wheel_directory) / whl, "w") as zf:
        zf.writestr("reb_pkg/__init__.py", f"PIN = {dyn_pin.PIN!r}\\n".encode("utf-8"))
        zf.writestr("reb_pkg-1.0.0.dist-info/METADATA", b"Metadata-Version: 2.1\\nName: reb_pkg\\nVersion: 1.0.0\\n")
        zf.writestr("reb_pkg-1.0.0.dist-info/WHEEL", b"Wheel-Version: 1.0\\nGenerator: r\\nRoot-Is-Purelib: true\\nTag: py3-none-any\\n")
        zf.writestr("reb_pkg-1.0.0.dist-info/RECORD", b"reb_pkg-1.0.0.dist-info/RECORD,,\\n")
    return whl
"""
        },
    )
    reb_src = tmp_path / "reb_src"
    reb_src.mkdir()
    (reb_src / "pyproject.toml").write_text(
        '[build-system]\nrequires = ["reb-be==1.0.0", "dyn-pin<=2.0.0"]\nbuild-backend = "reb_be"\n',
        encoding="utf-8",
    )
    res_reb = engine.build(
        reb_src,
        out_dir=tmp_path / "reb_dist",
        target_python=base_py,
        find_links=[str(wheelhouse)],
        no_index=True,
    )
    with zipfile.ZipFile(res_reb.artifact_path) as zf:
        assert "PIN = '1.0.0'" in zf.read("reb_pkg/__init__.py").decode("utf-8")

    # Python 3.10 TOML compatibility branch (mocked since live 3.10 binary is absent on host)
    fake_tomli = types.ModuleType("tomli")
    fake_tomli.loads = lambda _s: {"build-system": {"requires": ["setuptools"]}}
    name_310, mod_310 = select_toml_backend(
        version_info=(3, 10, 14),
        importer=lambda n: fake_tomli if n == "tomli" else (_ for _ in ()).throw(ImportError(n)),
    )
    assert name_310 == "tomli"
    assert loads_toml("ignored", backend_module=mod_310)["build-system"]["requires"] == ["setuptools"]
    with pytest.raises(ConfigError, match="tomli>=2.0"):
        select_toml_backend(
            version_info=(3, 10, 14),
            importer=lambda n: (_ for _ in ()).throw(ImportError(n)),
        )
