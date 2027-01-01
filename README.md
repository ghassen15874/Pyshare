<div align="center">

<img src="docs/images/pyshare-hero.png" alt="PyShare — Centralized Python Package Storage & Isolated Virtual Environments" width="100%" />

<h1>PyShare</h1>

<p><strong>Centralized, immutable Python package storage for Linux virtual environments — deduplicating disk usage without sacrificing project isolation.</strong></p>

<p>
  <img src="https://img.shields.io/badge/python-%3E%3D3.10-3776AB?style=flat-square&logo=python&logoColor=white" alt="Python >=3.10" />
  <img src="https://img.shields.io/badge/platform-Linux%20(Debian%20%2F%20Ubuntu%20%2F%20Kali)-FCC624?style=flat-square&logo=linux&logoColor=black" alt="Linux" />
  <img src="https://img.shields.io/badge/storage-0444%2F0555%20Immutable%20Store-10B981?style=flat-square" alt="Immutable Store" />
  <img src="https://img.shields.io/badge/tests-89%20passed-22C55E?style=flat-square" alt="Tests Passing" />
  <img src="https://img.shields.io/badge/license-MIT-64748B?style=flat-square" alt="MIT License" />
</p>

</div>

---

## Why PyShare?

Modern Python workflows accumulate gigabytes of duplicated libraries across dozens of independent `venv` directories. **PyShare** eliminates redundant package copies while keeping every project's Python interpreter, dependency manifest, lockfile, bytecode cache, and entry-point scripts completely isolated:

- **Install once, reuse everywhere:** Compatible wheels are extracted once into `~/.pyshare/store/<package>/<version>/<tag>/` and shared across projects via **file-level symlinks**.
- **True project isolation:** Because links are created per file rather than per top-level directory, Python compiles `__pycache__` locally in each `venv`, namespace packages (`google.*`, `jaraco.*`) merge cleanly, and `console_scripts` wrappers point to each environment's own interpreter.
- **Zero silent ABI mixing:** Package entries are keyed by canonical name, exact version, and PEP 425 compatibility tags so native extensions never leak across incompatible Python ABIs or platforms.
- **Production-grade crash safety:** Mutations are guarded by process-safe `fcntl.flock` locks, SQLite `WAL` transactions, write-ahead JSON transaction journals with `fsync`, SHA-256 verification before reuse/linking, and deterministic crash recovery.

---

## Real-World Storage Savings

Measured directly with `pyshare stats` on an active Linux workstation running **39 isolated Python projects** and **728 centrally stored packages** (`316` shared across multiple projects):

| Metric | Value |
| :--- | :--- |
| **Isolated Projects** | **39** |
| **Central Store Packages** | **728** (`316` shared, `0` unused) |
| **Without PyShare (Duplicated Venvs)** | **43.92 GB** |
| **With PyShare (Physical Central Store)** | **18.30 GB** |
| **Total Disk Space Saved** | **25.62 GB (58.3%)** |

Largest real deduplication wins (`pyshare stats`):

| Package | Version | Projects | Physical | Virtual | Saved |
| :--- | :--- | :---: | :--- | :--- | :--- |
| `torch` | `2.12.1` | 4 | 1.05 GB | 4.21 GB | **3.16 GB** |
| `triton` | `3.7.1` | 5 | 687.73 MB | 3.36 GB | **2.69 GB** |
| `nvidia-cublas` | `13.1.1.3` | 5 | 569.48 MB | 2.78 GB | **2.22 GB** |
| `nvidia-cudnn-cu13` | `9.20.0.48` | 5 | 470.94 MB | 2.30 GB | **1.84 GB** |
| `torch` | `2.6.0` | 2 | 1.45 GB | 2.89 GB | **1.45 GB** |
| `nvidia-cufft` | `12.0.0.61` | 5 | 274.32 MB | 1.34 GB | **1.07 GB** |

> Over **58% of disk storage** is reclaimed while keeping every project isolated and intact.

---

## Architecture

<div align="center">
  <img src="docs/images/pyshare-architecture.png" alt="PyShare System Architecture" width="92%" />
</div>

See [docs/ARCHITECTURE.md](docs/ARCHITECTURE.md) for the complete storage, locking, journaling, and verification design.

---

## Key Features

