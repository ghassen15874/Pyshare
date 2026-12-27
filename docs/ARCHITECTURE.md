# PyShare Architecture

## 1. Storage & Linking Model

PyShare separates **physical package storage** (`~/.pyshare/store/`) from **project environments** (`~/.pyshare/environments/<project>/`):

1. **Central Store (`store.py`, `wheel.py`)**
   - Each package entry is keyed by `(canonical_name, version, tag_key)` under `store/<name>/<version>/<tag_key>/`.
   - Wheels are validated strictly against PEP 427 before extraction:
     - Path traversal, absolute paths, and zip symlink entries are rejected.
     - `.dist-info/WHEEL` (`Wheel-Version: 1.x`) and `METADATA` are required.
     - `.data/purelib/`, `.data/platlib/`, and `.data/scripts/` are supported; `.data/headers/`, `.data/data/`, or unknown `.data/*` subdirectories raise `UnsupportedWheelLayoutError`.
   - Extraction happens atomically in `cache/tmp/stage-*`, computes SHA-256 digests for all files into `.pyshare-meta.json`, hardens permissions (`0444`/`0555` files, `0555` dirs), and atomically moves the entry into `store/`.

2. **Project Environments & Smart Symlinking (`env.py`, `linker.py`)**
   - Every project gets an isolated Python `venv` created via `venv.EnvBuilder(with_pip=False)`.
   - Package directories are created in `venv/lib/pythonX.Y/site-packages/`, and individual package/metadata files are symlinked to `~/.pyshare/store/.../files/...`.
   - Why file-level symlinks instead of top-level directory symlinks?
     - **Immutable store**: Python writes `__pycache__/*.pyc` inside the project's real directory in `site-packages/` rather than failing on or polluting the read-only (`0555`) central store.
     - **Namespace packages**: Distributions sharing top-level packages (e.g. `google/*`, `jaraco/*`) merge cleanly without directory symlink collisions.
   - `console_scripts`, `gui_scripts`, and `.data/scripts/` wrappers are written per project into `venv/bin/` with the project's own Python shebang.

3. **Registry & Concurrency (`db.py`, `locks.py`)**
   - SQLite (`~/.pyshare/registry/pyshare.db`) runs with `WAL` journal mode, `busy_timeout=30000`, `BEGIN IMMEDIATE`, and `FOREIGN KEY ... ON DELETE RESTRICT` from `project_packages` to `store_packages`.
   - Process-safe locking (`~/.pyshare/registry/locks/` via `fcntl.flock`) enforces a strict lock order (`gc` -> `project:<name>` -> `store:<pkg>` -> `registry`) to prevent deadlocks, serialize conflicting mutations, allow parallel installs across independent projects/packages, and detect/recover stale lock metadata.
   - Every committed transaction atomically regenerates `~/.pyshare/registry/projects.json` inside `registry.lock` with `fsync`.

4. **Resolution, Transaction Journal & Crash Recovery (`resolver.py`, `project.py`, `journal.py`)**
   - `pip --python <venv_python> install --dry-run --ignore-installed --report <file>` resolves the combined direct dependencies (`existing + requested`).
   - Compatible store entries are verified (`SHA-256`, permissions, ownership, no untracked files) before reuse; missing wheels are downloaded into `cache/tmp/dl-*`, validated, and atomically moved into `cache/wheels/`, then ingested into `store/` under a `store_ingest` journal entry **before** mutating the project's environment.
   - Project environment mutations run under a `project_install` write-ahead journal (`~/.pyshare/registry/journal/*.json`) capturing before/after links, `pyshare.json`, and `pyshare.lock`. Failures roll back cleanly without removing packages shared with other projects; interrupted transactions recover deterministically and idempotently via automatic startup recovery or `pyshare recover`.

5. **GC, Stats & Integrity (`gc.py`, `stats.py`, `integrity.py`)**
   - **GC**: Acquires exclusive `gc.lock`, verifies zero `project_packages` references and zero active journal references, atomically moves entries via `gc_delete` journal to `cache/tmp/gc-trash-*` before SQLite deletion and cleanup, and detects/cleans orphaned store directories.
   - **Stats**: Compares physical store bytes (1 copy per store entry) against virtual bytes (`sum(pkg_bytes * ref_count)`) using single-query dependent aggregation.
   - **Integrity**: Verifies store file existence, SHA-256 digests against `.pyshare-meta.json`, read-only modes, untracked store files/symlinks, orphaned store directories, registry/lockfile consistency, and every project's `site-packages/`, `bin/`, and `prefix/` symlinks (`--repair` restores broken links and permissions).

6. **Lockfile v1 / v2 Compatibility Contract (`lockfile.py`, `cli.py`)**
   - **v1 (legacy)**: Validated read-only (`schema_version == 1`, `project`, `python_version`, unique `(name, version, tag_key)` entries with `wheel_sha256` and valid field types). Supported cleanly by `pyshare lock <proj> --check` (comparing Python version, package sets, `wheel_sha256`, and `direct` flags) and `pyshare install --locked`, emitting an explicit upgrade hint without mutating the file.
   - **v2 (deterministic)**: Timestamp-free schema with canonical JSON ordering, target interpreter metadata, `manifest_sha256`, resolved `dependencies` graph edges, and self-integrity `lock_sha256`. All newly generated lockfiles use v2.
   - **Explicit migration**: `pyshare lock <proj> --migrate` verifies existing locked artifacts against the central store, converts `v1` -> `v2` preserving `direct`, `requested_spec`, `requires_dist`, and `storage_mode`, and writes atomically. Pass `pyshare lock <proj> --check --require-v2` to enforce v2-only policy cleanly.

7. **Python Version Management (`python_manager.py`, `env.py`, `db.py`)**
   - **Discovery & Validation**: Scans bounded system/PATH/toolchain directories (`~/.pyshare/toolchains/`, `PATH`, `/usr/bin`, `/usr/local/bin`, `~/.local/bin`, pyenv/uv/mise roots), rejects external virtualenvs (`pyvenv.cfg` and `sys.prefix != sys.base_prefix`, both symlink and `--copies`) while preserving legitimate base interpreters referenced by `pyvenv.cfg`, executes isolated `python -I` probes (`version`, `implementation`, `architecture`, `soabi`, `platform_tag`, PEP 425 tags), deduplicates by canonical path, and caches in SQLite `python_interpreters` keyed with `(file_size, file_mtime_ns)` so stale or modified binaries re-probe automatically.
   - **Selection Precedence**: `--python` > `.python-version` (in project/parent dir) > manifest `python_version` > host default interpreter, never silently selecting incompatible Python versions and validating explicit interpreter paths against virtualenv contamination.
   - **ABI-Safe Switching & Crash Recovery**: `pyshare python switch` pre-validates `Requires-Python` and central store ABI tag compatibility across every installed package before touching the live environment, stages a new venv cleanly, swaps atomically under a `python_switch` recovery journal (`_recover_python_switch`), and updates `project_packages`, `projects`, and an authoritative `transaction_commits` marker atomically inside a single SQLite `BEGIN IMMEDIATE ... COMMIT` transaction (`apply_python_switch_atomic`) so interrupted switches reconcile deterministically without DB/filesystem divergence or deleting the only valid environment.
