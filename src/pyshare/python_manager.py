"""Python interpreter discovery, .python-version resolution, and registry management."""

from __future__ import annotations

import os
import re
import shutil
from dataclasses import dataclass
from pathlib import Path
from typing import Iterable, Sequence

from packaging.specifiers import InvalidSpecifier, SpecifierSet
from packaging.version import InvalidVersion, Version

from pyshare.config import PYTHON_VERSION_FILENAME, PyShareConfig
from pyshare.db import InterpreterRecord, RegistryDB
from pyshare.env import (
    ProbedInterpreter,
    detect_virtualenv_cfg,
    probe_interpreter,
    resolve_virtualenv_base_candidates,
)
from pyshare.exceptions import CompatibilityError, ConfigError
from pyshare.journal import atomic_write_text_durable, fsync_dir
from pyshare.locks import LockManager

_PYTHON_BIN_RE = re.compile(r"^python(?:3(?:\.\d+)?)?$")
MIN_SUPPORTED_PYTHON = Version("3.10.0")


@dataclass(frozen=True)
class PythonInterpreter:
    """Validated Python interpreter descriptor returned by discovery and registry queries."""

    canonical_path: str
    executable_path: str
    version: str
    major_minor: str
    implementation: str
    architecture: str
    soabi: str
    platform_tag: str
    abi_tags: tuple[str, ...]
    source: str
    stale_refreshed: bool = False

    @property
    def parsed_version(self) -> Version:
        return Version(self.version)

    @classmethod
    def from_record(
        cls, rec: InterpreterRecord, *, stale_refreshed: bool = False
    ) -> PythonInterpreter:
        return cls(
            canonical_path=rec.canonical_path,
            executable_path=rec.executable_path,
            version=rec.version,
            major_minor=rec.major_minor,
            implementation=rec.implementation,
            architecture=rec.architecture,
            soabi=rec.soabi,
            platform_tag=rec.platform_tag,
            abi_tags=tuple(rec.abi_tags),
            source=rec.source,
            stale_refreshed=stale_refreshed,
        )

    @classmethod
    def from_probed(
        cls, probed: ProbedInterpreter, *, source: str
    ) -> PythonInterpreter:
        return cls(
            canonical_path=probed.canonical_path,
            executable_path=probed.requested_path,
            version=probed.version,
            major_minor=probed.major_minor,
            implementation=probed.implementation,
            architecture=probed.architecture,
            soabi=probed.soabi,
            platform_tag=probed.platform_tag,
            abi_tags=tuple(probed.supported_tags),
            source=source,
        )


def _stat_signature(path: Path) -> tuple[int, int]:
    st = path.stat()
    return int(st.st_size), int(st.st_mtime_ns)


def parse_python_version_spec(raw: str) -> str:
    """Parse and validate a single .python-version specification line."""
    text = raw.strip()
    if not text:
        raise ConfigError("Empty Python version specification.")
    if any(ch in text for ch in ("\n", "\r", "\x00")):
        raise ConfigError(f"Invalid multiline/control Python specification: {raw!r}")

    if "/" in text or text.startswith(("~", ".")):
        return text

    spec = text
    impl_prefix = ""
    if "-" in spec and not any(op in spec for op in "<>=!~"):
        prefix, rest = spec.split("-", 1)
        if prefix.lower() in ("cpython", "pypy"):
            impl_prefix = f"{prefix.lower()}-"
            spec = rest

    if any(op in spec for op in "<>=!~"):
        try:
            SpecifierSet(spec)
        except InvalidSpecifier as exc:
            raise ConfigError(f"Invalid Python version specifier '{raw}': {exc}") from exc
        return impl_prefix + spec

    if not re.fullmatch(r"\d+(?:\.\d+){0,2}", spec):
        raise ConfigError(
            f"Invalid Python version string '{raw}'. Expected e.g. '3.14', '3.13.18', '>=3.13', or an executable path."
        )
    parts = [int(p) for p in spec.split(".")]
    if parts[0] < 3 or (parts[0] == 3 and len(parts) >= 2 and parts[1] < 10):
        raise ConfigError(
            f"Python version '{raw}' is below PyShare's minimum supported Python >= 3.10."
        )
    return impl_prefix + spec