| Capability | Description |
| :--- | :--- |
| **Immutable Central Store** | Single physical copy per `(name, version, tag_key)` with SHA-256 digests in `.pyshare-meta.json` and read-only `0444`/`0555` permissions. |
| **Smart File-Level Symlinking** | Links individual distribution files into each venv's `site-packages/`, preserving per-project `__pycache__`, namespace packages, and `bin/` wrappers. |
| **Project-Local Override Mode** | `--local <pkg>` (or switching an installed package to local mode) materializes writable project-local copies when packages modify files in place. |
| **Strict PEP 427 Wheel Validation** | Validates `WHEEL` (`1.x`) and `METADATA`, supports `purelib`, `platlib`, and `scripts`, and explicitly rejects path traversal, archive symlinks, and unsupported `.data/headers` or `.data/data` layouts. |
| **Dependency Resolution & Deterministic Lockfiles** | Store-aware backtracking solver with conflict chain explanations (`pip` and optional `--resolver uv` fallback), generating timestamp-free SHA-256-verified v2 `pyshare.lock` files (backward compatible with v1). |
| **Dependency Graph Inspection** | Metadata-derived graphs (`resolve`, `conflicts`, `graph`, `why`, `lock --check`) for impact analysis, cycle detection, and shared-package tracking. |
| **Transactional Crash Recovery** | Ordered write-ahead journals (`store_ingest`, `project_install`, `project_remove`, `gc_delete`) with `fsync` durability and idempotent `pyshare recover`. |
| **Safe Garbage Collection** | `pyshare gc` checks zero registry references and active journals, stages deletions through `cache/tmp/gc-trash-*`, and detects orphaned store directories. |
| **Integrity Check & Self-Repair** | `pyshare check` verifies store hashes, permissions, untracked files, symlinks, manifests, and lockfiles (`--repair` restores broken links and lockfiles). |
| **Existing Venv Adoption** | `pyshare scan` and `pyshare migrate` deduplicate existing standalone virtual environments into the central store without breaking installed packages. |
| **Storage Analytics** | `pyshare stats` (with `--json`) reports physical store usage vs. virtual deduplicated footprint, shared packages, and reclaimed savings. |

---

## Installation

### Editable / Local Install

```bash
git clone git@github.com:ghassen15874/Pyshare.git
cd Pyshare
pip install --no-build-isolation --break-system-packages -e .
```

### Standalone Usage (Without Modifying System Packages)

```bash
PYTHONPATH=src python3 -m pyshare --help
```

PyShare requires **Python >= 3.10** and `packaging >= 23.0` (`pytest >= 7.0` for development tests).

---

## Quick Start

```bash
# 1. Create two isolated projects
pyshare create project-a
pyshare create project-b

# 2. Install packages in Project A (stored centrally once)
cd project-a
pyshare install requests==2.32.4 flask==3.1.0

# 3. Install packages in Project B (requests==2.32.4 is reused from the central store)
cd ../project-b
pyshare install requests==2.32.4 numpy==2.2.0

# 4. Run commands inside Project B's isolated environment
pyshare run -- python -c "import requests, numpy; print(requests.__file__)"

# 5. Inspect projects, store contents, integrity, and disk savings
pyshare list
pyshare projects
pyshare store
pyshare stats
pyshare check
```

---

## CLI Reference

| Command | Purpose |
| :--- | :--- |
| `pyshare create <name>` | Create a new managed project directory (`pyshare.json`) and isolated venv (`--dir`, `--python`). |
| `pyshare init` | Initialize PyShare inside an existing directory (`--name`, `--python`). |
| `pyshare install [pkgs...]` | Resolve, store, and link packages (`-r requirements.txt`, `--locked`, `--local`, `--resolver pip\|uv\|native\|auto`, `--find-links`, `--no-index`). |
| `pyshare resolve [project]` | Resolve declared dependencies read-only and show store reuse vs. missing artifacts (`--json`). |
| `pyshare conflicts [project]` | Inspect and explain dependency conflicts read-only with exact dependency chains (`--json`). |
| `pyshare graph [project]` | Display the project's validated dependency tree, cycles, and cross-project sharing (`--resolved`, `--json`). |
| `pyshare why [project] <pkg>` | Explain every dependency chain requiring `<pkg>` in the project (`--resolved`, `--json`). |
| `pyshare lock [project]` | Generate/upgrade deterministic v2 `pyshare.lock` (`--check` validates both v1 & v2 read-only; `--require-v2` rejects v1; `--migrate` upgrades v1 to v2). |
| `pyshare python <cmd>` | Discover, list, inspect, pin (`.python-version`), and ABI-safely switch project Python interpreters (`list`, `discover`, `inspect`, `show`, `pin`, `switch`). |
| `pyshare build [source]` | Build wheel and/or sdist outputs via PEP 517/518 into `--out-dir`/`dist/` without internal artifact caching (`--wheel`, `--sdist`, `--python`, `-p`, `--no-isolation`, `-C`, `--json`). |
| `pyshare uninstall <pkgs...>` | Remove direct dependencies and prune unreferenced transitive dependencies from the project. |
| `pyshare run [-p <name>] -- <cmd>` | Execute a command inside the target project's virtual environment. |
| `pyshare env [-p <name>]` | Display project paths, interpreter details, and venv activation command. |
| `pyshare list [-p <name>]` | List installed packages and storage modes (`--json`). |
| `pyshare projects` | List all registered PyShare projects (`--json`). |
| `pyshare relocate <name> <dir>` | Update the registered `project_dir` when a project folder with `pyshare.json` moves. |
| `pyshare store` | Show all packages stored centrally with reference counts (`--json`). |
| `pyshare stats` | Display physical vs. virtual storage usage and disk savings (`--json`). |
| `pyshare check` | Verify store SHA-256 integrity, permissions, symlinks, manifests, and lockfiles (`--repair`, `--project`, `--json`). |
| `pyshare gc` | Safely remove unused central store packages, orphaned directories, and optional metadata cache (`--dry-run`, `--cache`, `--json`). |
| `pyshare recover` | Recover interrupted transaction journals and stale process locks (mutates journal/lock/Store state; not read-only) (`--force`, `--json`). |
| `pyshare scan [root]` | Discover existing standalone virtual environments (`--include-tools`, `--json`). |
| `pyshare migrate [target]` | Adopt existing venv(s) into PyShare central storage (`--scan`, `--delete-old`, `--dry-run`, `--json`). |
| `pyshare remove <name>` | Unregister a project and delete its isolated venv (`--delete-dir`). |

