"""Wheel validation, layout verification, and immutable extraction."""

from __future__ import annotations

import configparser
import hashlib
import json
import os
import shutil
import stat
import uuid
import zipfile
from dataclasses import dataclass
from email.parser import Parser
from pathlib import Path, PurePosixPath

from packaging.utils import canonicalize_name, parse_wheel_filename

from pyshare.config import STORE_META_FILENAME
from pyshare.exceptions import UnsupportedWheelLayoutError, WheelError

SUPPORTED_DATA_SUBDIRS = frozenset({"purelib", "platlib", "scripts"})
MAX_TAG_KEY_LEN = 80


@dataclass(frozen=True)
class WheelInfo:
    """Validated metadata extracted from a wheel archive."""

    wheel_path: Path
    wheel_filename: str
    wheel_sha256: str
    name: str
    raw_name: str
    version: str
    tag_key: str
    wheel_tags: list[str]
    is_purelib: bool
    dist_info_dir: str
    data_dir: str | None
    entry_points: dict[str, dict[str, str]]


@dataclass(frozen=True)
class ExtractedWheel:
    """Result of extracting a wheel into a central store directory."""

    info: WheelInfo
    store_path: Path
    total_bytes: int
    disk_bytes: int
    file_count: int


def compute_sha256(file_path: Path) -> str:
    """Return lowercase hex SHA-256 digest of a file."""
    h = hashlib.sha256()
    with file_path.open("rb") as fh:
        while True:
            chunk = fh.read(65536)
            if not chunk:
                break
            h.update(chunk)
    return h.hexdigest()


def make_tag_key(wheel_filename: str) -> str:
    """Extract a safe, deterministic tag directory key from a wheel filename."""
    stem = wheel_filename[:-4] if wheel_filename.endswith(".whl") else wheel_filename
    parts = stem.split("-")
    if len(parts) < 5:
        raise WheelError(f"Invalid wheel filename format: {wheel_filename}")
    raw_tag = "-".join(parts[-3:])
    if len(raw_tag) <= MAX_TAG_KEY_LEN and all(
        c.isalnum() or c in "._-" for c in raw_tag
    ):
        return raw_tag
    digest = hashlib.sha256(raw_tag.encode("utf-8")).hexdigest()[:12]
    prefix = "".join(c if (c.isalnum() or c in "._-") else "_" for c in raw_tag[:48])
    return f"{prefix}-{digest}"


def _validate_zip_member(zinfo: zipfile.ZipInfo) -> PurePosixPath:
    """Validate zip member path and mode for safety."""
    name = zinfo.filename
    if "\\" in name or name.startswith("/"):
        raise WheelError(f"Unsafe path in wheel archive: {name!r}")
    posix_path = PurePosixPath(name)
    if posix_path.is_absolute() or ".." in posix_path.parts:
        raise WheelError(f"Path traversal detected in wheel archive: {name!r}")
    if len(posix_path.parts) > 0 and ":" in posix_path.parts[0]:
        raise WheelError(f"Drive-prefixed path in wheel archive: {name!r}")

    unix_mode = (zinfo.external_attr >> 16) & 0o170000
    if unix_mode == stat.S_IFLNK:
        raise UnsupportedWheelLayoutError(
            f"Unsupported wheel layout: archive contains symlink entry {name!r}"
        )
    return posix_path


def _parse_entry_points(raw_text: str) -> dict[str, dict[str, str]]:
    """Parse entry_points.txt preserving option case."""
    parser = configparser.ConfigParser()
    parser.optionxform = str  # type: ignore[assignment]
    try:
        parser.read_string(raw_text)
    except configparser.Error as exc:
        raise WheelError(f"Invalid entry_points.txt in wheel: {exc}") from exc

    result: dict[str, dict[str, str]] = {"console_scripts": {}, "gui_scripts": {}}
    for section in ("console_scripts", "gui_scripts"):
        if parser.has_section(section):
            result[section] = dict(parser.items(section))
    return result


