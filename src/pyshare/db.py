"""SQLite registry and projects.json snapshot management for PyShare."""

from __future__ import annotations

import json
import os
import sqlite3
import tempfile
from contextlib import contextmanager
from dataclasses import dataclass
from datetime import datetime, timezone
from pathlib import Path
from typing import Iterator

from pyshare.config import PyShareConfig
from pyshare.exceptions import ProjectExistsError, ProjectNotFoundError, StoreError
from pyshare.locks import LockManager


def utc_now_iso() -> str:
    """Return current UTC timestamp in ISO-8601 format."""
    return datetime.now(timezone.utc).strftime("%Y-%m-%dT%H:%M:%SZ")


@dataclass(frozen=True)
class ProjectRecord:
    id: int
    name: str
    project_dir: str
    env_path: str
    python_version: str
    python_executable: str
    abi_tags: list[str]
    created_at: str
    updated_at: str


@dataclass(frozen=True)
class StorePackageRecord:
    id: int
    name: str
    version: str
    tag_key: str
    wheel_tags: list[str]
    wheel_filename: str
    wheel_sha256: str
    store_path: str
    is_purelib: bool
    total_bytes: int
    disk_bytes: int
    file_count: int
    installed_at: str


@dataclass(frozen=True)
class ProjectPackageRecord:
    id: int
    project_id: int
    store_package_id: int
    is_direct: bool
    requested_spec: str | None
    linked_paths: list[str]
    installed_at: str
    store_package: StorePackageRecord
    storage_mode: str = "shared"


@dataclass(frozen=True)
class InterpreterRecord:
    id: int
    canonical_path: str
    executable_path: str
    version: str
    major_minor: str
    implementation: str
    architecture: str
    soabi: str
    platform_tag: str
    abi_tags: list[str]
    source: str
    file_size: int
    file_mtime_ns: int
    discovered_at: str
    verified_at: str


SCHEMA_SQL = """
CREATE TABLE IF NOT EXISTS projects (
    id INTEGER PRIMARY KEY AUTOINCREMENT,
    name TEXT UNIQUE NOT NULL,
    project_dir TEXT NOT NULL,
    env_path TEXT NOT NULL,
    python_version TEXT NOT NULL,
    python_executable TEXT NOT NULL,
    abi_tags_json TEXT NOT NULL,
    created_at TEXT NOT NULL,
    updated_at TEXT NOT NULL
);

CREATE TABLE IF NOT EXISTS store_packages (
    id INTEGER PRIMARY KEY AUTOINCREMENT,
    name TEXT NOT NULL,
    version TEXT NOT NULL,
    tag_key TEXT NOT NULL,
    wheel_tags_json TEXT NOT NULL,
    wheel_filename TEXT NOT NULL,
    wheel_sha256 TEXT NOT NULL,
    store_path TEXT NOT NULL UNIQUE,
    is_purelib INTEGER NOT NULL,
    total_bytes INTEGER NOT NULL,
    disk_bytes INTEGER NOT NULL,
    file_count INTEGER NOT NULL,
    installed_at TEXT NOT NULL,
    UNIQUE(name, version, tag_key)
);

CREATE TABLE IF NOT EXISTS project_packages (
    id INTEGER PRIMARY KEY AUTOINCREMENT,
    project_id INTEGER NOT NULL REFERENCES projects(id) ON DELETE CASCADE,
    store_package_id INTEGER NOT NULL REFERENCES store_packages(id) ON DELETE RESTRICT,
    is_direct INTEGER NOT NULL DEFAULT 0,
    requested_spec TEXT,
    linked_paths_json TEXT NOT NULL,
    installed_at TEXT NOT NULL,
    storage_mode TEXT NOT NULL DEFAULT 'shared',
    UNIQUE(project_id, store_package_id)
);

CREATE INDEX IF NOT EXISTS idx_store_name_ver ON store_packages(name, version);
CREATE INDEX IF NOT EXISTS idx_proj_pkg_project ON project_packages(project_id);
CREATE INDEX IF NOT EXISTS idx_proj_pkg_store ON project_packages(store_package_id);

CREATE TABLE IF NOT EXISTS python_interpreters (
    id INTEGER PRIMARY KEY AUTOINCREMENT,
    canonical_path TEXT UNIQUE NOT NULL,
    executable_path TEXT NOT NULL,
    version TEXT NOT NULL,
    major_minor TEXT NOT NULL,
    implementation TEXT NOT NULL,
    architecture TEXT NOT NULL,
    soabi TEXT NOT NULL,
    platform_tag TEXT NOT NULL,
    abi_tags_json TEXT NOT NULL,
    source TEXT NOT NULL DEFAULT 'discovered',
    file_size INTEGER NOT NULL,
    file_mtime_ns INTEGER NOT NULL,
    discovered_at TEXT NOT NULL,
    verified_at TEXT NOT NULL
);

CREATE INDEX IF NOT EXISTS idx_python_interp_ver ON python_interpreters(major_minor, version);

CREATE TABLE IF NOT EXISTS transaction_commits (
    tx_id TEXT PRIMARY KEY,
    kind TEXT NOT NULL,
    project_id INTEGER NOT NULL,
    committed_at TEXT NOT NULL
);
"""


