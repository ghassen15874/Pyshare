"""Safe sdist extraction and PEP 518 pyproject.toml / [build-system] validation."""

from __future__ import annotations

import lzma
import os
import posixpath
import re
import shutil
import stat
import tarfile
import zipfile
import zlib
from dataclasses import dataclass
from pathlib import Path
from typing import Any

from packaging.requirements import InvalidRequirement, Requirement

from pyshare.exceptions import SdistError
from pyshare.toml_compat import load_toml_file

DEFAULT_LEGACY_BUILD_REQUIRES = ("setuptools>=40.8.0",)
DEFAULT_LEGACY_BUILD_BACKEND = "setuptools.build_meta:__legacy__"

MAX_SDIST_MEMBER_BYTES = 512 * 1024 * 1024  # 512 MiB
MAX_SDIST_TOTAL_BYTES = 2 * 1024 * 1024 * 1024  # 2 GiB
MAX_SDIST_FILES = 50_000
MAX_SYMLINK_TARGET_BYTES = 4096
MAX_SYMLINK_HOPS = 8
_COPY_CHUNK_SIZE = 256 * 1024

_ARCHIVE_READ_ERRORS = (
    tarfile.TarError,
    zipfile.BadZipFile,
    zlib.error,
    lzma.LZMAError,
    EOFError,
    OSError,
)

_BACKEND_SPEC_RE = re.compile(
    r"^[A-Za-z_][A-Za-z0-9_]*(?:\.[A-Za-z_][A-Za-z0-9_]*)*"
    r"(?::[A-Za-z_][A-Za-z0-9_]*(?:\.[A-Za-z_][A-Za-z0-9_]*)*)?$"
)


@dataclass(frozen=True)
class BuildSystemSpec:
    """Validated PEP 517/518 [build-system] declaration."""

    requires: tuple[str, ...]
    build_backend: str
    backend_path: tuple[str, ...]
    is_legacy_default: bool
    project_name: str | None = None
    project_version: str | None = None


@dataclass(frozen=True)
class SafeSdistExtractionResult:
    """Summary of a verified, safely unpacked source distribution."""

    archive_path: Path
    source_dir: Path
    stripped_prefix: str | None
    file_count: int
    total_bytes: int


def validate_backend_paths(source_dir: Path, raw_paths: Any) -> tuple[str, ...]:
    """Validate PEP 517 `backend-path` entries stay strictly inside `source_dir`."""
    if not isinstance(raw_paths, list) or not all(
        isinstance(item, str) for item in raw_paths
    ):
        raise SdistError("[build-system].backend-path must be a list of strings.")

    source_root = source_dir.resolve()
    validated: list[str] = []
    for raw in raw_paths:
        if not raw or "\x00" in raw or "\\" in raw:
            raise SdistError(
                f"Invalid [build-system].backend-path entry: {raw!r}"
            )
        if raw.startswith("/") or os.path.isabs(raw) or (
            len(raw) >= 2 and raw[1] == ":" and raw[0].isalpha()
        ):
            raise SdistError(
                f"Absolute path forbidden in [build-system].backend-path: {raw!r}"
            )
        norm = posixpath.normpath(raw)
        if norm == ".." or norm.startswith("../"):
            raise SdistError(
                f"Path traversal outside source directory in backend-path: {raw!r}"
            )
        candidate = (source_root / norm).resolve()
        if not candidate.is_relative_to(source_root):
            raise SdistError(
                f"Symlink escape detected in [build-system].backend-path: {raw!r}"
            )
        if not candidate.is_dir():
            raise SdistError(
                f"[build-system].backend-path directory does not exist inside source tree: {raw!r}"
            )
        rel = candidate.relative_to(source_root).as_posix()
        validated.append("." if rel == "." else rel)
    return tuple(validated)


def validate_build_backend_spec(raw_backend: Any) -> str:
    """Validate PEP 517 `build-backend` import specification."""
    if not isinstance(raw_backend, str) or not raw_backend.strip():
        raise SdistError("[build-system].build-backend must be a non-empty string.")
    spec = raw_backend.strip()
    if spec != raw_backend or not _BACKEND_SPEC_RE.match(spec):
        raise SdistError(
            f"Malformed [build-system].build-backend import specification: {raw_backend!r}"
        )
    return spec


