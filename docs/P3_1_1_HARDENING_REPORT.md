# PyShare P3.1.1 — Production Hardening Report

- **Base P3.1 Commit**: `f15185c16e007f70f8963b11ec215e1f22c0ee4b`
- **Repository**: `/home/kali/Desktop/Pyshare`
- **Production Application**: `/home/kali/.pyshare-app` (untouched; **not deployed**)
- **Production Data Root**: `/home/kali/.pyshare` (untouched)
- **Test Baseline After Final Edit**: `94 passed, 0 failed, 1 warning` (`53.24s`)

---

## 1. Root Causes Identified

1. **Python Switch Split-Commit & Post-DB-Commit Crash Window (`project.py`, `db.py`, `journal.py`)**
   - `ProjectManager.switch_project_python()` previously executed two separate SQLite transactions (`db.replace_project_packages()` followed by `db.update_project_python()`), and `_recover_python_switch()` determined commit vs rollback purely from `phase == "committed_db"`.
   - If the process failed between those two SQLite commits, `project_packages` could point to the new ABI while `projects` still held the old Python version.
   - If the process crashed **immediately after** SQLite committed during `updating_registry` (before `journal.advance(tx, "committed_db")` executed), recovery saw `phase == "updating_registry"` and rolled back the filesystem environment (`bak_env_dir -> env_path`) while SQLite retained the committed new interpreter and package links.
   - In addition, `.python-version` writes (`--pin` / existing `.python-version`) were not recorded in the switch journal payload for idempotent roll-forward replay.

2. **Lack of `pyvenv.cfg` & Probe-Prefix Validation on External Virtualenvs (`env.py`, `python_manager.py`)**
   - `PythonManager._candidate_search_dirs()` and `discover_interpreters()` only excluded paths inside `config.environments_dir`. While symlinked external venvs happened to collapse onto their real target in `canonical_path`, an activated external virtualenv on `PATH` could leak its venv path into `executable_path`, a `--copies` virtualenv (`venv --copies`) would register as an independent interpreter, and explicitly supplied virtualenv paths (`pyshare python inspect`, `pyshare create --python`, `pyshare python switch`, `.python-version`) were accepted rather than validated/rejected.

3. **Full `/tmp` Breaking Default Test Runs (`tests/conftest.py`)**
   - With `/tmp` (`tmpfs`) previously full from external PyInstaller `/tmp/_MEI*` directories, `pytest` runs without an explicit `--basetemp` / `TMPDIR` hit `No space left on device` / `database or disk is full`, and plain `rm -rf` failed to clean read-only (`0444`/`0555`) synthetic central stores inside temp trees.

