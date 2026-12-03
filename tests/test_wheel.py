"""Tests for PEP 427 wheel validation and unsupported wheel layout rejection."""

from __future__ import annotations

import stat
import zipfile
from pathlib import Path

import pytest

from pyshare.config import PyShareConfig, STORE_META_FILENAME
from pyshare.exceptions import UnsupportedWheelLayoutError, WheelError
from pyshare.wheel import extract_wheel_to_store, validate_wheel


def test_validate_and_extract_standard_wheel(
    build_wheel, config: PyShareConfig
) -> None:
    whl = build_wheel(
        "alpha-lib",
        "1.2.3",
        files={
            "alpha_lib/__init__.py": "VALUE = 42\n",
            "alpha_lib/sub/helper.py": "def ping(): return 'pong'\n",
        },
        entry_points="[console_scripts]\nalpha-cli = alpha_lib.sub.helper:ping\n",
    )
    info = validate_wheel(whl)
    assert info.name == "alpha-lib"
    assert info.version == "1.2.3"
    assert info.tag_key == "py3-none-any"
    assert info.entry_points["console_scripts"]["alpha-cli"] == "alpha_lib.sub.helper:ping"

    target = config.store_dir / info.name / info.version / info.tag_key
    extracted = extract_wheel_to_store(whl, target, config.tmp_dir, info)
    assert (extracted.store_path / "files" / "alpha_lib" / "__init__.py").is_file()
    assert (extracted.store_path / STORE_META_FILENAME).is_file()
    assert extracted.file_count >= 5


def test_supported_data_purelib_and_scripts(
    build_wheel, config: PyShareConfig
) -> None:
    whl = build_wheel(
        "scripted-pkg",
        "0.1.0",
        extra_entries={
            "scripted_pkg-0.1.0.data/purelib/extra_mod.py": "OK = True\n",
            "scripted_pkg-0.1.0.data/scripts/my-tool": "#!python\nprint('hi')\n",
        },
    )
    info = validate_wheel(whl)
    target = config.store_dir / info.name / info.version / info.tag_key
    extracted = extract_wheel_to_store(whl, target, config.tmp_dir, info)
    assert (extracted.store_path / "files" / "extra_mod.py").is_file()
    assert (extracted.store_path / "scripts" / "my-tool").is_file()


@pytest.mark.parametrize("bad_subdir", ["data", "headers", "unknown_cat"])
def test_reject_unsupported_data_layouts(build_wheel, bad_subdir: str) -> None:
    whl = build_wheel(
        "bad-layout",
        "1.0.0",
        extra_entries={
            f"bad_layout-1.0.0.data/{bad_subdir}/asset.txt": "unsupported\n"
        },
    )
    with pytest.raises(UnsupportedWheelLayoutError, match="not supported"):
        validate_wheel(whl)


def test_reject_unsupported_wheel_version(build_wheel) -> None:
    whl = build_wheel("future-whl", "1.0.0", wheel_version="2.0")
    with pytest.raises(UnsupportedWheelLayoutError, match="Wheel-Version"):
        validate_wheel(whl)


def test_reject_missing_wheel_metadata_file(build_wheel) -> None:
    whl = build_wheel("no-wheel-meta", "1.0.0", include_wheel_file=False)
    with pytest.raises(UnsupportedWheelLayoutError, match="missing WHEEL"):
        validate_wheel(whl)


def test_reject_zip_path_traversal(tmp_path: Path) -> None:
    whl = tmp_path / "evil-1.0.0-py3-none-any.whl"
    with zipfile.ZipFile(whl, "w") as zf:
        zf.writestr("../escape.py", "print('bad')\n")
        zf.writestr("evil-1.0.0.dist-info/METADATA", "Name: evil\nVersion: 1.0.0\n")
        zf.writestr("evil-1.0.0.dist-info/WHEEL", "Wheel-Version: 1.0\nTag: py3-none-any\n")
    with pytest.raises(WheelError, match="traversal"):
        validate_wheel(whl)


def test_reject_zip_symlink_entry(tmp_path: Path) -> None:
    whl = tmp_path / "symlinkpkg-1.0.0-py3-none-any.whl"
    with zipfile.ZipFile(whl, "w") as zf:
        zi = zipfile.ZipInfo("symlinkpkg/__init__.py")
        zi.external_attr = (stat.S_IFLNK | 0o777) << 16
        zf.writestr(zi, "/etc/passwd")
        zf.writestr("symlinkpkg-1.0.0.dist-info/METADATA", "Name: symlinkpkg\nVersion: 1.0.0\n")
        zf.writestr("symlinkpkg-1.0.0.dist-info/WHEEL", "Wheel-Version: 1.0\nTag: py3-none-any\n")
    with pytest.raises(UnsupportedWheelLayoutError, match="symlink"):
        validate_wheel(whl)