def parse_build_system(source_dir: Path) -> BuildSystemSpec:
    """Load and validate PEP 518 pyproject.toml [build-system] metadata."""
    pyproject_path = source_dir / "pyproject.toml"
    if not pyproject_path.is_file():
        return BuildSystemSpec(
            requires=DEFAULT_LEGACY_BUILD_REQUIRES,
            build_backend=DEFAULT_LEGACY_BUILD_BACKEND,
            backend_path=(),
            is_legacy_default=True,
        )

    try:
        data = load_toml_file(pyproject_path)
    except Exception as exc:
        raise SdistError(f"Failed parsing {pyproject_path}: {exc}") from exc

    project_meta = data.get("project")
    proj_name: str | None = None
    proj_ver: str | None = None
    if isinstance(project_meta, dict):
        if isinstance(project_meta.get("name"), str) and project_meta["name"].strip():
            proj_name = project_meta["name"].strip()
        if isinstance(project_meta.get("version"), str) and project_meta["version"].strip():
            proj_ver = project_meta["version"].strip()

    if "build-system" not in data:
        return BuildSystemSpec(
            requires=DEFAULT_LEGACY_BUILD_REQUIRES,
            build_backend=DEFAULT_LEGACY_BUILD_BACKEND,
            backend_path=(),
            is_legacy_default=True,
            project_name=proj_name,
            project_version=proj_ver,
        )

    bs = data["build-system"]
    if not isinstance(bs, dict):
        raise SdistError("[build-system] in pyproject.toml must be a table.")

    if "requires" not in bs:
        raise SdistError("[build-system] table must declare a 'requires' array.")
    raw_reqs = bs["requires"]
    if not isinstance(raw_reqs, list) or not all(isinstance(r, str) for r in raw_reqs):
        raise SdistError("[build-system].requires must be a list of PEP 508 strings.")

    validated_reqs: list[str] = []
    for raw_req in raw_reqs:
        cleaned = raw_req.strip()
        if not cleaned:
            raise SdistError("[build-system].requires cannot contain empty strings.")
        try:
            Requirement(cleaned)
        except InvalidRequirement as exc:
            raise SdistError(
                f"Invalid requirement {raw_req!r} in [build-system].requires: {exc}"
            ) from exc
        validated_reqs.append(cleaned)

    backend = (
        validate_build_backend_spec(bs["build-backend"])
        if "build-backend" in bs
        else DEFAULT_LEGACY_BUILD_BACKEND
    )
    backend_paths = (
        validate_backend_paths(source_dir, bs["backend-path"])
        if "backend-path" in bs
        else ()
    )

    return BuildSystemSpec(
        requires=tuple(validated_reqs),
        build_backend=backend,
        backend_path=backend_paths,
        is_legacy_default=False,
        project_name=proj_name,
        project_version=proj_ver,
    )


def _normalize_archive_member_path(raw_name: str, *, allow_root_dot: bool = True) -> str | None:
    """Validate and normalize a relative archive member path, returning None only for benign './' root."""
    if not raw_name:
        raise SdistError("Archive contains an empty member path.")
    if "\x00" in raw_name or "\\" in raw_name:
        raise SdistError(f"Unsafe archive member path: {raw_name!r}")
    if raw_name.startswith("/"):
        raise SdistError(f"Absolute archive member path forbidden: {raw_name!r}")
    if len(raw_name) >= 2 and raw_name[1] == ":" and raw_name[0].isalpha():
        raise SdistError(f"Drive-prefixed archive member path forbidden: {raw_name!r}")

    trimmed = raw_name.rstrip("/")
    if trimmed in ("", ".") and allow_root_dot:
        return None

    parts = trimmed.split("/")
    if parts and parts[0] == ".":
        parts = parts[1:]
    if not parts:
        return None
    for part in parts:
        if part in ("", ".", ".."):
            raise SdistError(f"Path traversal or malformed archive member: {raw_name!r}")
    return "/".join(parts)