Set `PYSHARE_HOME` or pass `--home <path>` globally to isolate or customize the central store location.

**Storage Principle:** PyShare does not persist downloaded or built package archives (`.whl` or `.tar.gz`) as internal caches. **The Central Store (`~/.pyshare/store/`) is the single persistent shared package layer.** Downloaded wheels and temporary PEP 517 build artifacts exist only inside `cache/tmp/` while validated and ingested into the Central Store, and are deleted deterministically after Store commit (except explicit user-requested outputs written to `--out-dir`/`dist/` by standalone `pyshare build`). Any legacy `~/.pyshare/cache/wheels/` or `~/.pyshare/cache/builds/` directories left from earlier installations are never read or used by PyShare. If a package is removed from the Central Store, future requests acquire or build it again rather than restoring from a hidden archive cache.

---

## Directory Layout

```text
~/.pyshare/
├── store/
│   └── <package>/
│       └── <version>/
│           └── <compat-tag>/
│               ├── .pyshare-meta.json    # File hashes, modes, entry points
│               ├── files/                # Read-only (0444/0555) package payload
│               ├── scripts/              # Optional .data/scripts payload
│               └── prefix/               # Optional adopted prefix files
├── environments/
│   ├── project-a/                        # Isolated Python venv + symlinks
│   └── project-b/
├── registry/
│   ├── pyshare.db                        # SQLite WAL registry & FK constraints
│   ├── projects.json                     # Atomic human-readable snapshot
│   ├── locks/                            # fcntl process locks with PID/boot identity
│   └── journal/                          # Durable write-ahead transaction journals
└── cache/
    ├── metadata/                         # Optional resolver metadata index (no archives)
    └── tmp/                              # Ephemeral download/build staging & GC trash
```

---

## Development & Testing

All tests execute against isolated temporary `PYSHARE_HOME` roots and never mutate system or user stores:

```bash
pytest -v
```

The test suite (**89 tests**) covers:
- Strict PEP 427 wheel validation & malicious archive rejection ([test_wheel.py](tests/test_wheel.py))
- Store immutability & PEP 425 ABI/platform separation ([test_store_and_abi.py](tests/test_store_and_abi.py))
- File-level symlinks, namespace merging & project workflows ([test_linker.py](tests/test_linker.py), [test_project_flow.py](tests/test_project_flow.py))
- Existing venv scanning & adoption ([test_adopt.py](tests/test_adopt.py))
- Installation failures, concurrency locks, integrity verification, durability ordering & crash recovery ([test_p1_failures.py](tests/test_p1_failures.py), [test_p1_concurrency.py](tests/test_p1_concurrency.py), [test_p1_integrity.py](tests/test_p1_integrity.py), [test_p1_recovery.py](tests/test_p1_recovery.py), [test_p1_closure.py](tests/test_p1_closure.py), [test_p1_3_remediation.py](tests/test_p1_3_remediation.py))
- Backtracking resolution, conflict chain explanations, dependency graphs, deterministic v2 lockfiles, multi-Python ABI verification, and remote boundary audit ([test_p2_dependency_engine.py](tests/test_p2_dependency_engine.py), [test_p2_1_audit.py](tests/test_p2_1_audit.py))
- Lockfile v1 validation, sync checking, and atomic v1->v2 migration ([test_lockfile_v1_compat.py](tests/test_lockfile_v1_compat.py))
- Python interpreter discovery, `.python-version` precedence, stale registry revalidation, and ABI-safe transactional interpreter switching ([test_p3_1_python_management.py](tests/test_p3_1_python_management.py))

---

## License

MIT License — see [pyproject.toml](pyproject.toml).