def validate_wheel(wheel_path: Path) -> WheelInfo:
    """Validate a wheel file's format, PEP 427 layout, and metadata."""
    if not wheel_path.is_file():
        raise WheelError(f"Wheel file does not exist: {wheel_path}")

    try:
        parsed_name, parsed_version, _build_tag, parsed_tags = parse_wheel_filename(
            wheel_path.name
        )
    except Exception as exc:
        raise WheelError(f"Invalid wheel filename '{wheel_path.name}': {exc}") from exc

    canon_name = canonicalize_name(parsed_name)
    version_str = str(parsed_version)
    tag_key = make_tag_key(wheel_path.name)

    try:
        zf = zipfile.ZipFile(wheel_path, "r")
    except zipfile.BadZipFile as exc:
        raise WheelError(f"Corrupt wheel archive '{wheel_path.name}': {exc}") from exc

    with zf:
        dist_info_candidates: set[str] = set()
        data_dir_candidates: set[str] = set()
        members: list[tuple[zipfile.ZipInfo, PurePosixPath]] = []

        for zinfo in zf.infolist():
            pp = _validate_zip_member(zinfo)
            if not pp.parts:
                continue
            members.append((zinfo, pp))
            top = pp.parts[0]
            if top.endswith(".dist-info"):
                dist_info_candidates.add(top)
            elif top.endswith(".data"):
                data_dir_candidates.add(top)

        if len(dist_info_candidates) != 1:
            raise UnsupportedWheelLayoutError(
                f"Unsupported wheel layout in '{wheel_path.name}': expected exactly 1 "
                f".dist-info directory, found {sorted(dist_info_candidates)}"
            )

        dist_info_dir = next(iter(dist_info_candidates))
        dist_prefix = dist_info_dir[: -len(".dist-info")]
        if "-" not in dist_prefix:
            raise UnsupportedWheelLayoutError(
                f"Malformed .dist-info directory '{dist_info_dir}' in '{wheel_path.name}'"
            )
        di_name, di_ver = dist_prefix.rsplit("-", 1)
        if canonicalize_name(di_name) != canon_name:
            raise UnsupportedWheelLayoutError(
                f"Wheel .dist-info name '{di_name}' does not match wheel package '{canon_name}'"
            )
        if di_ver != version_str and di_ver != wheel_path.name.split("-")[1]:
            raise UnsupportedWheelLayoutError(
                f"Wheel .dist-info version '{di_ver}' does not match '{version_str}'"
            )

        if len(data_dir_candidates) > 1:
            raise UnsupportedWheelLayoutError(
                f"Unsupported wheel layout in '{wheel_path.name}': multiple .data directories {sorted(data_dir_candidates)}"
            )
        data_dir = next(iter(data_dir_candidates)) if data_dir_candidates else None

        # Validate .data subdirectories explicitly
        if data_dir is not None:
            for zinfo, pp in members:
                if pp.parts[0] == data_dir and not zinfo.is_dir():
                    if len(pp.parts) < 3:
                        raise UnsupportedWheelLayoutError(
                            f"Unsupported wheel layout in '{wheel_path.name}': "
                            f"unexpected file directly under '{data_dir}/': {pp}"
                        )
                    subdir = pp.parts[1]
                    if subdir not in SUPPORTED_DATA_SUBDIRS:
                        raise UnsupportedWheelLayoutError(
                            f"Unsupported wheel layout in '{wheel_path.name}': "
                            f"'{data_dir}/{subdir}/' is not supported by PyShare v0.1 "
                            f"(supported .data layouts: {sorted(SUPPORTED_DATA_SUBDIRS)})"
                        )

        wheel_meta_member = f"{dist_info_dir}/WHEEL"
        pkg_meta_member = f"{dist_info_dir}/METADATA"
        names_set = set(zf.namelist())
        if wheel_meta_member not in names_set or pkg_meta_member not in names_set:
            raise UnsupportedWheelLayoutError(
                f"Unsupported wheel layout in '{wheel_path.name}': missing WHEEL or METADATA in {dist_info_dir}"
            )

        wheel_meta_text = zf.read(wheel_meta_member).decode("utf-8", errors="replace")
        wheel_msg = Parser().parsestr(wheel_meta_text)
        wheel_version = (wheel_msg.get("Wheel-Version") or "").strip()
        if not wheel_version or not wheel_version.startswith("1."):
            raise UnsupportedWheelLayoutError(
                f"Unsupported Wheel-Version '{wheel_version}' in '{wheel_path.name}'; only 1.x is supported"
            )

        root_is_purelib = (wheel_msg.get("Root-Is-Purelib") or "true").strip().lower() == "true"
        tags = [t.strip() for t in wheel_msg.get_all("Tag", []) if t.strip()]
        if not tags:
            tags = sorted(str(t) for t in parsed_tags)

        entry_points = {"console_scripts": {}, "gui_scripts": {}}
        ep_member = f"{dist_info_dir}/entry_points.txt"
        if ep_member in names_set:
            ep_text = zf.read(ep_member).decode("utf-8", errors="replace")
            entry_points = _parse_entry_points(ep_text)

    wheel_sha256 = compute_sha256(wheel_path)
    return WheelInfo(
        wheel_path=wheel_path,
        wheel_filename=wheel_path.name,
        wheel_sha256=wheel_sha256,
        name=canon_name,
        raw_name=parsed_name,
        version=version_str,
        tag_key=tag_key,
        wheel_tags=tags,
        is_purelib=root_is_purelib,
        dist_info_dir=dist_info_dir,
        data_dir=data_dir,
        entry_points=entry_points,
    )


