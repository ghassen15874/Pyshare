"""Smart file-level symlinking and script linking for project environments."""

from __future__ import annotations

import os
import re
import shutil
from pathlib import Path

from pyshare.db import StorePackageRecord
from pyshare.env import EnvInfo
from pyshare.exceptions import LinkError
from pyshare.store import PackageStore
from pyshare.wheel import compute_sha256

_ENTRY_POINT_RE = re.compile(
    r"^\s*([A-Za-z0-9_.-]+)\s*:\s*([A-Za-z0-9_.]+)(?:\s*\[.*\])?\s*$"
)


def _render_entry_point_script(python_exe: Path, spec: str) -> str:
    """Generate a standard Python console/gui entry-point executable script."""
    match = _ENTRY_POINT_RE.match(spec)
    if not match:
        raise LinkError(f"Invalid entry_points specification: {spec!r}")
    module_name, attr_path = match.group(1), match.group(2)
    root_attr = attr_path.split(".")[0]
    return (
        f"#!{python_exe}\n"
        "# -*- coding: utf-8 -*-\n"
        "import re\n"
        "import sys\n"
        f"from {module_name} import {root_attr}\n"
        "if __name__ == '__main__':\n"
        "    sys.argv[0] = re.sub(r'(-script\\.pyw|\\.exe)?$', '', sys.argv[0])\n"
        f"    sys.exit({attr_path}())\n"
    )


def _rewrite_shebang_if_python(raw_bytes: bytes, python_exe: Path) -> bytes:
    """Replace PEP 427 `#!python` shebangs with the project's venv interpreter."""
    if not raw_bytes.startswith(b"#!"):
        return raw_bytes
    newline_idx = raw_bytes.find(b"\n")
    first_line = raw_bytes if newline_idx == -1 else raw_bytes[:newline_idx]
    rest = b"" if newline_idx == -1 else raw_bytes[newline_idx:]
    stripped = first_line[2:].strip()
    if stripped in (b"python", b"python3") or stripped.startswith((b"python ", b"python3 ")):
        return f"#!{python_exe}".encode("utf-8") + rest
    return raw_bytes