def _detect_single_top_prefix(paths: list[str]) -> str | None:
    """Return single top-level directory wrapper if every entry sits cleanly beneath it."""
    if not paths:
        return None
    top_segments = {p.split("/", 1)[0] for p in paths}
    if len(top_segments) != 1:
        return None
    prefix = next(iter(top_segments))
    # Only strip when at least one nested entry exists under <prefix>/...
    if any("/" in p for p in paths):
        return prefix
    return None


def _strip_prefix(rel_posix: str, prefix: str | None) -> str | None:
    if prefix is None:
        return rel_posix
    if rel_posix == prefix:
        return None
    if rel_posix.startswith(prefix + "/"):
        return rel_posix[len(prefix) + 1 :]
    return rel_posix


def _validate_symlink_target_syntax(link_rel_posix: str, link_target: str) -> str:
    """Validate symlink target syntax and lexical containment within archive root."""
    if not link_target or "\x00" in link_target or "\\" in link_target:
        raise SdistError(
            f"Unsafe symlink target {link_target!r} at {link_rel_posix}"
        )
    if link_target.startswith("/") or (
        len(link_target) >= 2 and link_target[1] == ":" and link_target[0].isalpha()
    ):
        raise SdistError(
            f"Absolute symlink escape forbidden: {link_rel_posix} -> {link_target!r}"
        )
    parent = posixpath.dirname(link_rel_posix)
    joined = posixpath.join(parent, link_target) if parent else link_target
    resolved_rel = posixpath.normpath(joined)
    if resolved_rel == ".." or resolved_rel.startswith("../"):
        raise SdistError(
            f"Symlink escape outside archive root: {link_rel_posix} -> {link_target!r}"
        )
    return link_target


def _resolve_symlink_target_in_table(
    link_rel_posix: str,
    symlinks: dict[str, str],
    *,
    max_hops: int = MAX_SYMLINK_HOPS,
) -> str:
    """Resolve a symlink's target segment-by-segment across all archive symlinks.

    Unlike pure lexical `normpath`, this evaluates intermediate symlink prefixes
    so tricks like `d1/d2/d3/link1 -> ../../..` combined with
    `link2 -> d1/d2/d3/link1/../../evil` or multi-segment symlink chains/cycles
    are detected regardless of member order in the archive.
    """
    parent = posixpath.dirname(link_rel_posix)
    initial_segments = (parent.split("/") if parent else []) + symlinks[link_rel_posix].split("/")

    queue: list[str] = [s for s in initial_segments if s and s != "."]
    stack: list[str] = []
    hops = 0

    while queue:
        seg = queue.pop(0)
        if seg == "" or seg == ".":
            continue
        if seg == "..":
            if not stack:
                raise SdistError(
                    f"Symlink escape outside archive root via chain at '{link_rel_posix}'"
                )
            stack.pop()
            continue

        stack.append(seg)
        prefix = "/".join(stack)
        if prefix in symlinks:
            hops += 1
            if hops > max_hops:
                raise SdistError(
                    f"Cyclic or deep symlink chain starting at '{link_rel_posix}'"
                )
            # Replace resolved symlink prefix with its parent + target segments
            sym_parent = posixpath.dirname(prefix)
            stack = sym_parent.split("/") if sym_parent else []
            target_parts = [p for p in symlinks[prefix].split("/") if p and p != "."]
            queue = target_parts + queue

    return "/".join(stack) if stack else "."


