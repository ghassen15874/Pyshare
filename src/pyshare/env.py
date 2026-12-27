"""Python virtual environment and ABI/platform tag inspection for PyShare."""

from __future__ import annotations

import json
import os
import shutil
import subprocess
import sys
import sysconfig
import venv
from dataclasses import dataclass
from pathlib import Path

from packaging.tags import Tag, parse_tag, sys_tags

from pyshare.exceptions import ConfigError


@dataclass(frozen=True)
class EnvInfo:
    """Metadata describing a project's Python virtual environment."""

    env_path: Path
    python_executable: Path
    python_version: str
    site_packages: Path
    bin_dir: Path
    supported_tags: list[str]


_INSPECT_SNIPPET = """
import json, platform, sys, sysconfig
try:
    from packaging.tags import sys_tags
    tags = [str(t) for t in sys_tags()]
except Exception:
    tags = []
print(json.dumps({
    "version": platform.python_version(),
    "purelib": sysconfig.get_path("purelib"),
    "platlib": sysconfig.get_path("platlib"),
    "scripts": sysconfig.get_path("scripts"),
    "tags": tags,
}))
"""


def get_venv_python(env_path: Path) -> Path:
    """Return the python executable path inside a POSIX venv."""
    candidate = env_path / "bin" / "python"
    if candidate.exists():
        return candidate
    candidate3 = env_path / "bin" / "python3"
    if candidate3.exists():
        return candidate3
    raise ConfigError(f"Virtual environment python executable not found in {env_path}")


def inspect_python_env(env_path: Path) -> EnvInfo:
    """Inspect an existing virtual environment's version, site-packages, and tags."""
    py_exe = get_venv_python(env_path)

    # Fast path when the venv shares the same interpreter major.minor as current process
    res = subprocess.run(
        [str(py_exe), "-c", _INSPECT_SNIPPET],
        capture_output=True,
        text=True,
        check=False,
    )
    if res.returncode != 0:
        raise ConfigError(
            f"Failed to inspect Python environment at {env_path}: {res.stderr.strip()}"
        )
    info = json.loads(res.stdout)
    tags = info["tags"]
    if not tags:
        # Fallback if packaging is not installed inside the isolated venv:
        # if major.minor matches current process, use current sys_tags(); otherwise
        # query via current python's packaging.tags with interpreter/abi info if needed.
        current_ver = f"{sys.version_info.major}.{sys.version_info.minor}"
        target_parts = info["version"].split(".")
        target_ver = ".".join(target_parts[:2])
        if current_ver == target_ver:
            tags = [str(t) for t in sys_tags()]
        else:
            tags = _derive_tags_for_interpreter(py_exe)

    return EnvInfo(
        env_path=env_path,
        python_executable=py_exe,
        python_version=info["version"],
        site_packages=Path(info["purelib"]),
        bin_dir=Path(info["scripts"]),
        supported_tags=tags,
    )


def _derive_tags_for_interpreter(py_exe: Path) -> list[str]:
    """Query interpreter sysconfig values and build PEP 425 tags using current packaging."""
    probe = """
import json, sys, sysconfig
print(json.dumps({
    "major": sys.version_info.major,
    "minor": sys.version_info.minor,
    "abiflags": getattr(sys, "abiflags", ""),
    "ext_suffix": sysconfig.get_config_var("EXT_SUFFIX") or "",
    "soabi": sysconfig.get_config_var("SOABI") or "",
    "impl": sys.implementation.name,
}))
"""
    res = subprocess.run(
        [str(py_exe), "-c", probe], capture_output=True, text=True, check=True
    )
    meta = json.loads(res.stdout)
    from packaging.tags import cpython_tags, generic_tags, compatible_tags

    ver = (meta["major"], meta["minor"])
    abis = [f"cp{meta['major']}{meta['minor']}{meta['abiflags']}"]
    if meta["impl"] == "cpython":
        tags = list(cpython_tags(python_version=ver, abis=abis))
    else:
        tags = list(generic_tags(interpreter=f"{meta['impl']}{meta['major']}{meta['minor']}"))
    tags.extend(compatible_tags(python_version=ver))
    return [str(t) for t in tags]