class RegistryDB:
    """Manages SQLite state and projects.json snapshot."""

    def __init__(self, config: PyShareConfig) -> None:
        self.config = config
        self.config.ensure_dirs()
        self._locks = LockManager(config)
        self._init_schema()

    def _connect(self) -> sqlite3.Connection:
        conn = sqlite3.connect(
            self.config.db_path,
            timeout=30.0,
            isolation_level=None,
        )
        conn.row_factory = sqlite3.Row
        conn.execute("PRAGMA foreign_keys = ON")
        conn.execute("PRAGMA busy_timeout = 30000")
        conn.execute("PRAGMA synchronous = FULL")
        return conn

    def _init_schema(self) -> None:
        is_new = not self.config.db_path.exists()
        with self._locks.registry_lock(operation="init_schema"):
            conn = self._connect()
            try:
                try:
                    conn.execute("PRAGMA journal_mode = WAL")
                except sqlite3.Error:
                    pass
                conn.executescript(SCHEMA_SQL)
                cols = {
                    row["name"]
                    for row in conn.execute("PRAGMA table_info(project_packages)").fetchall()
                }
                if "storage_mode" not in cols:
                    conn.execute(
                        "ALTER TABLE project_packages ADD COLUMN storage_mode TEXT NOT NULL DEFAULT 'shared'"
                    )
            finally:
                conn.close()
            if is_new and self.config.db_path.exists():
                try:
                    os.chmod(self.config.db_path, 0o600)
                except OSError:
                    pass
            if not self.config.projects_json_path.exists():
                self._sync_projects_json_unlocked()

    def checkpoint(self) -> None:
        """Checkpoint SQLite WAL cleanly into the main database file."""
        with self._locks.registry_lock(operation="wal_checkpoint"):
            conn = self._connect()
            try:
                conn.execute("PRAGMA wal_checkpoint(TRUNCATE)")
            except sqlite3.Error:
                pass
            finally:
                conn.close()

    @contextmanager
    def transaction(self) -> Iterator[sqlite3.Connection]:
        """Run a process-locked SQLite IMMEDIATE transaction and sync projects.json."""
        with self._locks.registry_lock(operation="db_tx"):
            conn = self._connect()
            try:
                conn.execute("BEGIN IMMEDIATE")
                yield conn
                conn.execute("COMMIT")
            except Exception:
                try:
                    conn.execute("ROLLBACK")
                except sqlite3.Error:
                    pass
                raise
            finally:
                conn.close()
            self._sync_projects_json_unlocked()

    @staticmethod
    def _row_to_project(row: sqlite3.Row) -> ProjectRecord:
        return ProjectRecord(
            id=row["id"],
            name=row["name"],
            project_dir=row["project_dir"],
            env_path=row["env_path"],
            python_version=row["python_version"],
            python_executable=row["python_executable"],
            abi_tags=json.loads(row["abi_tags_json"]),
            created_at=row["created_at"],
            updated_at=row["updated_at"],
        )

    @staticmethod
    def _row_to_store_pkg(row: sqlite3.Row) -> StorePackageRecord:
        return StorePackageRecord(
            id=row["id"],
            name=row["name"],
            version=row["version"],
            tag_key=row["tag_key"],
            wheel_tags=json.loads(row["wheel_tags_json"]),
            wheel_filename=row["wheel_filename"],
            wheel_sha256=row["wheel_sha256"],
            store_path=row["store_path"],
            is_purelib=bool(row["is_purelib"]),
            total_bytes=row["total_bytes"],
            disk_bytes=row["disk_bytes"],
            file_count=row["file_count"],
            installed_at=row["installed_at"],
        )

    @staticmethod
    def _row_to_interpreter(row: sqlite3.Row) -> InterpreterRecord:
        return InterpreterRecord(
            id=row["id"],
            canonical_path=row["canonical_path"],
            executable_path=row["executable_path"],
            version=row["version"],
            major_minor=row["major_minor"],
            implementation=row["implementation"],
            architecture=row["architecture"],
            soabi=row["soabi"],
            platform_tag=row["platform_tag"],
            abi_tags=json.loads(row["abi_tags_json"]),
            source=row["source"],
            file_size=int(row["file_size"]),
            file_mtime_ns=int(row["file_mtime_ns"]),
            discovered_at=row["discovered_at"],
            verified_at=row["verified_at"],
        )

    # --- Project CRUD ---

    def create_project(
        self,
        name: str,
        project_dir: Path,
        env_path: Path,
        python_version: str,
        python_executable: str,
        abi_tags: list[str],
    ) -> ProjectRecord:
        now = utc_now_iso()
        with self.transaction() as conn:
            existing = conn.execute(
                "SELECT id FROM projects WHERE name = ?", (name,)
            ).fetchone()
            if existing is not None:
                raise ProjectExistsError(f"Project '{name}' already exists in registry.")
            cur = conn.execute(
                """
                INSERT INTO projects (
                    name, project_dir, env_path, python_version,
                    python_executable, abi_tags_json, created_at, updated_at
                ) VALUES (?, ?, ?, ?, ?, ?, ?, ?)
                """,
                (
                    name,
                    str(project_dir),
                    str(env_path),
                    python_version,
                    python_executable,
                    json.dumps(abi_tags),
                    now,
                    now,
                ),
            )
            project_id = cur.lastrowid
            row = conn.execute("SELECT * FROM projects WHERE id = ?", (project_id,)).fetchone()
            assert row is not None
            return self._row_to_project(row)

    def get_project(self, name: str) -> ProjectRecord:
        with self._connect() as conn:
            row = conn.execute("SELECT * FROM projects WHERE name = ?", (name,)).fetchone()
            if row is None:
                raise ProjectNotFoundError(f"Project '{name}' is not registered.")
            return self._row_to_project(row)

    def get_project_by_dir(self, project_dir: Path) -> ProjectRecord | None:
        resolved = str(project_dir.resolve())
        with self._connect() as conn:
            row = conn.execute(
                "SELECT * FROM projects WHERE project_dir = ?", (resolved,)
            ).fetchone()
            return self._row_to_project(row) if row is not None else None

    def list_projects(self) -> list[ProjectRecord]:
        with self._connect() as conn:
            rows = conn.execute("SELECT * FROM projects ORDER BY name").fetchall()
            return [self._row_to_project(r) for r in rows]

    def delete_project(self, name: str) -> ProjectRecord:
        with self.transaction() as conn:
            row = conn.execute("SELECT * FROM projects WHERE name = ?", (name,)).fetchone()
            if row is None:
                raise ProjectNotFoundError(f"Project '{name}' is not registered.")
            project = self._row_to_project(row)
            conn.execute("DELETE FROM projects WHERE id = ?", (project.id,))
            return project

    def touch_project(self, project_id: int) -> None:
        with self.transaction() as conn:
            conn.execute(
                "UPDATE projects SET updated_at = ? WHERE id = ?",
                (utc_now_iso(), project_id),
            )

    def update_project_dir(self, project_id: int, new_project_dir: Path) -> ProjectRecord:
        """Update registered project_dir atomically and return the updated record."""
        resolved = str(new_project_dir.resolve())
        now = utc_now_iso()
        with self.transaction() as conn:
            conn.execute(
                "UPDATE projects SET project_dir = ?, updated_at = ? WHERE id = ?",
                (resolved, now, project_id),
            )
            row = conn.execute(
                "SELECT * FROM projects WHERE id = ?", (project_id,)
            ).fetchone()
            if row is None:
                raise ProjectNotFoundError(f"Project id={project_id} is not registered.")
            return self._row_to_project(row)

    def _write_project_packages_unlocked(
        self,
        conn: sqlite3.Connection,
        project_id: int,
        links: list[
            tuple[int, bool, str | None, list[str]]
            | tuple[int, bool, str | None, list[str], str]
        ],
        now: str,
    ) -> None:
        conn.execute("DELETE FROM project_packages WHERE project_id = ?", (project_id,))
        for item in links:
            if len(item) == 5:
                store_pkg_id, is_direct, requested_spec, linked_paths, storage_mode = item
            else:
                store_pkg_id, is_direct, requested_spec, linked_paths = item
                storage_mode = "shared"
            conn.execute(
                """
                INSERT INTO project_packages (
                    project_id, store_package_id, is_direct,
                    requested_spec, linked_paths_json, installed_at, storage_mode
                ) VALUES (?, ?, ?, ?, ?, ?, ?)
                """,
                (
                    project_id,
                    store_pkg_id,
                    1 if is_direct else 0,
                    requested_spec,
                    json.dumps(linked_paths),
                    now,
                    storage_mode,
                ),
            )

    def has_committed_transaction(self, tx_id: str) -> bool:
        """Return True when a durable transaction commit marker exists in SQLite."""
        with self._connect() as conn:
            row = conn.execute(
                "SELECT 1 FROM transaction_commits WHERE tx_id = ?",
                (tx_id,),
            ).fetchone()
            return row is not None

    def apply_python_switch_atomic(
        self,
        *,
        project_id: int,
        tx_id: str,
        links: list[
            tuple[int, bool, str | None, list[str]]
            | tuple[int, bool, str | None, list[str], str]
        ],
        python_version: str,
        python_executable: str,
        abi_tags: list[str],
    ) -> ProjectRecord:
        """Atomically commit package links, project interpreter metadata, and switch tx_id in one SQLite transaction."""
        now = utc_now_iso()
        with self.transaction() as conn:
            self._write_project_packages_unlocked(conn, project_id, links, now)
            conn.execute(
                """
                UPDATE projects
                SET python_version = ?, python_executable = ?, abi_tags_json = ?, updated_at = ?
                WHERE id = ?
                """,
                (python_version, python_executable, json.dumps(abi_tags), now, project_id),
            )
            row = conn.execute(
                "SELECT * FROM projects WHERE id = ?",
                (project_id,),
            ).fetchone()
            if row is None:
                raise ProjectNotFoundError(f"Project id={project_id} is not registered.")
            conn.execute(
                """
                INSERT OR IGNORE INTO transaction_commits (tx_id, kind, project_id, committed_at)
                VALUES (?, 'python_switch', ?, ?)
                """,
                (tx_id, project_id, now),
            )
            return self._row_to_project(row)

    def update_project_python(
        self,
        project_id: int,
        *,
        python_version: str,
        python_executable: str,
        abi_tags: list[str],
    ) -> ProjectRecord:
        """Update a project's registered Python interpreter metadata atomically."""
        now = utc_now_iso()
        with self.transaction() as conn:
            conn.execute(
                """
                UPDATE projects
                SET python_version = ?, python_executable = ?, abi_tags_json = ?, updated_at = ?
                WHERE id = ?
                """,
                (python_version, python_executable, json.dumps(abi_tags), now, project_id),
            )
            row = conn.execute(
                "SELECT * FROM projects WHERE id = ?", (project_id,)
            ).fetchone()
            if row is None:
                raise ProjectNotFoundError(f"Project id={project_id} is not registered.")
            return self._row_to_project(row)

    # --- Python Interpreter Registry ---

    def upsert_python_interpreter(
        self,
        *,
        canonical_path: str,
        executable_path: str,
        version: str,
        major_minor: str,
        implementation: str,
        architecture: str,
        soabi: str,
        platform_tag: str,
        abi_tags: list[str],
        source: str,
        file_size: int,
        file_mtime_ns: int,
    ) -> InterpreterRecord:
        now = utc_now_iso()
        with self.transaction() as conn:
            existing = conn.execute(
                "SELECT * FROM python_interpreters WHERE canonical_path = ?",
                (canonical_path,),
            ).fetchone()
            if existing is None:
                cur = conn.execute(
                    """
                    INSERT INTO python_interpreters (
                        canonical_path, executable_path, version, major_minor,
                        implementation, architecture, soabi, platform_tag,
                        abi_tags_json, source, file_size, file_mtime_ns,
                        discovered_at, verified_at
                    ) VALUES (?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?)
                    """,
                    (
                        canonical_path,
                        executable_path,
                        version,
                        major_minor,
                        implementation,
                        architecture,
                        soabi,
                        platform_tag,
                        json.dumps(abi_tags),
                        source,
                        file_size,
                        file_mtime_ns,
                        now,
                        now,
                    ),
                )
                row = conn.execute(
                    "SELECT * FROM python_interpreters WHERE id = ?", (cur.lastrowid,)
                ).fetchone()
            else:
                kept_source = "managed" if existing["source"] == "managed" else source
                conn.execute(
                    """
                    UPDATE python_interpreters
                    SET executable_path = ?, version = ?, major_minor = ?,
                        implementation = ?, architecture = ?, soabi = ?, platform_tag = ?,
                        abi_tags_json = ?, source = ?, file_size = ?, file_mtime_ns = ?,
                        verified_at = ?
                    WHERE id = ?
                    """,
                    (
                        executable_path,
                        version,
                        major_minor,
                        implementation,
                        architecture,
                        soabi,
                        platform_tag,
                        json.dumps(abi_tags),
                        kept_source,
                        file_size,
                        file_mtime_ns,
                        now,
                        existing["id"],
                    ),
                )
                row = conn.execute(
                    "SELECT * FROM python_interpreters WHERE id = ?", (existing["id"],)
                ).fetchone()
            assert row is not None
            return self._row_to_interpreter(row)

    def get_python_interpreter(self, canonical_path: str) -> InterpreterRecord | None:
        with self._connect() as conn:
            row = conn.execute(
                "SELECT * FROM python_interpreters WHERE canonical_path = ?",
                (canonical_path,),
            ).fetchone()
            return self._row_to_interpreter(row) if row is not None else None

    def list_python_interpreters(self) -> list[InterpreterRecord]:
        with self._connect() as conn:
            rows = conn.execute(
                "SELECT * FROM python_interpreters ORDER BY major_minor DESC, version DESC, canonical_path"
            ).fetchall()
            return [self._row_to_interpreter(r) for r in rows]

    def delete_python_interpreter(self, canonical_path: str) -> bool:
        with self.transaction() as conn:
            cur = conn.execute(
                "DELETE FROM python_interpreters WHERE canonical_path = ?",
                (canonical_path,),
            )
            return cur.rowcount > 0

    # --- Store Package CRUD ---

    def upsert_store_package(
        self,
        *,
        name: str,
        version: str,
        tag_key: str,
        wheel_tags: list[str],
        wheel_filename: str,
        wheel_sha256: str,
        store_path: Path,
        is_purelib: bool,
        total_bytes: int,
        disk_bytes: int,
        file_count: int,
    ) -> StorePackageRecord:
        now = utc_now_iso()
        with self.transaction() as conn:
            existing = conn.execute(
                "SELECT * FROM store_packages WHERE name = ? AND version = ? AND tag_key = ?",
                (name, version, tag_key),
            ).fetchone()
            if existing is not None:
                return self._row_to_store_pkg(existing)
            cur = conn.execute(
                """
                INSERT INTO store_packages (
                    name, version, tag_key, wheel_tags_json, wheel_filename,
                    wheel_sha256, store_path, is_purelib, total_bytes,
                    disk_bytes, file_count, installed_at
                ) VALUES (?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?)
                """,
                (
                    name,
                    version,
                    tag_key,
                    json.dumps(wheel_tags),
                    wheel_filename,
                    wheel_sha256,
                    str(store_path),
                    1 if is_purelib else 0,
                    total_bytes,
                    disk_bytes,
                    file_count,
                    now,
                ),
            )
            row = conn.execute(
                "SELECT * FROM store_packages WHERE id = ?", (cur.lastrowid,)
            ).fetchone()
            assert row is not None
            return self._row_to_store_pkg(row)

    def get_store_package(
        self, name: str, version: str, tag_key: str
    ) -> StorePackageRecord | None:
        with self._connect() as conn:
            row = conn.execute(
                "SELECT * FROM store_packages WHERE name = ? AND version = ? AND tag_key = ?",
                (name, version, tag_key),
            ).fetchone()
            return self._row_to_store_pkg(row) if row is not None else None

    def find_store_candidates(
        self, name: str, version: str | None = None
    ) -> list[StorePackageRecord]:
        with self._connect() as conn:
            if version is None:
                rows = conn.execute(
                    "SELECT * FROM store_packages WHERE name = ?",
                    (name,),
                ).fetchall()
            else:
                rows = conn.execute(
                    "SELECT * FROM store_packages WHERE name = ? AND version = ?",
                    (name, version),
                ).fetchall()
            return [self._row_to_store_pkg(r) for r in rows]

    def list_store_packages(self) -> list[StorePackageRecord]:
        with self._connect() as conn:
            rows = conn.execute(
                "SELECT * FROM store_packages ORDER BY name, version, tag_key"
            ).fetchall()
            return [self._row_to_store_pkg(r) for r in rows]

    def get_store_ref_counts(self) -> dict[int, int]:
        with self._connect() as conn:
            rows = conn.execute(
                """
                SELECT sp.id, COUNT(pp.id) AS ref_count
                FROM store_packages sp
                LEFT JOIN project_packages pp ON pp.store_package_id = sp.id
                GROUP BY sp.id
                """
            ).fetchall()
            return {row["id"]: int(row["ref_count"]) for row in rows}

    def get_store_dependents(self, store_package_id: int) -> list[str]:
        with self._connect() as conn:
            rows = conn.execute(
                """
                SELECT p.name
                FROM projects p
                JOIN project_packages pp ON pp.project_id = p.id
                WHERE pp.store_package_id = ?
                ORDER BY p.name
                """,
                (store_package_id,),
            ).fetchall()
            return [row["name"] for row in rows]

    def get_all_store_dependents(self) -> dict[int, list[str]]:
        """Fetch dependents for every store package in a single SQL query."""
        with self._connect() as conn:
            rows = conn.execute(
                """
                SELECT pp.store_package_id, p.name
                FROM project_packages pp
                JOIN projects p ON p.id = pp.project_id
                ORDER BY pp.store_package_id, p.name
                """
            ).fetchall()
        result: dict[int, list[str]] = {}
        for row in rows:
            result.setdefault(int(row["store_package_id"]), []).append(row["name"])
        return result

    def list_unused_store_packages(self) -> list[StorePackageRecord]:
        with self._connect() as conn:
            rows = conn.execute(
                """
                SELECT sp.*
                FROM store_packages sp
                LEFT JOIN project_packages pp ON pp.store_package_id = sp.id
                WHERE pp.id IS NULL
                ORDER BY sp.name, sp.version, sp.tag_key
                """
            ).fetchall()
            return [self._row_to_store_pkg(r) for r in rows]

    def delete_store_package_if_unused(self, store_package_id: int) -> bool:
        with self.transaction() as conn:
            ref = conn.execute(
                "SELECT COUNT(*) AS cnt FROM project_packages WHERE store_package_id = ?",
                (store_package_id,),
            ).fetchone()
            if ref is not None and ref["cnt"] > 0:
                raise StoreError(
                    f"Cannot remove store package id={store_package_id}: still referenced by {ref['cnt']} project(s)."
                )
            cur = conn.execute(
                "DELETE FROM store_packages WHERE id = ?", (store_package_id,)
            )
            return cur.rowcount > 0

    # --- Project <-> Store Package Links ---

    def get_project_packages(self, project_id: int) -> list[ProjectPackageRecord]:
        with self._connect() as conn:
            rows = conn.execute(
                """
                SELECT
                    pp.id AS pp_id,
                    pp.project_id,
                    pp.store_package_id,
                    pp.is_direct,
                    pp.requested_spec,
                    pp.linked_paths_json,
                    pp.installed_at AS pp_installed_at,
                    pp.storage_mode AS pp_storage_mode,
                    sp.*
                FROM project_packages pp
                JOIN store_packages sp ON sp.id = pp.store_package_id
                WHERE pp.project_id = ?
                ORDER BY sp.name, sp.version
                """,
                (project_id,),
            ).fetchall()
            results: list[ProjectPackageRecord] = []
            for row in rows:
                sp = StorePackageRecord(
                    id=row["store_package_id"],
                    name=row["name"],
                    version=row["version"],
                    tag_key=row["tag_key"],
                    wheel_tags=json.loads(row["wheel_tags_json"]),
                    wheel_filename=row["wheel_filename"],
                    wheel_sha256=row["wheel_sha256"],
                    store_path=row["store_path"],
                    is_purelib=bool(row["is_purelib"]),
                    total_bytes=row["total_bytes"],
                    disk_bytes=row["disk_bytes"],
                    file_count=row["file_count"],
                    installed_at=row["installed_at"],
                )
                results.append(
                    ProjectPackageRecord(
                        id=row["pp_id"],
                        project_id=row["project_id"],
                        store_package_id=row["store_package_id"],
                        is_direct=bool(row["is_direct"]),
                        requested_spec=row["requested_spec"],
                        linked_paths=json.loads(row["linked_paths_json"]),
                        installed_at=row["pp_installed_at"],
                        store_package=sp,
                        storage_mode=row["pp_storage_mode"] or "shared",
                    )
                )
            return results

    def replace_project_packages(
        self,
        project_id: int,
        links: list[tuple[int, bool, str | None, list[str]] | tuple[int, bool, str | None, list[str], str]],
    ) -> None:
        """Replace all linked package records for a project atomically."""
        now = utc_now_iso()
        with self.transaction() as conn:
            self._write_project_packages_unlocked(conn, project_id, links, now)
            conn.execute(
                "UPDATE projects SET updated_at = ? WHERE id = ?",
                (now, project_id),
            )

    def sync_projects_json(self) -> None:
        """Write an atomic human-readable snapshot to ~/.pyshare/registry/projects.json."""
        with self._locks.registry_lock(operation="sync_projects_json"):
            self._sync_projects_json_unlocked()

    def _sync_projects_json_unlocked(self) -> None:
        """Caller must hold registry_lock."""
        conn = self._connect()
        try:
            projects = conn.execute("SELECT * FROM projects ORDER BY name").fetchall()
            data: dict[str, object] = {
                "schema_version": 1,
                "updated_at": utc_now_iso(),
                "projects": {},
            }
            proj_map: dict[str, object] = {}
            for proj in projects:
                pkg_rows = conn.execute(
                    """
                    SELECT sp.name, sp.version, sp.tag_key, sp.store_path,
                           pp.is_direct, pp.requested_spec, pp.installed_at, pp.storage_mode
                    FROM project_packages pp
                    JOIN store_packages sp ON sp.id = pp.store_package_id
                    WHERE pp.project_id = ?
                    ORDER BY sp.name
                    """,
                    (proj["id"],),
                ).fetchall()
                proj_map[proj["name"]] = {
                    "project_dir": proj["project_dir"],
                    "env_path": proj["env_path"],
                    "python_version": proj["python_version"],
                    "python_executable": proj["python_executable"],
                    "created_at": proj["created_at"],
                    "updated_at": proj["updated_at"],
                    "packages": [
                        {
                            "name": r["name"],
                            "version": r["version"],
                            "tag": r["tag_key"],
                            "direct": bool(r["is_direct"]),
                            "spec": r["requested_spec"],
                            "storage_mode": r["storage_mode"] or "shared",
                            "store_path": r["store_path"],
                            "installed_at": r["installed_at"],
                        }
                        for r in pkg_rows
                    ],
                }
            data["projects"] = proj_map
        finally:
            conn.close()

        target = self.config.projects_json_path
        target.parent.mkdir(parents=True, exist_ok=True)
        fd, tmp_name = tempfile.mkstemp(
            prefix="projects-", suffix=".json.tmp", dir=str(target.parent)
        )
        try:
            with os.fdopen(fd, "w", encoding="utf-8") as fh:
                json.dump(data, fh, indent=2)
                fh.write("\n")
                fh.flush()
                os.fsync(fh.fileno())
            os.replace(tmp_name, target)
            flags = os.O_RDONLY | (getattr(os, "O_DIRECTORY", 0))
            try:
                dfd = os.open(target.parent, flags)
                try:
                    os.fsync(dfd)
                finally:
                    os.close(dfd)
            except OSError:
                pass
        except Exception:
            if os.path.exists(tmp_name):
                os.unlink(tmp_name)
            raise
