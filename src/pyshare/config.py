"""Configuration and directory layout management for PyShare."""

from __future__ import annotations

import os
import stat
from dataclasses import dataclass
from pathlib import Path

from pyshare.exceptions import ConfigError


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
    def tmp_dir(self) -> Path:
        return self.cache_dir / "tmp"

    def ensure_dirs(self) -> None:
        """Create the ~/.pyshare directory hierarchy safely and harden private dirs to 0700."""
        if os.path.islink(self.home):
            raise ConfigError(
                f"Unsafe PyShare directory 'home': symbolic link is not allowed."
            )
        self.home.mkdir(parents=True, exist_ok=True)
        for directory in (
            self.store_dir,
            self.environments_dir,
            self.registry_dir,
            self.cache_dir,
        ):
            if os.path.islink(directory):
                raise ConfigError(
                    f"Unsafe PyShare directory '{directory.name}': symbolic link is not allowed."
                )
            directory.mkdir(parents=True, exist_ok=True)

        self._ensure_private_dir_safe("registry", "locks", "locks_dir")
        self._ensure_private_dir_safe("registry", "journal", "journal_dir")
        self._ensure_private_dir_safe("cache", "tmp", "tmp_dir")

    def _ensure_private_dir_safe(self, parent_name: str, leaf_name: str, label: str) -> None:
        """Create and 0o700-harden a private subdir using O_NOFOLLOW descriptors without following symlinks."""
        dir_flags = os.O_RDONLY | getattr(os, "O_DIRECTORY", 0) | getattr(os, "O_NOFOLLOW", 0)
        euid = os.geteuid()

        try:
            home_fd = os.open(self.home, dir_flags)
        except OSError as exc:
            raise ConfigError(
                f"Unsafe PyShare directory 'home': failed non-symlink open ({exc.strerror or exc})."
            ) from exc

        try:
            hst = os.fstat(home_fd)
            if euid != 0 and hst.st_uid != euid:
                raise ConfigError(
                    f"Unsafe PyShare directory 'home': unexpected owner uid={hst.st_uid}."
                )

            try:
                os.mkdir(parent_name, 0o755, dir_fd=home_fd)
            except FileExistsError:
                pass
            pst = os.lstat(parent_name, dir_fd=home_fd)
            if stat.S_ISLNK(pst.st_mode) or not stat.S_ISDIR(pst.st_mode):
                raise ConfigError(
                    f"Unsafe PyShare parent directory for '{label}': symbolic link or non-directory rejected."
                )

            try:
                parent_fd = os.open(parent_name, dir_flags, dir_fd=home_fd)
            except OSError as exc:
                raise ConfigError(
                    f"Unsafe PyShare parent directory for '{label}': {exc.strerror or exc}."
                ) from exc

            try:
                p_fst = os.fstat(parent_fd)
                if euid != 0 and p_fst.st_uid != euid:
                    raise ConfigError(
                        f"Unsafe PyShare parent directory for '{label}': unexpected owner uid={p_fst.st_uid}."
                    )

                try:
                    os.mkdir(leaf_name, 0o700, dir_fd=parent_fd)
                except FileExistsError:
                    pass

                lst = os.lstat(leaf_name, dir_fd=parent_fd)
                if stat.S_ISLNK(lst.st_mode):
                    raise ConfigError(
                        f"Unsafe private directory '{label}': path is a symbolic link."
                    )
                if not stat.S_ISDIR(lst.st_mode):
                    raise ConfigError(
                        f"Unsafe private directory '{label}': path is not a directory."
                    )

                try:
                    leaf_fd = os.open(leaf_name, dir_flags, dir_fd=parent_fd)
                except OSError as exc:
                    raise ConfigError(
                        f"Unsafe private directory '{label}': symlink or non-directory rejected ({exc.strerror or exc})."
                    ) from exc

                try:
                    fst = os.fstat(leaf_fd)
                    if euid != 0 and fst.st_uid != euid:
                        raise ConfigError(
                            f"Unsafe private directory '{label}': unexpected owner uid={fst.st_uid}."
                        )
                    if stat.S_IMODE(fst.st_mode) != 0o700:
                        os.fchmod(leaf_fd, 0o700)
                finally:
                    os.close(leaf_fd)
            finally:
                os.close(parent_fd)
        finally:
            os.close(home_fd)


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
