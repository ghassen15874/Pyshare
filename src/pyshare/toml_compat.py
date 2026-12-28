"""Centralized TOML compatibility abstraction (stdlib tomllib on 3.11+, tomli>=2 on 3.10)."""

from __future__ import annotations

import importlib
import sys
from pathlib import Path
from typing import Any, Callable

from pyshare.exceptions import ConfigError


def select_toml_backend(
    version_info: tuple[int, ...] | None = None,
    importer: Callable[[str], Any] = importlib.import_module,
) -> tuple[str, Any]:
    """Select the appropriate TOML parser module for the active Python version."""
    ver = version_info if version_info is not None else sys.version_info
    if tuple(ver[:2]) >= (3, 11):
        try:
            return "tomllib", importer("tomllib")
        except ImportError as exc:
            raise ConfigError(
                "Python stdlib module 'tomllib' could not be imported."
            ) from exc

    try:
        return "tomli", importer("tomli")
    except ImportError as exc:
        raise ConfigError(
            "Python 3.10 requires 'tomli>=2.0' to parse pyproject.toml files."
        ) from exc


TOML_BACKEND_NAME, _TOML_MODULE = select_toml_backend()


def loads_toml(
    raw_text: str,
    *,
    source: str | Path = "<toml>",
    backend_module: Any | None = None,
) -> dict[str, Any]:
    """Parse TOML text into a dictionary using the centralized compatibility layer."""
    mod = backend_module if backend_module is not None else _TOML_MODULE
    try:
        data = mod.loads(raw_text)
    except Exception as exc:
        raise ConfigError(f"Invalid TOML in {source}: {exc}") from exc
    if not isinstance(data, dict):
        raise ConfigError(f"TOML root in {source} must be a table.")
    return data


def load_toml_file(
    path: Path,
    *,
    backend_module: Any | None = None,
) -> dict[str, Any]:
    """Read and parse a UTF-8 TOML file cleanly into a dictionary."""
    if not path.is_file():
        raise ConfigError(f"TOML file not found: {path}")
    mod = backend_module if backend_module is not None else _TOML_MODULE
    try:
        with path.open("rb") as fh:
            data = mod.load(fh)
    except UnicodeDecodeError as exc:
        raise ConfigError(f"TOML file {path} is not valid UTF-8: {exc}") from exc
    except OSError as exc:
        raise ConfigError(f"Failed reading TOML file {path}: {exc}") from exc
    except Exception as exc:
        raise ConfigError(f"Invalid TOML in {path}: {exc}") from exc
    if not isinstance(data, dict):
        raise ConfigError(f"TOML root in {path} must be a table.")
    return data