def make_writable_recursive(path: Path) -> None:
    """Restore owner write permissions recursively so a store directory can be removed."""
    if not path.exists():
        return
    for root, dirs, files in os.walk(path, topdown=True):
        root_p = Path(root)
        try:
            os.chmod(root_p, 0o755)
        except OSError:
            pass
        for fname in files:
            fp = root_p / fname
            if not fp.is_symlink():
                try:
                    os.chmod(fp, 0o644)
                except OSError:
                    pass


def _harden_permissions(store_entry_dir: Path, file_modes: dict[Path, int]) -> None:
    """Set read-only permissions on all files and directories inside a store entry."""
    for file_path, mode in file_modes.items():
        os.chmod(file_path, mode)
    meta_file = store_entry_dir / STORE_META_FILENAME
    if meta_file.exists():
        os.chmod(meta_file, 0o444)

    # Bottom-up directory chmod 0o555 so files inside can be created before locking parent dirs
    dir_paths: list[Path] = []
    for root, dirs, _files in os.walk(store_entry_dir, topdown=False):
        for d in dirs:
            dir_paths.append(Path(root) / d)
    for dpath in dir_paths:
        os.chmod(dpath, 0o555)


def extract_wheel_to_store(
    wheel_path: Path,
    target_dir: Path,
    tmp_dir: Path,
    wheel_info: WheelInfo | None = None,
) -> ExtractedWheel:
    """Validate and atomically extract a wheel into an immutable store entry."""
    info = wheel_info or validate_wheel(wheel_path)

    if target_dir.exists():
        meta_path = target_dir / STORE_META_FILENAME
        if meta_path.is_file():
            meta = json.loads(meta_path.read_text(encoding="utf-8"))
            return ExtractedWheel(
                info=info,
                store_path=target_dir,
                total_bytes=int(meta["total_bytes"]),
                disk_bytes=int(meta["disk_bytes"]),
                file_count=int(meta["file_count"]),
            )

    tmp_dir.mkdir(parents=True, exist_ok=True)
    stage_dir = tmp_dir / f"stage-{info.name}-{info.version}-{uuid.uuid4().hex[:8]}"
    files_root = stage_dir / "files"
    scripts_root = stage_dir / "scripts"
    files_root.mkdir(parents=True, exist_ok=True)

    file_records: dict[str, dict[str, object]] = {}
    script_records: dict[str, dict[str, object]] = {}
    file_modes: dict[Path, int] = {}
    total_bytes = 0
    disk_bytes = 0
    file_count = 0

    try:
        with zipfile.ZipFile(wheel_path, "r") as zf:
            for zinfo in zf.infolist():
                pp = _validate_zip_member(zinfo)
                if not pp.parts or zinfo.is_dir():
                    continue

                if info.data_dir and pp.parts[0] == info.data_dir:
                    subdir = pp.parts[1]
                    rel_parts = pp.parts[2:]
                    if subdir in ("purelib", "platlib"):
                        dest_base = files_root
                        record_map = file_records
                    elif subdir == "scripts":
                        scripts_root.mkdir(parents=True, exist_ok=True)
                        dest_base = scripts_root
                        record_map = script_records
                    else:
                        raise UnsupportedWheelLayoutError(
                            f"Unsupported .data/{subdir}/ layout in {info.wheel_filename}"
                        )
                    rel_path = Path(*rel_parts)
                else:
                    dest_base = files_root
                    record_map = file_records
                    rel_path = Path(*pp.parts)

                dest_path = dest_base / rel_path
                if dest_path.exists():
                    raise UnsupportedWheelLayoutError(
                        f"Conflicting path '{rel_path}' in wheel '{info.wheel_filename}'"
                    )
                dest_path.parent.mkdir(parents=True, exist_ok=True)

                with zf.open(zinfo, "r") as src, dest_path.open("wb") as dst:
                    shutil.copyfileobj(src, dst)

                unix_perm = (zinfo.external_attr >> 16) & 0o777
                is_exec = bool(unix_perm & 0o111) or dest_base == scripts_root
                target_mode = 0o555 if is_exec else 0o444
                file_modes[dest_path] = target_mode

                st = dest_path.stat()
                sha = compute_sha256(dest_path)
                rel_posix = rel_path.as_posix()
                record_map[rel_posix] = {
                    "sha256": sha,
                    "size": st.st_size,
                    "mode": oct(target_mode),
                }
                total_bytes += st.st_size
                disk_bytes += getattr(st, "st_blocks", 0) * 512
                file_count += 1

        meta_payload = {
            "schema_version": 1,
            "name": info.name,
            "raw_name": info.raw_name,
            "version": info.version,
            "tag_key": info.tag_key,
            "tags": info.wheel_tags,
            "wheel_filename": info.wheel_filename,
            "wheel_sha256": info.wheel_sha256,
            "is_purelib": info.is_purelib,
            "dist_info_dir": info.dist_info_dir,
            "total_bytes": total_bytes,
            "disk_bytes": disk_bytes,
            "file_count": file_count,
            "files": file_records,
            "scripts": script_records,
            "entry_points": info.entry_points,
        }
        (stage_dir / STORE_META_FILENAME).write_text(
            json.dumps(meta_payload, indent=2) + "\n", encoding="utf-8"
        )

        _harden_permissions(stage_dir, file_modes)

        target_dir.parent.mkdir(parents=True, exist_ok=True)
        try:
            os.replace(stage_dir, target_dir)
            os.chmod(target_dir, 0o555)
        except OSError:
            if target_dir.exists() and (target_dir / STORE_META_FILENAME).exists():
                make_writable_recursive(stage_dir)
                shutil.rmtree(stage_dir, ignore_errors=True)
                meta = json.loads(
                    (target_dir / STORE_META_FILENAME).read_text(encoding="utf-8")
                )
                return ExtractedWheel(
                    info=info,
                    store_path=target_dir,
                    total_bytes=int(meta["total_bytes"]),
                    disk_bytes=int(meta["disk_bytes"]),
                    file_count=int(meta["file_count"]),
                )
            raise

        return ExtractedWheel(
            info=info,
            store_path=target_dir,
            total_bytes=total_bytes,
            disk_bytes=disk_bytes,
            file_count=file_count,
        )
    except Exception:
        if stage_dir.exists():
            make_writable_recursive(stage_dir)
            shutil.rmtree(stage_dir, ignore_errors=True)
        raise