def _validate_archive_graph(
    explicit_kinds: dict[str, str],
    implicit_dirs: set[str],
    symlinks: dict[str, str],
    hardlinks: list[tuple[str, str]],
) -> None:
    """Perform order-independent conflict, ancestor, hardlink, and symlink validation."""
    # 1. Every implicit parent directory must not collide with any non-directory member
    for ancestor in sorted(implicit_dirs):
        existing_kind = explicit_kinds.get(ancestor)
        if existing_kind is not None and existing_kind != "dir":
            if existing_kind == "symlink":
                raise SdistError(
                    f"Archive entry traverses through symlink ancestor '{ancestor}'"
                )
            raise SdistError(
                f"Archive conflict: '{ancestor}' ({existing_kind}) collides with implicit parent directory"
            )

    # 2. Check every entry's ancestors independently of member iteration order
    for rel in sorted(explicit_kinds.keys()):
        parts = rel.split("/")
        for idx in range(1, len(parts)):
            ancestor = "/".join(parts[:idx])
            anc_kind = explicit_kinds.get(ancestor)
            if anc_kind is not None and anc_kind != "dir":
                if anc_kind == "symlink":
                    raise SdistError(
                        f"Archive entry '{rel}' traverses through symlink ancestor '{ancestor}'"
                    )
                raise SdistError(
                    f"Archive entry '{rel}' has non-directory ancestor '{ancestor}' ({anc_kind})"
                )

    # 3. Validate hardlinks strictly target an existing regular file
    for link_rel, target_rel in hardlinks:
        if explicit_kinds.get(target_rel) != "file":
            raise SdistError(
                f"Hardlink escape or invalid target in archive: {link_rel} -> {target_rel!r}"
            )

    # 4. Validate all symlink chains and multi-segment targets across full symlink table
    for sym_rel in sorted(symlinks.keys()):
        _resolve_symlink_target_in_table(sym_rel, symlinks)


def _open_regular_file_nofollow(dst_path: Path, mode: int = 0o600):
    flags = os.O_WRONLY | os.O_CREAT | os.O_EXCL
    if hasattr(os, "O_NOFOLLOW"):
        flags |= os.O_NOFOLLOW
    fd = os.open(dst_path, flags, mode)
    return os.fdopen(fd, "wb")


def _ensure_dir_nofollow(dir_path: Path, root: Path) -> None:
    """Create directory components iteratively without following any symlinks."""
    rel_parts = dir_path.relative_to(root).parts if dir_path != root else ()
    cur = root
    for part in rel_parts:
        cur = cur / part
        if cur.is_symlink():
            raise SdistError(
                f"Refusing to traverse symlink during extraction: {cur.relative_to(root)}"
            )
        if not cur.exists():
            cur.mkdir(mode=0o755)
        elif not cur.is_dir():
            raise SdistError(
                f"Expected directory during extraction, found non-directory: {cur.relative_to(root)}"
            )


def _stream_copy_bounded(
    src_fh: Any,
    dst_path: Path,
    *,
    max_member_bytes: int,
    remaining_total: int,
) -> int:
    written = 0
    try:
        with _open_regular_file_nofollow(dst_path, 0o600) as out_fh:
            while True:
                chunk = src_fh.read(_COPY_CHUNK_SIZE)
                if not chunk:
                    break
                written += len(chunk)
                if written > max_member_bytes:
                    raise SdistError(
                        f"Archive member exceeds uncompressed byte limit ({max_member_bytes} bytes): {dst_path.name}"
                    )
                if written > remaining_total:
                    raise SdistError(
                        "Archive total uncompressed size exceeds safety budget."
                    )
                out_fh.write(chunk)
    except SdistError:
        raise
    except _ARCHIVE_READ_ERRORS as exc:
        raise SdistError(
            f"Corrupt or truncated archive stream while extracting '{dst_path.name}': {exc}"
        ) from exc
    return written


