"""Tests for smart symlinking, namespace packages, console scripts, and unlinking."""

from __future__ import annotations

import subprocess
from pathlib import Path

from pyshare.config import PyShareConfig
from pyshare.db import RegistryDB
from pyshare.env import create_venv
from pyshare.linker import link_package_to_env, unlink_paths_from_env
from pyshare.store import PackageStore


def test_symlinking_imports_and_pycache_isolation(
    build_wheel, config: PyShareConfig
) -> None:
    db = RegistryDB(config)
    store = PackageStore(config, db)
    whl = build_wheel(
        "sample-mod",
        "1.0.0",
        files={
            "sample_mod/__init__.py": "def greet():\n    return 'hello from pyshare'\n"
        },
        entry_points="[console_scripts]\nsample-cli = sample_mod:greet\n",
    )
    sp = store.ingest_wheel(whl)
    env_info = create_venv(config.environments_dir / "link-proj")

    linked = link_package_to_env(sp, env_info)
    init_link = env_info.site_packages / "sample_mod" / "__init__.py"
    assert init_link.is_symlink()
    assert init_link.resolve() == (Path(sp.store_path) / "files" / "sample_mod" / "__init__.py").resolve()

    # Running Python inside venv imports cleanly and writes __pycache__ in venv, NOT store
    res = subprocess.run(
        [
            str(env_info.python_executable),
            "-c",
            "import sample_mod, os; print(sample_mod.greet()); print(os.path.realpath(sample_mod.__file__))",
        ],
        capture_output=True,
        text=True,
        check=True,
    )
    lines = res.stdout.strip().splitlines()
    assert lines[0] == "hello from pyshare"
    assert str(Path(sp.store_path).resolve()) in lines[1]
    assert (env_info.site_packages / "sample_mod" / "__pycache__").is_dir()
    assert not (Path(sp.store_path) / "files" / "sample_mod" / "__pycache__").exists()

    # Console script wrapper uses project's venv python shebang
    cli_bin = env_info.bin_dir / "sample-cli"
    assert cli_bin.is_file()
    assert str(env_info.python_executable) in cli_bin.read_text(encoding="utf-8").splitlines()[0]

    # Unlinking cleans up symlinks, scripts, and empty package directory
    unlink_paths_from_env(env_info, linked)
    assert not init_link.exists()
    assert not cli_bin.exists()
    assert not (env_info.site_packages / "sample_mod").exists()


def test_namespace_packages_merge_without_collision(
    build_wheel, config: PyShareConfig
) -> None:
    db = RegistryDB(config)
    store = PackageStore(config, db)

    w1 = build_wheel(
        "ns-part-a",
        "1.0.0",
        files={"myns/part_a.py": "A = 'alpha'\n"},
    )
    w2 = build_wheel(
        "ns-part-b",
        "1.0.0",
        files={"myns/part_b.py": "B = 'beta'\n"},
    )
    sp1 = store.ingest_wheel(w1)
    sp2 = store.ingest_wheel(w2)

    env_info = create_venv(config.environments_dir / "ns-proj")
    l1 = link_package_to_env(sp1, env_info)
    link_package_to_env(sp2, env_info)

    res = subprocess.run(
        [
            str(env_info.python_executable),
            "-c",
            "from myns import part_a, part_b; print(part_a.A, part_b.B)",
        ],
        capture_output=True,
        text=True,
        check=True,
    )
    assert res.stdout.strip() == "alpha beta"

    # Unlinking part_a leaves part_b intact!
    unlink_paths_from_env(env_info, l1)
    assert not (env_info.site_packages / "myns" / "part_a.py").exists()
    assert (env_info.site_packages / "myns" / "part_b.py").is_symlink()
