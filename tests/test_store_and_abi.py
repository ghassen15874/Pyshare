"""Tests for central store immutability, multi-versioning, and ABI/platform isolation."""

from __future__ import annotations

import os
import stat
import sys
from pathlib import Path

import pytest

from pyshare.config import PyShareConfig
from pyshare.db import RegistryDB
from pyshare.env import inspect_python_env
from pyshare.store import PackageStore


def test_store_immutability_permissions(
    build_wheel, config: PyShareConfig
) -> None:
    db = RegistryDB(config)
    store = PackageStore(config, db)
    whl = build_wheel("immutable-pkg", "1.0.0")
    rec = store.ingest_wheel(whl)

    entry_dir = Path(rec.store_path)
    target_file = entry_dir / "files" / "immutable_pkg" / "__init__.py"
    assert stat.S_IMODE(target_file.stat().st_mode) == 0o444
    assert stat.S_IMODE(target_file.parent.stat().st_mode) == 0o555
    assert stat.S_IMODE(entry_dir.stat().st_mode) == 0o555

    # Non-root users cannot modify read-only shared files
    if os.geteuid() != 0:
        with pytest.raises(PermissionError):
            target_file.write_text("tampered", encoding="utf-8")


def test_separate_store_entries_for_versions_and_abis(
    build_wheel, config: PyShareConfig
) -> None:
    db = RegistryDB(config)
    store = PackageStore(config, db)

    v1 = build_wheel("native-ext", "1.0.0", tag="py3-none-any")
    v2 = build_wheel("native-ext", "2.0.0", tag="py3-none-any")

    py_tag = f"cp{sys.version_info.major}{sys.version_info.minor}"
    compat_native_tag = f"{py_tag}-{py_tag}-manylinux_2_17_x86_64"
    incompat_native_tag = "cp39-cp39-win_amd64"

    w_compat = build_wheel(
        "native-ext", "2.0.0", tag=compat_native_tag, root_is_purelib=False
    )
    w_incompat = build_wheel(
        "native-ext", "2.0.0", tag=incompat_native_tag, root_is_purelib=False
    )

    r_v1 = store.ingest_wheel(v1)
    r_v2 = store.ingest_wheel(v2)
    r_compat = store.ingest_wheel(w_compat)
    r_incompat = store.ingest_wheel(w_incompat)

    assert len({r_v1.store_path, r_v2.store_path, r_compat.store_path, r_incompat.store_path}) == 4

    # Verify ABI compatibility selection picks compatible entry and ignores incompatible win_amd64
    from pyshare.env import create_venv

    env_info = inspect_python_env(create_venv(config.environments_dir / "abi-test").env_path)
    found = store.find_compatible("native-ext", "2.0.0", env_info.supported_tags)
    assert found is not None
    assert found.tag_key in (compat_native_tag, "py3-none-any")
    assert found.tag_key != incompat_native_tag


def test_compressed_multi_platform_tag_compatibility() -> None:
    from pyshare.env import is_tag_set_compatible

    env_tags = [
        "cp313-cp313-manylinux_2_17_x86_64",
        "cp313-abi3-manylinux_2_17_x86_64",
        "cp37-abi3-manylinux_2_17_x86_64",
        "py3-none-any",
    ]
    assert (
        is_tag_set_compatible(
            ["cp313-cp313-manylinux_2_17_x86_64.manylinux2014_x86_64"], env_tags
        )
        == 0
    )
    assert (
        is_tag_set_compatible(
            ["cp37-abi3-manylinux_2_17_x86_64.manylinux2014_x86_64"], env_tags
        )
        == 2
    )
    assert (
        is_tag_set_compatible(
            ["cp313-cp313-win_amd64"], env_tags
        )
        is None
    )
