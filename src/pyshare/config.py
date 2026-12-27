"""Configuration and directory layout management for PyShare."""

from __future__ import annotations

import os
from dataclasses import dataclass
from pathlib import Path


DEFAULT_HOME = Path("~/.pyshare")
MANIFEST_FILENAME = "pyshare.json"
LOCKFILE_FILENAME = "pyshare.lock"
STORE_META_FILENAME = ".pyshare-meta.json"
PYTHON_VERSION_FILENAME = ".python-version"


@dataclass(frozen=True)
class PyShareConfig:
    """Resolved filesystem paths for a PyShare instance."""

    home: Path

    @property
    def store_dir(self) -> Path:
        return self.home / "store"

    @property
    def environments_dir(self) -> Path:
        return self.home / "environments"

    @property
    def toolchains_dir(self) -> Path:
        return self.home / "toolchains"

    @property
    def registry_dir(self) -> Path:
        return self.home / "registry"

    @property
    def locks_dir(self) -> Path:
        return self.registry_dir / "locks"

    @property
    def journal_dir(self) -> Path:
        return self.registry_dir / "journal"

    @property
    def db_path(self) -> Path:
        return self.registry_dir / "pyshare.db"

    @property
    def projects_json_path(self) -> Path:
        return self.registry_dir / "projects.json"

    @property
    def cache_dir(self) -> Path:
        return self.home / "cache"

    @property
    def wheel_cache_dir(self) -> Path:
        return self.cache_dir / "wheels"

    @property
    def tmp_dir(self) -> Path:
        return self.cache_dir / "tmp"

    def ensure_dirs(self) -> None:
        """Create the ~/.pyshare directory hierarchy if it does not exist."""
        for directory in (
            self.home,
            self.store_dir,
            self.environments_dir,
            self.registry_dir,
            self.locks_dir,
            self.journal_dir,
            self.cache_dir,
            self.wheel_cache_dir,
            self.tmp_dir,
        ):
            directory.mkdir(parents=True, exist_ok=True)
        for private_dir in (self.locks_dir, self.journal_dir):
            try:
                os.chmod(private_dir, 0o700)
            except OSError:
                pass


def get_config(home: str | Path | None = None) -> PyShareConfig:
    """Return a PyShareConfig using explicit home, PYSHARE_HOME, or ~/.pyshare."""
    if home is not None:
        resolved = Path(home).expanduser().resolve()
    else:
        env_home = os.environ.get("PYSHARE_HOME")
        if env_home:
            resolved = Path(env_home).expanduser().resolve()
        else:
            resolved = DEFAULT_HOME.expanduser().resolve()
    return PyShareConfig(home=resolved)