def _extract_tar_safe(
    archive_path: Path,
    dest_dir: Path,
    *,
    max_member_bytes: int,
    max_total_bytes: int,
    max_files: int,
) -> SafeSdistExtractionResult:
    try:
        tf_cm = tarfile.open(archive_path, mode="r:*")
    except _ARCHIVE_READ_ERRORS as exc:
        raise SdistError(f"Failed opening source archive {archive_path}: {exc}") from exc

    with tf_cm as tf:
        try:
            members = tf.getmembers()
        except _ARCHIVE_READ_ERRORS as exc:
            raise SdistError(
                f"Corrupt or truncated tar archive '{archive_path.name}': {exc}"
            ) from exc

        if len(members) > max_files:
            raise SdistError(
                f"Archive contains {len(members)} entries, exceeding limit ({max_files})."
            )

        raw_records: list[tuple[tarfile.TarInfo, str, str]] = []
        raw_paths_for_prefix: list[str] = []
        for m in members:
            if m.ischr() or m.isblk() or m.isfifo() or m.isdev():
                raise SdistError(
                    f"Unsupported special/device entry in archive: {m.name!r}"
                )
            if not (m.isdir() or m.isreg() or m.issym() or m.islnk()):
                raise SdistError(
                    f"Unsupported tar member type {m.type!r} in archive: {m.name!r}"
                )
            norm = _normalize_archive_member_path(m.name)
            if norm is None:
                continue
            kind = (
                "dir"
                if m.isdir()
                else "symlink"
                if m.issym()
                else "hardlink"
                if m.islnk()
                else "file"
            )
            raw_records.append((m, norm, kind))
            raw_paths_for_prefix.append(norm)

        stripped_prefix = _detect_single_top_prefix(raw_paths_for_prefix)

        dirs_plan: list[str] = []
        files_plan: list[tuple[tarfile.TarInfo, str]] = []
        hardlinks_plan: list[tuple[str, str]] = []
        symlinks_plan: list[tuple[str, str]] = []

        explicit_kinds: dict[str, str] = {}
        implicit_dirs: set[str] = set()
        symlinks: dict[str, str] = {}
        declared_total = 0

        for m, norm, kind in raw_records:
            rel = _strip_prefix(norm, stripped_prefix)
            if rel is None:
                if kind != "dir":
                    raise SdistError(
                        f"Invalid non-directory archive entry matching top-level prefix '{norm}' ({kind})"
                    )
                continue

            if rel in explicit_kinds:
                raise SdistError(
                    f"Duplicate or conflicting archive entry for '{rel}' "
                    f"({explicit_kinds[rel]} vs {kind})"
                )
            explicit_kinds[rel] = kind

            parts = rel.split("/")
            for idx in range(1, len(parts)):
                implicit_dirs.add("/".join(parts[:idx]))

            if kind == "dir":
                dirs_plan.append(rel)
            elif kind == "symlink":
                symlinks[rel] = _validate_symlink_target_syntax(rel, m.linkname)
                symlinks_plan.append((rel, m.linkname))
            elif kind == "hardlink":
                raw_link = _normalize_archive_member_path(m.linkname, allow_root_dot=False)
                assert raw_link is not None
                link_rel = _strip_prefix(raw_link, stripped_prefix)
                if not link_rel:
                    raise SdistError(
                        f"Hardlink escape or invalid target in archive: {rel} -> {m.linkname!r}"
                    )
                hardlinks_plan.append((rel, link_rel))
            else:
                if m.size < 0 or m.size > max_member_bytes:
                    raise SdistError(
                        f"Archive member '{rel}' size ({m.size}) exceeds limit ({max_member_bytes})."
                    )
                declared_total += m.size
                if declared_total > max_total_bytes:
                    raise SdistError(
                        f"Archive total size ({declared_total}) exceeds limit ({max_total_bytes})."
                    )
                files_plan.append((m, rel))

        _validate_archive_graph(explicit_kinds, implicit_dirs, symlinks, hardlinks_plan)

        dest_root = dest_dir.resolve()
        total_written = 0
        file_count = 0

        # Extract in strict order: dirs -> regular files -> hardlinks -> symlinks
        for rel in sorted(dirs_plan):
            _ensure_dir_nofollow(dest_root / rel, dest_root)

        for m, rel in files_plan:
            dst = dest_root / rel
            _ensure_dir_nofollow(dst.parent, dest_root)
            try:
                src_fh = tf.extractfile(m)
            except _ARCHIVE_READ_ERRORS as exc:
                raise SdistError(
                    f"Corrupt tar entry '{rel}': {exc}"
                ) from exc
            if src_fh is None:
                raise SdistError(f"Could not read regular archive member: {rel}")
            with src_fh:
                written = _stream_copy_bounded(
                    src_fh,
                    dst,
                    max_member_bytes=max_member_bytes,
                    remaining_total=max_total_bytes - total_written,
                )
            total_written += written
            file_count += 1
            perm = 0o755 if (m.mode & 0o111) else 0o644
            os.chmod(dst, perm)

        for rel, target_rel in hardlinks_plan:
            dst = dest_root / rel
            _ensure_dir_nofollow(dst.parent, dest_root)
            src_target = dest_root / target_rel
            resolved_src = src_target.resolve()
            if (
                src_target.is_symlink()
                or not resolved_src.is_relative_to(dest_root)
                or not src_target.is_file()
            ):
                raise SdistError(f"Invalid hardlink target at extraction: {rel}")
            os.link(src_target, dst)

        for rel, linkname in symlinks_plan:
            dst = dest_root / rel
            _ensure_dir_nofollow(dst.parent, dest_root)
            os.symlink(linkname, dst)

    return SafeSdistExtractionResult(
        archive_path=archive_path,
        source_dir=dest_dir,
        stripped_prefix=stripped_prefix,
        file_count=file_count,
        total_bytes=total_written,
    )