def link_package_to_env(
    store_pkg: StorePackageRecord,
    env_info: EnvInfo,
) -> list[str]:
    """Symlink a store package's files into a project's site-packages and bin/."""
    meta = PackageStore.read_metadata(store_pkg)
    store_root = Path(store_pkg.store_path)
    files_root = store_root / "files"
    scripts_root = store_root / "scripts"

    created_abs: list[Path] = []
    linked_rel: list[str] = []

    try:
        # 1. Symlink all purelib/platlib/.dist-info files
        for rel_posix in sorted(meta.get("files", {}).keys()):
            src_file = files_root / rel_posix
            if not src_file.exists():
                raise LinkError(
                    f"Missing store file for {store_pkg.name}=={store_pkg.version}: {src_file}"
                )
            dst_file = env_info.site_packages / rel_posix
            dst_file.parent.mkdir(parents=True, exist_ok=True)

            if dst_file.is_symlink() or dst_file.exists():
                if dst_file.is_symlink() and dst_file.resolve() == src_file.resolve():
                    linked_rel.append(f"site-packages/{rel_posix}")
                    continue
                if (
                    dst_file.is_symlink()
                    and dst_file.resolve().is_file()
                    and compute_sha256(dst_file.resolve()) == compute_sha256(src_file)
                ):
                    # Identical shared file (e.g. namespace __init__.py) already linked
                    continue
                raise LinkError(
                    f"Destination conflict in {env_info.site_packages}: {rel_posix} already exists"
                )

            os.symlink(src_file, dst_file)
            created_abs.append(dst_file)
            linked_rel.append(f"site-packages/{rel_posix}")

        # 2. Install .data/scripts/ with project Python shebang
        for script_rel in sorted(meta.get("scripts", {}).keys()):
            src_script = scripts_root / script_rel
            if not src_script.exists():
                raise LinkError(f"Missing store script: {src_script}")
            dst_script = env_info.bin_dir / Path(script_rel).name
            if dst_script.exists() or dst_script.is_symlink():
                raise LinkError(f"Script conflict in {env_info.bin_dir}: {dst_script.name}")
            content = _rewrite_shebang_if_python(
                src_script.read_bytes(), env_info.python_executable
            )
            dst_script.write_bytes(content)
            os.chmod(dst_script, 0o755)
            created_abs.append(dst_script)
            linked_rel.append(f"bin/{dst_script.name}")

        # 2.5. Symlink any adopted prefix files (e.g., share/, etc/, include/)
        prefix_root = store_root / "prefix"
        for rel_posix in sorted(meta.get("prefix_files", {}).keys()):
            src_file = prefix_root / rel_posix
            if not src_file.exists():
                continue
            dst_file = env_info.env_path / rel_posix
            dst_file.parent.mkdir(parents=True, exist_ok=True)
            if dst_file.is_symlink() or dst_file.exists():
                if dst_file.is_symlink() and dst_file.resolve() == src_file.resolve():
                    linked_rel.append(f"prefix/{rel_posix}")
                    continue
                # Skip colliding shared prefix files (e.g., docs/man) instead of failing adopt
                continue
            os.symlink(src_file, dst_file)
            created_abs.append(dst_file)
            linked_rel.append(f"prefix/{rel_posix}")

        # 3. Generate console_scripts / gui_scripts wrappers
        entry_points = meta.get("entry_points", {})
        for section in ("console_scripts", "gui_scripts"):
            for script_name, spec in sorted(entry_points.get(section, {}).items()):
                dst_script = env_info.bin_dir / script_name
                wrapper = _render_entry_point_script(env_info.python_executable, spec)
                if dst_script.exists() or dst_script.is_symlink():
                    if dst_script.is_file() and dst_script.read_text(encoding="utf-8", errors="replace") == wrapper:
                        linked_rel.append(f"bin/{script_name}")
                        continue
                    raise LinkError(
                        f"Entry-point script conflict in {env_info.bin_dir}: {script_name}"
                    )
                dst_script.write_text(wrapper, encoding="utf-8")
                os.chmod(dst_script, 0o755)
                created_abs.append(dst_script)
                linked_rel.append(f"bin/{script_name}")

        return linked_rel
    except Exception:
        for path in reversed(created_abs):
            try:
                if path.is_symlink() or path.is_file():
                    path.unlink()
            except OSError:
                pass
        _prune_empty_dirs(
            {p.parent for p in created_abs if p.parent != env_info.bin_dir},
            stop_at=env_info.site_packages,
        )
        raise


def unlink_paths_from_env(env_info: EnvInfo, linked_paths: list[str]) -> None:
    """Remove previously linked files/scripts from a project's virtual environment."""
    candidate_dirs: set[Path] = set()
    for rel in linked_paths:
        if rel.startswith("site-packages/"):
            sub = rel[len("site-packages/") :]
            target = env_info.site_packages / sub
            candidate_dirs.add(target.parent)
        elif rel.startswith("bin/"):
            sub = rel[len("bin/") :]
            target = env_info.bin_dir / sub
        elif rel.startswith("prefix/"):
            sub = rel[len("prefix/") :]
            target = env_info.env_path / sub
            candidate_dirs.add(target.parent)
        else:
            continue

        if target.is_symlink() or target.is_file():
            target.unlink()

    _prune_empty_dirs(candidate_dirs, stop_at=env_info.site_packages)


def _prune_empty_dirs(dirs: set[Path], stop_at: Path) -> None:
    """Prune empty directories (and orphaned __pycache__-only package dirs) up to stop_at."""
    stop_resolved = stop_at.resolve()
    # Sort deepest paths first
    ordered = sorted(dirs, key=lambda p: len(p.parts), reverse=True)
    visited: set[Path] = set()

    for d in ordered:
        current = d
        while current.exists():
            try:
                cur_resolved = current.resolve()
            except OSError:
                break
            if cur_resolved == stop_resolved or stop_resolved not in cur_resolved.parents:
                break
            if current in visited:
                break
            visited.add(current)

            entries = list(current.iterdir())
            # If only __pycache__ remains inside an unlinked package dir, clean it up
            if len(entries) == 1 and entries[0].is_dir() and entries[0].name == "__pycache__":
                shutil.rmtree(entries[0], ignore_errors=True)
                entries = list(current.iterdir())

            if not entries:
                try:
                    current.rmdir()
                    current = current.parent
                except OSError:
                    break
            else:
                break