def create_venv(env_path: Path, base_python: str | Path | None = None) -> EnvInfo:
    """Create a standard Python virtual environment at env_path."""
    if env_path.exists():
        raise ConfigError(f"Environment directory already exists: {env_path}")

    env_path.parent.mkdir(parents=True, exist_ok=True)
    if base_python is None or Path(base_python).resolve() == Path(sys.executable).resolve():
        builder = venv.EnvBuilder(with_pip=False, symlinks=True, clear=False)
        builder.create(env_path)
    else:
        py_path = shutil.which(str(base_python)) or str(base_python)
        if not Path(py_path).exists():
            raise ConfigError(f"Python interpreter not found: {base_python}")
        res = subprocess.run(
            [py_path, "-m", "venv", "--without-pip", str(env_path)],
            capture_output=True,
            text=True,
            check=False,
        )
        if res.returncode != 0:
            raise ConfigError(
                f"Failed to create venv with {py_path}: {res.stderr.strip() or res.stdout.strip()}"
            )

    return inspect_python_env(env_path)


def remove_venv(env_path: Path) -> None:
    """Remove a project's virtual environment directory safely."""
    if env_path.exists():
        shutil.rmtree(env_path)


def parse_tag_list(tag_strings: list[str]) -> list[Tag]:
    """Convert tag strings like 'py3-none-any' into packaging.tags.Tag objects."""
    parsed: list[Tag] = []
    for raw in tag_strings:
        parts = raw.split("-")
        if len(parts) == 3:
            parsed.append(Tag(parts[0], parts[1], parts[2]))
    return parsed


def is_tag_set_compatible(wheel_tags: list[str], env_tags: list[str]) -> int | None:
    """Return the lowest matching index in env_tags if compatible, else None."""
    env_rank = {tag: idx for idx, tag in enumerate(env_tags)}
    best: int | None = None
    for raw in wheel_tags:
        try:
            expanded = [str(t) for t in parse_tag(raw)]
        except Exception:
            expanded = [raw]
        for wtag in expanded:
            idx = env_rank.get(wtag)
            if idx is not None and (best is None or idx < best):
                best = idx
    return best


@dataclass(frozen=True)
class ProbedInterpreter:
    """Validated metadata returned by isolated inspection of a Python executable."""

    requested_path: str
    canonical_path: str
    version: str
    major_minor: str
    implementation: str
    architecture: str
    soabi: str
    platform_tag: str
    supported_tags: list[str]
    base_prefix: str
    prefix: str = ""

    @property
    def is_virtualenv(self) -> bool:
        return bool(
            self.prefix
            and self.base_prefix
            and Path(self.prefix) != Path(self.base_prefix)
        )


def detect_virtualenv_cfg(python_exe: str | Path) -> Path | None:
    """Return pyvenv.cfg path if python_exe sits inside a virtual environment, else None."""
    raw_path = Path(str(python_exe)).expanduser()
    candidates: list[Path] = []
    for base in (raw_path,):
        candidates.extend([base.parent / "pyvenv.cfg", base.parent.parent / "pyvenv.cfg"])
    try:
        resolved = raw_path.resolve()
        candidates.extend([resolved.parent / "pyvenv.cfg", resolved.parent.parent / "pyvenv.cfg"])
    except OSError:
        pass

    seen: set[Path] = set()
    for cfg in candidates:
        if cfg in seen:
            continue
        seen.add(cfg)
        if cfg.is_file():
            return cfg
    return None


def read_pyvenv_cfg(cfg_path: Path) -> dict[str, str]:
    """Parse key = value directives from a pyvenv.cfg file safely."""
    parsed: dict[str, str] = {}
    try:
        for line in cfg_path.read_text(encoding="utf-8", errors="ignore").splitlines():
            stripped = line.strip()
            if not stripped or stripped.startswith("#") or "=" not in stripped:
                continue
            key, val = stripped.split("=", 1)
            parsed[key.strip().lower()] = val.strip()
    except OSError:
        pass
    return parsed