def _extract_zip_safe(
    archive_path: Path,
    dest_dir: Path,
    *,
    max_member_bytes: int,
    max_total_bytes: int,
    max_files: int,
) -> SafeSdistExtractionResult:
    try:
        zf_cm = zipfile.ZipFile(archive_path, "r")
    except _ARCHIVE_READ_ERRORS as exc:
        raise SdistError(f"Failed opening zip archive {archive_path}: {exc}") from exc

    with zf_cm as zf:
        try:
            infos = zf.infolist()
        except _ARCHIVE_READ_ERRORS as exc:
            raise SdistError(
                f"Corrupt zip central directory in {archive_path.name}: {exc}"
            ) from exc

        if len(infos) > max_files:
            raise SdistError(
                f"Zip archive contains {len(infos)} entries, exceeding limit ({max_files})."
            )

        raw_records: list[tuple[zipfile.ZipInfo, str, str, str | None]] = []
        raw_paths_for_prefix: list[str] = []
        for info in infos:
            mode = (info.external_attr >> 16) & 0o170000
            if mode in (stat.S_IFCHR, stat.S_IFBLK, stat.S_IFIFO, stat.S_IFSOCK):
                raise SdistError(
                    f"Unsupported special/device entry in zip archive: {info.filename!r}"
                )
            norm = _normalize_archive_member_path(info.filename)
            if norm is None:
                continue
            is_sym = mode == stat.S_IFLNK
            sym_target: str | None = None
            if is_sym:
                if info.file_size > MAX_SYMLINK_TARGET_BYTES:
                    raise SdistError(
                        f"Excessive zip symlink target size: {info.filename!r}"
                    )
                try:
                    with zf.open(info, "r") as sf:
                        raw_sym = sf.read(MAX_SYMLINK_TARGET_BYTES + 1)
                except _ARCHIVE_READ_ERRORS as exc:
                    raise SdistError(
                        f"Corrupt zip symlink entry {info.filename!r}: {exc}"
                    ) from exc
                if len(raw_sym) > MAX_SYMLINK_TARGET_BYTES:
                    raise SdistError(
                        f"Zip symlink target payload exceeds actual limit ({MAX_SYMLINK_TARGET_BYTES} bytes): {info.filename!r}"
                    )
                try:
                    sym_target = raw_sym.decode("utf-8", errors="strict")
                except UnicodeDecodeError as exc:
                    raise SdistError(
                        f"Invalid UTF-8 symlink target in zip archive {info.filename!r}: {exc}"
                    ) from exc

            kind = "dir" if info.is_dir() else ("symlink" if sym_target is not None else "file")
            raw_records.append((info, norm, kind, sym_target))
            raw_paths_for_prefix.append(norm)

        stripped_prefix = _detect_single_top_prefix(raw_paths_for_prefix)

        dirs_plan: list[str] = []
        files_plan: list[tuple[zipfile.ZipInfo, str]] = []
        symlinks_plan: list[tuple[str, str]] = []

        explicit_kinds: dict[str, str] = {}
        implicit_dirs: set[str] = set()
        symlinks: dict[str, str] = {}
        declared_total = 0

        for info, norm, kind, sym_target in raw_records:
            rel = _strip_prefix(norm, stripped_prefix)
            if rel is None:
                if kind != "dir":
                    raise SdistError(
                        f"Invalid non-directory zip entry matching top-level prefix '{norm}' ({kind})"
                    )
                continue

            if rel in explicit_kinds:
                raise SdistError(
                    f"Duplicate or conflicting zip entry for '{rel}' "
                    f"({explicit_kinds[rel]} vs {kind})"
                )
            explicit_kinds[rel] = kind

            parts = rel.split("/")
            for idx in range(1, len(parts)):
                implicit_dirs.add("/".join(parts[:idx]))

            if kind == "dir":
                dirs_plan.append(rel)
            elif kind == "symlink":
                assert sym_target is not None
                symlinks[rel] = _validate_symlink_target_syntax(rel, sym_target)
                symlinks_plan.append((rel, sym_target))
            else:
                if info.file_size < 0 or info.file_size > max_member_bytes:
                    raise SdistError(
                        f"Zip member '{rel}' size ({info.file_size}) exceeds limit ({max_member_bytes})."
                    )
                declared_total += info.file_size
                if declared_total > max_total_bytes:
                    raise SdistError(
                        f"Zip total size ({declared_total}) exceeds limit ({max_total_bytes})."
                    )
                files_plan.append((info, rel))

        _validate_archive_graph(explicit_kinds, implicit_dirs, symlinks, [])

        dest_root = dest_dir.resolve()
        total_written = 0
        file_count = 0

        # Extract in strict order: dirs -> regular files -> symlinks
        for rel in sorted(dirs_plan):
            _ensure_dir_nofollow(dest_root / rel, dest_root)

        for info, rel in files_plan:
            dst = dest_root / rel
            _ensure_dir_nofollow(dst.parent, dest_root)
            try:
                src_fh_cm = zf.open(info, "r")
            except _ARCHIVE_READ_ERRORS as exc:
                raise SdistError(
                    f"Corrupt zip entry '{rel}': {exc}"
                ) from exc
            with src_fh_cm as src_fh:
                written = _stream_copy_bounded(
                    src_fh,
                    dst,
                    max_member_bytes=max_member_bytes,
                    remaining_total=max_total_bytes - total_written,
                )
            total_written += written
            file_count += 1
            unix_mode = (info.external_attr >> 16) & 0o777
            perm = 0o755 if (unix_mode & 0o111) else 0o644
            os.chmod(dst, perm)

        for rel, sym_target in symlinks_plan:
            dst = dest_root / rel
            _ensure_dir_nofollow(dst.parent, dest_root)
            os.symlink(sym_target, dst)

    return SafeSdistExtractionResult(
        archive_path=archive_path,
        source_dir=dest_dir,
        stripped_prefix=stripped_prefix,
        file_count=file_count,
        total_bytes=total_written,
    )