4. **21 vs 23 `manifest_mismatch` Baseline Difference**
   - Live `pyshare check --json` reported `23` `[project:manifest_mismatch]` findings vs `21` recorded in [P3_ARCHITECTURE_AUDIT.md](file:///home/kali/Desktop/Pyshare/docs/P3_ARCHITECTURE_AUDIT.md).

---

## 2. Exact Fixes Implemented

1. **Atomic Switch Commit Marker & Authoritative Recovery ([db.py](file:///home/kali/Desktop/Pyshare/src/pyshare/db.py), [project.py](file:///home/kali/Desktop/Pyshare/src/pyshare/project.py), [journal.py](file:///home/kali/Desktop/Pyshare/src/pyshare/journal.py))**
   - Added additive table `transaction_commits` (`tx_id TEXT PRIMARY KEY, kind TEXT NOT NULL, project_id INTEGER NOT NULL, committed_at TEXT NOT NULL`) and index `idx_tx_commits_project` to `SCHEMA_SQL` in `src/pyshare/db.py`.
   - Added `RegistryDB.has_committed_transaction(tx_id)` and `RegistryDB.apply_python_switch_atomic(...)`, which atomically executes `replace_project_packages`, `UPDATE projects` (`python_version`, `python_executable`, `abi_tags_json`), and `INSERT OR IGNORE INTO transaction_commits` inside a **single** SQLite `BEGIN IMMEDIATE ... COMMIT` transaction.
   - Updated `ProjectManager.switch_project_python()` (`src/pyshare/project.py`) to record `desired_pin_spec`, `desired_manifest`, `desired_lockfile`, and `previous_python` in the `python_switch` journal, commit via `apply_python_switch_atomic()`, persist manifest atomically via `atomic_write_json_durable()`, and in the exception handler verify `db.has_committed_transaction(tx["tx_id"])` so a committed DB transition is **never** rolled back.
   - Extracted `atomic_write_text_durable()` into `src/pyshare/journal.py` and rewrote `_recover_python_switch()` to query `db.has_committed_transaction(tx_id)` as authoritative truth, safely handle missing backup/staging directories, never delete the only valid environment directory on disk, and replay `.python-version`, `pyshare.json`, and `pyshare.lock` idempotently.

2. **External Virtualenv Detection & Base Interpreter Preservation ([env.py](file:///home/kali/Desktop/Pyshare/src/pyshare/env.py), [python_manager.py](file:///home/kali/Desktop/Pyshare/src/pyshare/python_manager.py))**
   - Extended `ProbedInterpreter` and `_PROBE_INTERPRETER_SNIPPET` in `src/pyshare/env.py` with `prefix` and `is_virtualenv` (`sys.prefix != sys.base_prefix` even under `python -I`).
   - Added `detect_virtualenv_cfg()`, `read_pyvenv_cfg()`, and `resolve_virtualenv_base_candidates()` to check immediate parent and grandparent directories of both raw and resolved executable paths for `pyvenv.cfg`, without scanning the filesystem arbitrarily.
   - Updated `PythonManager._candidate_search_dirs()` and `discover_interpreters()` (`src/pyshare/python_manager.py`) to skip directories/executables belonging to virtualenvs while extracting and registering any legitimate base interpreter referenced by `executable =` / `home =` in `pyvenv.cfg`.
   - Updated `PythonManager.inspect_interpreter(..., allow_virtualenv=False)` and `_revalidate_record()` to reject virtualenvs (both symlink-based and `--copies`, as well as explicit `--python`, `inspect`, `switch`, and `.python-version` references) with an actionable `CompatibilityError` pointing to the base interpreter, while `select_for_project()`'s implicit host-default fallback safely unwraps `sys.executable` if CLI itself is invoked inside an active venv.

3. **Dedicated Managed Test `TMPDIR` ([tests/conftest.py](file:///home/kali/Desktop/Pyshare/tests/conftest.py))**
   - Added `pytest_configure` and `pytest_sessionfinish` hooks configuring `TMPDIR`, `tempfile.tempdir`, and default `config.option.basetemp` under `$HOME/.pyshare/tmp/pytest-run-<pid>`, plus `_rmtree_force()` to clear read-only `0444`/`0555` store permissions and clean up all temporary test directories after passing runs.
   - Preserves caller overrides (`--basetemp` or `PYSHARE_TEST_TMPDIR`) and does not touch `/tmp`.

4. **Documentation Sync ([docs/ARCHITECTURE.md](file:///home/kali/Desktop/Pyshare/docs/ARCHITECTURE.md))**
   - Updated Section 7 to reflect `pyvenv.cfg` / `--copies` rejection, `transaction_commits` authoritative switch commits, and crash-consistent recovery.

---

## 3. Python Switch Recovery State Machine (`python_switch`)

Authoritative commit predicate in `_recover_python_switch()`:
`committed_in_db = db.has_committed_transaction(tx_id)`, `is_committed = committed_in_db or (phase == "committed_db")`.

| Journal `phase` | SQLite `transaction_commits` | Filesystem State Observed | Recovery Action & Outcome |
|---|---|---|---|
| `staging_env` | Absent (`False`) | `env_path` intact, staged `new_env_dir` present or absent | Discard `new_env_dir` if `env_path` exists; preserve `env_path`; remove journal -> **`rolled_back`** |
| `swapping_env` | Absent (`False`) | `bak_env_dir` present (`env_path` missing or holds new venv) | If `env_path` exists, move aside; `os.replace(bak_env_dir, env_path)`; fsync; remove `new_env_dir` -> **`rolled_back`** |
| `updating_registry` | **Absent (`False`)** | Crash **before** SQLite commit (`bak_env_dir` present) | Treat as uncommitted: restore `bak_env_dir -> env_path`, fsync, remove `new_env_dir` -> **`rolled_back`** |
| `updating_registry` | **Present (`True`)** | Crash **after** SQLite commit, before journal `committed_db` | **Authoritative DB commit**: keep `env_path` (or promote `new_env_dir`), remove `bak_env_dir` & `new_env_dir`, replay `pyshare.json`/`pyshare.lock`/`.python-version`, remove journal -> **`rolled_forward`** |
| `committed_db` | Present (`True`) | Backup venv / metadata / pin cleanup interrupted | Ensure `env_path` present, remove `bak_env_dir` & stray `new_env_dir`, replay manifest/lockfile/pin, remove journal -> **`rolled_forward`** |
| Any uncommitted | Absent (`False`) | `bak_env_dir` missing AND `env_path` present | **Preserve only valid env** (`env_path`), remove `new_env_dir` only, clear journal -> **`rolled_back`** |
| Any committed | Present (`True`) | `env_path` missing AND `new_env_dir` missing (`bak_env_dir` present) | **Refuse to delete `bak_env_dir`** (only valid env left); raise `RecoveryError` without deleting backup |
| Any | Any | Project already deleted from SQLite | Remove unreferenced staging directories safely, clear journal -> **`rolled_back`** |

---

## 4. `/tmp` Handling Strategy

- `tests/conftest.py` isolates test runs under `$HOME/.pyshare/tmp/pytest-run-<pid>` (`TMPDIR`, `tempfile.tempdir`, and `basetemp`) and automatically cleans up temporary trees (including `0444`/`0555` store files) on `exitstatus == 0`.
- Test fixtures never inspect or delete `/tmp/_MEI*` automatically. *(Separately, during this session at the user's explicit instruction after confirming `0` open file descriptors or `/proc/*/maps` references across running processes, 4 orphaned PyInstaller bundles `/tmp/_MEI*` and `/tmp/pytest-of-kali` were manually removed to reclaim ~7.7 GB of tmpfs RAM/swap.)*

---

## 5. 21 vs 23 Baseline Reconciliation (Read-Only)

Read-only inspection of `/home/kali/.pyshare/registry/pyshare.db`, `/home/kali/.pyshare/registry/projects.json`, `integrity.py`, and Desktop directories confirms:

- Total registered projects = **`39`**: `37` prior registrations plus `2` projects created on `2026-12-27T21:46-21:49Z` (`BootArt`, `RagnaRok`), both of which have valid `project_dir` and `pyshare.json` (`0` issues).
- All **`23`** `[project:manifest_mismatch]` findings originate from `_verify_project()` when `project_dir.is_dir() == False` (`"Missing project directory & manifest (legacy/detached environment)"`):
  `andalusian`, `Transcript`, `MCPGeminiVideo`, `MouseAgent`, `OCR-backend`, `Takiacademy`, `Tradingview`, `JobFound`, `build_a_simple_photo_0315_1731`, `V1`, `V2`, `API`, `V5`, `MyProject`, `PdfAgent`, `backup-ai-trader`, `colorizedManga`, `unfollowInsta`, `SoundModel`, `MVP-API`, `V6-API`, `V7`, `blender-film-studio`.
- `find` across `/home/kali/Desktop` locates `10+` intact `pyshare.json` manifests at moved locations (e.g. `Finished/andalusian`, `Finished/MouseAgent`, `Finished/MCP-VEO`, and `LocalAPI/{V1,V2,V3/API,V5,V6/API,V7,MVP/API}`).
- No check logic changed (`integrity.py` is unchanged from production), and no manifests or registry records were modified. The shift from `21` (earlier P0/P2 audit snapshot) to `23` (live snapshot) is explained by `2` previously matching project directories on `/home/kali/Desktop/` having been moved/renamed outside PyShare prior to the P3.1 preflight, leaving `16` matched manifests and `23` detached path warnings (`0` store, symlink, or lockfile errors across all `731` store packages and `39` environments).

---

## 6. Testing Results

### New Hardening Suite ([tests/test_p3_1_1_hardening.py](file:///home/kali/Desktop/Pyshare/tests/test_p3_1_1_hardening.py))

All 5 new multi-scenario hardening test functions pass:
1. `test_p311_crash_immediately_after_sqlite_commit_rolls_forward_idempotently`: simulates SIGKILL right after `apply_python_switch_atomic()` commits and before `journal.advance(tx, "committed_db")`, verifies restart recovery rolls forward deterministically, preserves native ABI extension imports, updates `.python-version` & manifest, and is idempotent on repeat recovery.
2. `test_p311_crash_before_db_commit_preserves_packages_and_old_env`: verifies failure before DB commit leaves both SQLite links (`cp314`) and the prior Python 3.14 venv intact, AND tests process-restart recovery from `updating_registry` when `transaction_commits` has no marker.
3. `test_p311_recovery_edge_cases_swap_missing_backup_and_repeated_recovery`: verifies mid-swap recovery (`env_path` absent, `bak_env_dir` restored), uncommitted missing-backup preservation (`env_path` preserved), `committed_db` cleanup + `.python-version` replay + repeat idempotency, and `RecoveryError` safety guard refusing to delete `bak_env_dir` when it is the only valid directory left.
4. `test_p311_rejects_external_symlink_and_copies_virtualenvs`: creates both symlink-based and `--copies` external virtualenvs, places them at the front of `PATH`, verifies neither registers in `discover_interpreters()`, verifies the genuine base Python from `pyvenv.cfg` IS discovered/preserved, verifies explicit `inspect_interpreter`, `create_project --python`, and `.python-version` targeting either venv are rejected, and confirms genuine system / `uv` base interpreters succeed.
5. `test_p311_tmpdir_configured_under_pyshare_home_tmp`: verifies `tempfile.gettempdir()` resolves inside `$HOME/.pyshare/tmp`.

### Full Regression Suite

Executed cleanly after all source and test edits (`pytest -v` using managed `$HOME/.pyshare/tmp`):

- **Result**: **`94 passed, 0 failed, 1 warning`** in `53.24s` (existing expected duplicate-zip-entry warning in `tests/test_p1_failures.py::test_corrupt_and_malicious_wheels_rejected`).
- **Temp Cleanup Verified**: `$HOME/.pyshare/tmp` was cleanly removed upon test suite completion.

---

## 7. Remaining Risks

1. **Un-deployed Production Code**: `/home/kali/.pyshare-app` still runs P0 (`d4b786b`), awaiting a fresh preflight and explicit deployment approval.
2. **Legacy Pre-P3.1.1 Journals**: Any `python_switch` journal written prior to P3.1.1 (impossible in prod since P3.1 has not been deployed) without a `transaction_commits` row uses `phase == "committed_db"` compatibility fallback.
3. **23 Pre-Existing Detached Project Paths**: Remain intentionally untouched in `~/.pyshare/registry/pyshare.db` until explicitly relocated or cleaned by user decision (`pyshare relocate` / `pyshare check`).