def find_python_version_file(start_dir: Path | None = None) -> Path | None:
    """Search start_dir and parent directories for a .python-version file."""
    cur = (start_dir or Path.cwd()).resolve()
    while True:
        cand = cur / PYTHON_VERSION_FILENAME
        if cand.is_file():
            return cand
        if cur.parent == cur:
            return None
        cur = cur.parent


def read_python_version_file(path: Path) -> str:
    """Read and validate the first active version specification from a .python-version file."""
    if not path.is_file():
        raise ConfigError(f"Python version file not found: {path}")
    for line in path.read_text(encoding="utf-8").splitlines():
        stripped = line.strip()
        if not stripped or stripped.startswith("#"):
            continue
        return parse_python_version_spec(stripped)
    raise ConfigError(f"No version specification found in {path}")


def write_python_version_file(project_dir: Path, spec: str) -> Path:
    """Validate and atomically write project_dir/.python-version."""
    normalized = parse_python_version_spec(spec)
    target = project_dir / PYTHON_VERSION_FILENAME
    atomic_write_text_durable(target, normalized + "\n", mode=0o644)
    return target


class PythonManager:
    """Coordinates Python interpreter discovery, registry caching, selection, and lifecycle."""

    def __init__(self, config: PyShareConfig, db: RegistryDB) -> None:
        self.config = config
        self.db = db
        self.locks = LockManager(config)

    def _candidate_search_dirs(self) -> list[tuple[Path, str]]:
        home = Path.home()
        dirs: list[tuple[Path, str]] = []

        if self.config.toolchains_dir.is_dir():
            for child in sorted(self.config.toolchains_dir.iterdir()):
                if (child / "bin").is_dir():
                    dirs.append((child / "bin", "managed"))

        for entry in os.environ.get("PATH", "").split(os.pathsep):
            if entry:
                dirs.append((Path(entry).expanduser(), "discovered"))

        standard_dirs = [
            Path("/usr/bin"),
            Path("/usr/local/bin"),
            home / ".local" / "bin",
        ]
        for sd in standard_dirs:
            dirs.append((sd, "system" if str(sd).startswith("/usr") else "discovered"))

        for glob_root in (
            home / ".pyenv" / "versions",
            home / ".local" / "share" / "uv" / "python",
            home / ".local" / "share" / "mise" / "installs" / "python",
        ):
            if glob_root.is_dir():
                for sub in sorted(glob_root.iterdir()):
                    if (sub / "bin").is_dir():
                        dirs.append((sub / "bin", "discovered"))

        seen_dirs: set[Path] = set()
        unique: list[tuple[Path, str]] = []
        envs_root = self.config.environments_dir.resolve()
        for d, src in dirs:
            if detect_virtualenv_cfg(d / "python") is not None:
                continue
            try:
                resolved = d.resolve()
            except OSError:
                continue
            if not resolved.is_dir():
                continue
            if resolved == envs_root or envs_root in resolved.parents:
                continue
            if resolved not in seen_dirs:
                seen_dirs.add(resolved)
                unique.append((resolved, src))
        return unique

    def _is_inside_managed_envs(self, path: Path) -> bool:
        envs_root = self.config.environments_dir.resolve()
        if envs_root in path.expanduser().parents:
            return True
        try:
            resolved = path.resolve()
        except OSError:
            return False
        return envs_root in resolved.parents

    def inspect_interpreter(
        self,
        python_exe: str | Path,
        *,
        register: bool = False,
        source: str = "explicit",
        allow_virtualenv: bool = False,
    ) -> PythonInterpreter:
        """Validate a Python executable strictly and optionally record it in the registry."""
        cfg_path = detect_virtualenv_cfg(python_exe)
        if not allow_virtualenv and cfg_path is not None:
            base_cands = resolve_virtualenv_base_candidates(
                cfg_path, exe_name=Path(str(python_exe)).name
            )
            hint = f"; use base interpreter '{base_cands[0]}'" if base_cands else ""
            raise CompatibilityError(
                f"Python path '{python_exe}' belongs to a virtual environment "
                f"(found '{cfg_path}'). PyShare requires a base Python interpreter{hint}."
            )

        probed = probe_interpreter(python_exe)
        if not allow_virtualenv and probed.is_virtualenv:
            raise CompatibilityError(
                f"Python path '{python_exe}' resolved to a virtual environment "
                f"(prefix='{probed.prefix}', base_prefix='{probed.base_prefix}'). "
                "PyShare requires a base Python interpreter."
            )
        if Version(probed.version) < MIN_SUPPORTED_PYTHON:
            raise CompatibilityError(
                f"Python {probed.version} at '{probed.canonical_path}' is unsupported; "
                "PyShare requires Python >= 3.10."
            )

        canonical = Path(probed.canonical_path)
        size, mtime_ns = _stat_signature(canonical)

        effective_source = source
        toolchains_root = self.config.toolchains_dir.resolve()
        if toolchains_root in canonical.parents:
            effective_source = "managed"

        if register:
            with self.locks.registry_lock(operation="register_python"):
                rec = self.db.upsert_python_interpreter(
                    canonical_path=probed.canonical_path,
                    executable_path=probed.requested_path,
                    version=probed.version,
                    major_minor=probed.major_minor,
                    implementation=probed.implementation,
                    architecture=probed.architecture,
                    soabi=probed.soabi,
                    platform_tag=probed.platform_tag,
                    abi_tags=probed.supported_tags,
                    source=effective_source,
                    file_size=size,
                    file_mtime_ns=mtime_ns,
                )
            return PythonInterpreter.from_record(rec)

        return PythonInterpreter.from_probed(probed, source=effective_source)

    def discover_interpreters(self, *, persist: bool = True) -> list[PythonInterpreter]:
        """Discover, validate, and deduplicate Python >= 3.10 interpreters from bounded locations."""
        seen_canonical: dict[str, PythonInterpreter] = {}
        stale_removed: list[str] = []

        # Re-validate already registered interpreters first to detect replaced or missing binaries
        if persist:
            for existing in self.db.list_python_interpreters():
                refreshed = self._revalidate_record(existing, remove_if_missing=True)
                if refreshed is None:
                    stale_removed.append(existing.canonical_path)
                else:
                    seen_canonical[refreshed.canonical_path] = refreshed

        # Preserve legitimate base interpreters referenced by any virtualenv dirs on PATH
        path_venv_bases: list[Path] = []
        for entry in os.environ.get("PATH", "").split(os.pathsep):
            if not entry:
                continue
            p_entry = Path(entry).expanduser()
            cfg_path = detect_virtualenv_cfg(p_entry / "python")
            if cfg_path is not None and not self._is_inside_managed_envs(p_entry):
                path_venv_bases.extend(resolve_virtualenv_base_candidates(cfg_path))

        for base_cand in path_venv_bases:
            try:
                resolved_base = str(base_cand.resolve())
            except OSError:
                continue
            if resolved_base in seen_canonical or self._is_inside_managed_envs(base_cand):
                continue
            try:
                base_interp = self.inspect_interpreter(
                    base_cand, register=persist, source="discovered", allow_virtualenv=False
                )
                seen_canonical[base_interp.canonical_path] = base_interp
            except (ConfigError, CompatibilityError):
                continue

        for directory, src in self._candidate_search_dirs():
            try:
                entries = sorted(directory.iterdir())
            except OSError:
                continue
            for cand in entries:
                if not _PYTHON_BIN_RE.match(cand.name):
                    continue
                if cand.is_dir() or not os.access(cand, os.X_OK):
                    continue
                if self._is_inside_managed_envs(cand):
                    continue
                if detect_virtualenv_cfg(cand) is not None:
                    continue
                try:
                    resolved = str(cand.resolve())
                except OSError:
                    continue
                if resolved in seen_canonical:
                    continue
                try:
                    interp = self.inspect_interpreter(
                        cand, register=persist, source=src, allow_virtualenv=False
                    )
                    seen_canonical[interp.canonical_path] = interp
                except (ConfigError, CompatibilityError):
                    continue

        return sorted(
            seen_canonical.values(),
            key=lambda i: (i.parsed_version, i.canonical_path),
            reverse=True,
        )

    def _revalidate_record(
        self, rec: InterpreterRecord, *, remove_if_missing: bool = False
    ) -> PythonInterpreter | None:
        """Re-check executable existence, venv status, and stat signature; never trust stale cached metadata."""
        if (
            detect_virtualenv_cfg(rec.canonical_path) is not None
            or detect_virtualenv_cfg(rec.executable_path) is not None
        ):
            if remove_if_missing:
                self.db.delete_python_interpreter(rec.canonical_path)
            return None

        cpath = Path(rec.canonical_path)
        if not cpath.exists() or cpath.is_dir() or not os.access(cpath, os.X_OK):
            if remove_if_missing:
                self.db.delete_python_interpreter(rec.canonical_path)
            return None

        size, mtime_ns = _stat_signature(cpath)
        if size == rec.file_size and mtime_ns == rec.file_mtime_ns:
            return PythonInterpreter.from_record(rec)

        # Executable changed on disk -> re-probe in isolated mode and refresh DB record
        try:
            refreshed = self.inspect_interpreter(
                cpath, register=True, source=rec.source
            )
            return PythonInterpreter(
                **{**refreshed.__dict__, "stale_refreshed": True}
            )
        except (ConfigError, CompatibilityError):
            if remove_if_missing:
                self.db.delete_python_interpreter(rec.canonical_path)
            return None

    def list_interpreters(self, *, refresh: bool = False) -> tuple[list[PythonInterpreter], list[str]]:
        """Return validated interpreters from registry (discovering on first call or refresh)."""
        records = self.db.list_python_interpreters()
        if refresh or not records:
            discovered = self.discover_interpreters(persist=True)
            return discovered, []

        valid: list[PythonInterpreter] = []
        stale_paths: list[str] = []
        for rec in records:
            checked = self._revalidate_record(rec, remove_if_missing=True)
            if checked is None:
                stale_paths.append(rec.canonical_path)
            else:
                valid.append(checked)

        valid.sort(key=lambda i: (i.parsed_version, i.canonical_path), reverse=True)
        return valid, stale_paths

    def resolve_interpreter_spec(
        self, spec: str | Path, *, register: bool = True
    ) -> PythonInterpreter:
        """Resolve an interpreter path, version string, or PEP 440 specifier without silent fallback."""
        if isinstance(spec, Path):
            return self.inspect_interpreter(spec, register=register, source="explicit")

        raw = str(spec).strip()
        if "/" in raw or raw.startswith(("~", ".")):
            return self.inspect_interpreter(raw, register=register, source="explicit")

        # Also check if spec refers directly to an existing relative file name in PATH/cwd
        normalized = parse_python_version_spec(raw)
        impl_filter: str | None = None
        ver_spec = normalized
        if "-" in normalized and not any(op in normalized for op in "<>=!~"):
            impl_filter, ver_spec = normalized.split("-", 1)

        if register:
            interpreters, _ = self.list_interpreters(refresh=False)
            candidates = interpreters
        else:
            records = self.db.list_python_interpreters()
            candidates = [
                checked
                for rec in records
                if (checked := self._revalidate_record(rec, remove_if_missing=False))
                is not None
            ]
        if not candidates:
            candidates = self.discover_interpreters(persist=register)

        def _matches(interp: PythonInterpreter) -> bool:
            if impl_filter and interp.implementation.lower() != impl_filter:
                return False
            if any(op in ver_spec for op in "<>=!~"):
                return SpecifierSet(ver_spec).contains(interp.parsed_version)
            parts = ver_spec.split(".")
            if len(parts) == 1:
                return interp.parsed_version.major == int(parts[0])
            if len(parts) == 2:
                return interp.major_minor == ver_spec
            return interp.version == ver_spec

        matched = [i for i in candidates if _matches(i)]
        # If registry had cached entries that didn't include a newly installed binary, do one bounded refresh
        if not matched:
            candidates = self.discover_interpreters(persist=register)
            matched = [i for i in candidates if _matches(i)]

        if not matched:
            available = ", ".join(
                f"{i.version} ({i.canonical_path})" for i in candidates
            ) or "none"
            raise CompatibilityError(
                f"No compatible Python interpreter found for specification '{raw}'. "
                f"Discovered interpreters: {available}."
            )

        # Deterministic preference: highest version, managed first, canonical path
        matched.sort(
            key=lambda i: (
                i.parsed_version,
                1 if i.source == "managed" else 0,
                i.canonical_path,
            ),
            reverse=True,
        )
        return matched[0]

    def select_for_project(
        self,
        *,
        explicit_python: str | Path | None = None,
        project_dir: Path | None = None,
        fallback_manifest_version: str | None = None,
        default_executable: str | Path | None = None,
        register: bool = True,
    ) -> tuple[PythonInterpreter, str]:
        """Resolve project Python using strict precedence: CLI --python > .python-version > manifest > default."""
        if explicit_python is not None:
            return (
                self.resolve_interpreter_spec(explicit_python, register=register),
                "cli",
            )

        pv_file = find_python_version_file(project_dir)
        if pv_file is not None:
            spec = read_python_version_file(pv_file)
            return (
                self.resolve_interpreter_spec(spec, register=register),
                f".python-version ({pv_file})",
            )

        if fallback_manifest_version:
            return (
                self.resolve_interpreter_spec(
                    fallback_manifest_version, register=register
                ),
                "manifest",
            )

        import sys

        if default_executable is not None:
            return (
                self.inspect_interpreter(
                    default_executable,
                    register=register,
                    source="system",
                    allow_virtualenv=False,
                ),
                "default",
            )

        # Default fallback: if PyShare itself is invoked inside an activated venv,
        # transparently resolve its base Python interpreter rather than failing or registering the venv.
        exe_candidate = Path(sys.executable)
        cfg_path = detect_virtualenv_cfg(exe_candidate)
        if cfg_path is not None or Path(sys.prefix) != Path(sys.base_prefix):
            base_candidates = (
                resolve_virtualenv_base_candidates(cfg_path, exe_name=exe_candidate.name)
                if cfg_path is not None
                else []
            )
            base_exe = getattr(sys, "_base_executable", None)
            if base_exe:
                base_candidates.append(Path(base_exe))
            for cand in base_candidates:
                if cand.exists() and detect_virtualenv_cfg(cand) is None:
                    try:
                        return (
                            self.inspect_interpreter(
                                cand, register=register, source="system", allow_virtualenv=False
                            ),
                            "default",
                        )
                    except (ConfigError, CompatibilityError):
                        continue

        return (
            self.inspect_interpreter(
                sys.executable,
                register=register,
                source="system",
                allow_virtualenv=False,
            ),
            "default",
        )

    def remove_managed_toolchain(self, version_or_path: str) -> PythonInterpreter:
        """Safely remove a PyShare-managed toolchain only when unreferenced by all projects."""
        raw = version_or_path.strip()
        interpreters, _ = self.list_interpreters(refresh=False)
        target: PythonInterpreter | None = None
        for interp in interpreters:
            if raw in (interp.canonical_path, interp.executable_path, interp.version, interp.major_minor):
                if interp.source == "managed":
                    target = interp
                    break
        if target is None:
            raise ConfigError(
                f"No PyShare-managed toolchain matches '{version_or_path}'. "
                "System and external PATH interpreters are never deleted by PyShare."
            )

        canonical_p = Path(target.canonical_path).resolve()
        referencing = []
        for proj in self.db.list_projects():
            try:
                if Path(proj.python_executable).resolve() == canonical_p:
                    referencing.append(proj.name)
            except OSError:
                continue
        if referencing:
            raise CompatibilityError(
                f"Cannot remove managed toolchain Python {target.version} ({canonical_p}): "
                f"still referenced by project(s): {', '.join(sorted(referencing))}."
            )

        toolchains_root = self.config.toolchains_dir.resolve()
        if toolchains_root not in canonical_p.parents:
            raise ConfigError(
                f"Refusing to remove interpreter outside {toolchains_root}: {canonical_p}"
            )

        # Toolchain root directory is <toolchains_dir>/<entry>/...
        rel_parts = canonical_p.relative_to(toolchains_root).parts
        toolchain_root = toolchains_root / rel_parts[0]
        with self.locks.registry_lock(operation="remove_toolchain"):
            self.db.delete_python_interpreter(target.canonical_path)
            shutil.rmtree(toolchain_root, ignore_errors=False)
            fsync_dir(toolchains_root)
        return target