def resolve_virtualenv_base_candidates(
    cfg_path: Path, exe_name: str = "python3"
) -> list[Path]:
    """Return candidate base interpreter paths referenced by a pyvenv.cfg file."""
    meta = read_pyvenv_cfg(cfg_path)
    candidates: list[Path] = []
    exe_val = meta.get("executable")
    if exe_val:
        candidates.append(Path(exe_val).expanduser())
    home_val = meta.get("home")
    if home_val:
        home_dir = Path(home_val).expanduser()
        if home_dir.is_dir():
            for name in (exe_name, "python3", "python"):
                p = home_dir / name
                if p.exists():
                    candidates.append(p)
    unique: list[Path] = []
    seen: set[Path] = set()
    for cand in candidates:
        if cand not in seen and detect_virtualenv_cfg(cand) is None:
            seen.add(cand)
            unique.append(cand)
    return unique


_PROBE_INTERPRETER_SNIPPET = """
import json, os, platform, sys, sysconfig
try:
    from packaging.tags import sys_tags
    tags = [str(t) for t in sys_tags()]
except Exception:
    tags = []
print(json.dumps({
    "canonical": os.path.realpath(sys.executable),
    "version": platform.python_version(),
    "major": sys.version_info.major,
    "minor": sys.version_info.minor,
    "implementation": sys.implementation.name,
    "architecture": platform.machine() or "",
    "soabi": sysconfig.get_config_var("SOABI") or "",
    "platform_tag": sysconfig.get_platform() or "",
    "prefix": sys.prefix or "",
    "base_prefix": sys.base_prefix or sys.prefix,
    "tags": tags,
}))
"""


def probe_interpreter(python_exe: str | Path, *, timeout: int = 10) -> ProbedInterpreter:
    """Validate and inspect a Python executable in isolated mode (`-I`) without mutating environments."""
    raw = str(python_exe)
    p = Path(raw).expanduser()
    if not p.exists():
        raise ConfigError(f"Python executable does not exist: {python_exe}")
    if p.is_dir():
        raise ConfigError(f"Expected a Python executable file, got directory: {python_exe}")
    if not os.access(p, os.X_OK):
        raise ConfigError(f"Python path is not executable: {python_exe}")

    resolved_input = p.resolve()
    try:
        res = subprocess.run(
            [str(resolved_input), "-I", "-c", _PROBE_INTERPRETER_SNIPPET],
            capture_output=True,
            text=True,
            timeout=timeout,
            check=False,
        )
    except OSError as exc:
        raise ConfigError(f"Failed executing Python candidate '{python_exe}': {exc}") from exc
    except subprocess.TimeoutExpired as exc:
        raise ConfigError(f"Timed out inspecting Python candidate '{python_exe}'") from exc

    if res.returncode != 0 or not res.stdout.strip():
        raise ConfigError(
            f"Invalid Python interpreter '{python_exe}': "
            f"{res.stderr.strip() or res.stdout.strip() or f'exit {res.returncode}'}"
        )
    try:
        data = json.loads(res.stdout.splitlines()[-1])
    except Exception as exc:
        raise ConfigError(
            f"Python candidate '{python_exe}' returned malformed inspection output: {exc}"
        ) from exc

    version = str(data.get("version") or "").strip()
    major = int(data.get("major") or 0)
    minor = int(data.get("minor") or 0)
    if major < 3 or not version:
        raise ConfigError(
            f"Unsupported Python interpreter version '{version}' at '{python_exe}'; Python >= 3.10 required."
        )

    canonical = str(Path(data.get("canonical") or resolved_input).resolve())
    tags = list(data.get("tags") or [])
    if not tags:
        tags = _derive_tags_for_interpreter(Path(canonical))

    return ProbedInterpreter(
        requested_path=str(p),
        canonical_path=canonical,
        version=version,
        major_minor=f"{major}.{minor}",
        implementation=str(data.get("implementation") or "cpython"),
        architecture=str(data.get("architecture") or ""),
        soabi=str(data.get("soabi") or ""),
        platform_tag=str(data.get("platform_tag") or ""),
        supported_tags=tags,
        base_prefix=str(data.get("base_prefix") or ""),
        prefix=str(data.get("prefix") or data.get("base_prefix") or ""),
    )