def extract_sdist_safe(
    archive_path: Path,
    dest_dir: Path,
    *,
    max_member_bytes: int = MAX_SDIST_MEMBER_BYTES,
    max_total_bytes: int = MAX_SDIST_TOTAL_BYTES,
    max_files: int = MAX_SDIST_FILES,
) -> SafeSdistExtractionResult:
    """Safely validate and unpack a .tar.* or .zip source archive into `dest_dir`."""
    if not archive_path.is_file():
        raise SdistError(f"Source archive not found: {archive_path}")

    created_dest = not dest_dir.exists()
    dest_dir.mkdir(parents=True, exist_ok=True)
    os.chmod(dest_dir, 0o700)
    if any(dest_dir.iterdir()):
        raise SdistError(f"Extraction destination directory is not empty: {dest_dir}")

    name_lower = archive_path.name.lower()
    try:
        try:
            is_zip = name_lower.endswith(".zip") or zipfile.is_zipfile(archive_path)
        except OSError as exc:
            raise SdistError(f"Failed reading source archive {archive_path}: {exc}") from exc
        if is_zip:
            return _extract_zip_safe(
                archive_path,
                dest_dir,
                max_member_bytes=max_member_bytes,
                max_total_bytes=max_total_bytes,
                max_files=max_files,
            )
        return _extract_tar_safe(
            archive_path,
            dest_dir,
            max_member_bytes=max_member_bytes,
            max_total_bytes=max_total_bytes,
            max_files=max_files,
        )
    except Exception:
        if created_dest and dest_dir.exists():
            shutil.rmtree(dest_dir, ignore_errors=True)
        else:
            for item in list(dest_dir.iterdir()):
                if item.is_dir() and not item.is_symlink():
                    shutil.rmtree(item, ignore_errors=True)
                else:
                    item.unlink(missing_ok=True)
        raise
