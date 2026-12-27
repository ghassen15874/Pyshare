# PyShare P3.1 — Read-Only Production Deployment Preflight

- **Target Release**: P3.1 (Python Version Management) — Git commit `f15185c16e007f70f8963b11ec215e1f22c0ee4b` (`HEAD -> main, origin/main`)
- **Development Repository**: `/home/kali/Desktop/Pyshare`
- **Production Application**: `/home/kali/.pyshare-app`
- **Production Launcher**: `/home/kali/.local/bin/pyshare` (`PYTHONPATH="$HOME/.pyshare-app/src"`, `/usr/bin/python3` = Python 3.14.10, `packaging 26.2`)
- **Production Data Root**: `/home/kali/.pyshare/` (untouched during this preflight)
- **Preflight Verdict**: **CONDITIONAL GO**

---

## 1. Deployment Verdict: `CONDITIONAL GO`

Deploying commit `f15185c16e007f70f8963b11ec215e1f22c0ee4b` into `/home/kali/.pyshare-app` is safe for the existing production baseline (`39` registered projects, `731` store packages, `2,016` links, `AIENG` v1 lockfile), **provided the conditions below are met**:

1. **Free `/tmp` before or alongside deployment**: `/tmp` (`tmpfs`, 7.8G) is currently **100% full (`196K`–`292K` available)** because external `/tmp/_MEI*` directories consume most of the mount. While `/dev/nvme0n1p2` (`/`, holding `/home/kali/.pyshare-app` and `/home/kali/.pyshare`) has **71G free (84% used)** so the atomic app directory swap itself will not hit `ENOSPC`, any subprocess or `tempfile` consumer that writes to `/tmp` without overriding `TMPDIR` (for example bare `pytest` or external pip/uv temp operations) will fail with `database or disk is full` / `No space left on device`.
2. **Avoid running `pyshare python switch` recklessly on production environments until its narrow DB/journal crash window is hardened** (see Section 5 & Section 8): standard read/discover/inspect/pin operations and all existing P1/P2 workflows do not trigger that path.
3. **Avoid running `pyshare python discover` while an external or copied virtualenv (`pyvenv.cfg`) is activated on `PATH`**, because external non-PyShare venvs on `PATH` lack a `pyvenv.cfg` exclusion check (Section 4.3).

---

## 2. Exact Source Changes (`~/.pyshare-app` vs `f15185c16e007f70f8963b11ec215e1f22c0ee4b`)

### 2.1 File Parity Audit (`src/pyshare/`)

Directory-level SHA-256 comparison between `/home/kali/.pyshare-app/src/pyshare` and `/home/kali/Desktop/Pyshare/src/pyshare`:

- **16 Unchanged Core Modules (byte-identical SHA-256)**:
  `__init__.py`, `__main__.py`, `adopt.py`, `exceptions.py`, `gc.py`, `graph.py`, `integrity.py`, `linker.py`, `lockfile.py`, `locks.py`, `metadata.py`, `resolver.py`, `solver.py`, `stats.py`, `store.py`, `wheel.py`
- **6 Modified Modules**:
  - `src/pyshare/config.py` (+5 lines)
  - `src/pyshare/db.py` (+195 lines): `InterpreterRecord`, `python_interpreters` DDL & CRUD
  - `src/pyshare/env.py` (+103 lines): `ProbedInterpreter`, `probe_interpreter` (`-I` isolated probe), tag helpers
  - `src/pyshare/journal.py` (+57 lines): `python_switch` journal recovery dispatch (`_recover_python_switch`)
  - `src/pyshare/project.py` (+320 lines): `pin_project_python`, `switch_project_python`, `.python-version` integration
  - `src/pyshare/cli.py` (+259 lines): `pyshare python {list,discover,inspect,show,pin,switch}` subcommands
- **1 New Module**:
  - `src/pyshare/python_manager.py` (+522 lines): `PythonManager`, bounded search, stat signature revalidation, spec parsing
- **Tests & Docs (not needed inside `~/.pyshare-app/src`)**:
  - `tests/test_p3_1_python_management.py` (+458 lines)
  - `docs/P3_ARCHITECTURE_AUDIT.md` (+360 lines), `docs/ARCHITECTURE.md` (+5 lines), `README.md` (+7 / -4 lines)

### 2.2 Runtime & Launcher Compatibility

- `/home/kali/.local/bin/pyshare` executes `/usr/bin/python3 -m pyshare "$@"` with `PYTHONPATH="$HOME/.pyshare-app/src"`.
- `/usr/bin/python3` is Python `3.14.10` with `packaging 26.2` installed (matching `pyproject.toml`: `requires-python = ">=3.10"`, `dependencies = ["packaging>=23.0"]`). No new third-party dependencies were added in P3.1.
- Swapping `~/.pyshare-app.new/` -> `~/.pyshare-app/` keeps the launcher valid with zero launcher edits.

---

## 3. SQLite Migration Analysis

### 3.1 Schema Diff

`SCHEMA_SQL` in `src/pyshare/db.py` adds only one additive table and one index (`CREATE TABLE IF NOT EXISTS` / `CREATE INDEX IF NOT EXISTS`):

- Table `python_interpreters` (15 columns: `id`, `canonical_path` UNIQUE NOT NULL, `executable_path`, `version`, `major_minor`, `implementation`, `architecture`, `soabi`, `platform_tag`, `abi_tags_json`, `source`, `file_size`, `file_mtime_ns`, `discovered_at`, `verified_at`).
- Index `idx_python_interp_ver` on `python_interpreters(major_minor, version)`.
- Existing tables (`projects`, `store_packages`, `project_packages`) are **not altered**.

### 3.2 Production Database Copy Migration Verification

Tested by backing up `/home/kali/.pyshare/registry/pyshare.db` via `sqlite3.Connection.backup()` (read-only URI source) into an isolated scratch copy and instantiating P3.1 `RegistryDB`:

- `pre_tables`: `['project_packages', 'projects', 'sqlite_sequence', 'store_packages']`
- `post_tables`: `['project_packages', 'projects', 'python_interpreters', 'sqlite_sequence', 'store_packages']`
- All `39` existing project records, `731` store package records, and `2,016` project-package links loaded intact (`python_interpreters` started at `0` rows).
- Existing project Python versions observed in DB: `3.13.15` (36 projects), `3.13.18` (2 projects), `3.14.10` (1 project) — all `>= 3.10`.

---

## 4. Production Baseline & Compatibility Findings

### 4.1 Live Production Baseline Comparison

Captured read-only before any deployment:

| Metric | Prompt Baseline | Live Observed (`pyshare stats --json` / RO SQLite / `pyshare check --json`) | Status |
|---|---:|---:|---|
| Registered projects | 39 | 39 | Match |
| Store packages | 731 | 731 | Match |
| Project-package links | 2,016 | 2,016 | Match |
| Shared packages | 320 | 320 | Match |
| Unused packages | — | 0 | Clean |
| Reported disk savings | — | 58.03% | Intact |
| `pyshare check --json` store/link/lock issues | 0 | 0 | Clean |
| `pyshare check --json` `manifest_mismatch` | 21 | **23** | +2 projects lack `pyshare.json` |
| `AIENG` lockfile format / packages | v1 / valid | `schema_version=1`, 90 pkgs, `rc=0` | Valid |
| `AIENG/pyshare.lock` SHA-256 | — | `012163da24d92729c864d4c9ec00c77fe891561651ae750b3ed8939c1a6c5c26` | Recorded |

Note on the **23** `[project:manifest_mismatch]` findings: read-only SQLite + filesystem inspection confirmed exactly 23 registered projects currently have no `pyshare.json` at their `project_dir` (`API`, `JobFound`, `MCPGeminiVideo`, `MVP-API`, `MouseAgent`, `MyProject`, `OCR-backend`, `PdfAgent`, `SoundModel`, `Takiacademy`, `Tradingview`, `Transcript`, `V1`, `V2`, `V5`, `V6-API`, `V7`, `andalusian`, `backup-ai-trader`, `blender-film-studio`, `build_a_simple_photo_0315_1731`, `colorizedManga`, `unfollowInsta`). This is pre-existing registry state unrelated to P3.1.

### 4.2 Expected Post-Deployment State

Assuming no `pyshare python switch` or project mutations are executed, post-deployment counts must remain identical: `39` projects, `731` store packages, `2,016` links, `320` shared, `0` unused, `23` `manifest_mismatch` warnings, and unchanged `AIENG` lockfile SHA-256 (`012163da...`).

### 4.3 Python Discovery & Project-Venv Isolation Audit

Inspected `PythonManager._candidate_search_dirs()` and `_is_inside_managed_envs()` (`src/pyshare/python_manager.py`) and tested `discover_interpreters(persist=True)` on the isolated production DB copy:

- **Observed discovery on this host**: finds 4 interpreters cleanly (`3.14.10` `/usr/bin/python3.14`, `3.13.18` `~/.local/share/uv/python/cpython-3.13.18-linux-x86_64-gnu/bin/python3.13`, `3.13.15` `/usr/bin/python3.13`, `3.12.16` `~/.local/share/uv/python/cpython-3.12.16-linux-x86_64-gnu/bin/python3.12`). None of the 39 `~/.pyshare/environments/*` paths were registered.
- **Confirmed nuance / minor gap**:
  - `_candidate_search_dirs()` and `_is_inside_managed_envs()` exclude `config.environments_dir` after `.resolve()`.
  - Because `probe_interpreter()` runs `python -I` and records `canonical_path = os.path.realpath(sys.executable)`, symlinked venv executables still collapse onto their base interpreter (`canonical_path`), preventing duplicate interpreter rows.
  - **Gap**: there is no `pyvenv.cfg` check alongside candidate binaries on `PATH`. Therefore, if `discover_interpreters` runs for the first time while a non-managed virtualenv (or a venv under another `PYSHARE_HOME`) is active on `PATH`, `executable_path` can capture that venv's `bin/python` path, or a `--copies` venv binary could be registered as an interpreter.

### 4.4 PEP 425 Tag Compatibility Verification

- `probe_interpreter()` invokes `[resolved_exe, "-I", "-c", _PROBE_INTERPRETER_SNIPPET]` and stores **all** `packaging.tags.sys_tags()` entries in `python_interpreters.abi_tags_json` (`1,263` tags on Python `3.13.15`, `1,350` tags on Python `3.14.10`), avoiding tag-truncation false negatives.
- `is_tag_set_compatible(wheel_tags: list[str], env_tags: list[str])` correctly accepts `py3-none-any` on both `3.13` and `3.14`, accepts `cp314-cp314-manylinux_2_28_x86_64` only on `3.14`, and accepts `cp313-cp313-manylinux_2_28_x86_64` only on `3.13`.
- `switch_project_python()` validates **every** installed package (`Requires-Python`, local-mode wheel tags, and shared-store compatibility via `store.find_compatible`) before creating or swapping any venv directory.

### 4.5 Lockfile v1 / v2 Compatibility

- `lockfile.py` was not modified in P3.1.
- `load_and_validate_lockfile()` on `/home/kali/Desktop/Inforamtion/Resource/AIENG` succeeded with `schema_version=1`, `90` packages, and expected upgrade warning; `pyshare lock AIENG --check --no-index` exits `0`.

---

## 5. Transaction & Rollback Assessment (`switch_project_python` & App Deployment)

### 5.1 `python_switch` Crash & Rollback Boundaries (`project.py` & `journal.py`)

Inspected `ProjectManager.switch_project_python()` (`src/pyshare/project.py:1320-1563`) and `_recover_python_switch()` (`src/pyshare/journal.py:756-809`):

| Phase | Action on Normal Flow | Crash Outcome in Exception Handler / `_recover_python_switch` |
|---|---|---|
| Pre-flight & staging | Creates `.switch-new-<proj>-*`, links/copies packages, preserves local writable files, probes new venv | Old venv untouched; exception handler deletes `new_env_dir` and clears journal (`rolled_back`). |
| `swapping_env` | `os.replace(env_path, bak_env_dir)` -> `os.replace(new_env_dir, env_path)` -> `fsync_dir(parent)` | On failure or crash before `committed_db`, swaps `bak_env_dir -> env_path`, deletes `new_env_dir`, preserves prior environment (`rolled_back`). |
| `updating_registry` -> `committed_db` | Calls `db.replace_project_packages(...)`, `db.update_project_python(...)`, then `journal.advance(tx, "committed_db")` | **Narrow consistency gap identified**: `replace_project_packages()` and `update_project_python()` commit in two separate `db.transaction()` calls, and if a crash occurs *after* DB commits but *before* `journal.advance(tx, "committed_db")`, `_recover_python_switch` checks `if phase == "committed_db":` (unlike `_recover_project_install`, which inspects DB state) and would roll back `bak_env_dir -> env_path`, leaving the filesystem on the old Python while SQLite records the new Python. |
| `committed_db` | Writes updated `pyshare.json`, `pyshare.lock`, `.python-version`, removes `bak_env_dir`, deletes journal | Recovery cleans leftover `bak_env_dir`, replays atomic manifest/lockfile writes, clears journal (`rolled_forward`). |

### 5.2 Application Deployment Rollback Readiness

Existing preserved backups on disk (`/home/kali/`):
- `.pyshare-app.bak-20261227-213950`
- `.pyshare-app.old-20261227-213950`
- `.pyshare-app.bak-p1_3`
- `.pyshare-app.bak-p2-20261227-225146`
- `.pyshare-app.bak-p0-v1compat-20261227-230715`
- `.local/bin/pyshare.bak-20261227-213950`

Because `/home/kali/.pyshare-app` lives on `/dev/nvme0n1p2` (`71G` free), staging `~/.pyshare-app.new` and performing same-filesystem atomic `mv` swaps is fully reversible.

---

## 6. Isolated Test & Preflight Validation Results

All checks ran read-only on production data using isolated temp homes outside `/tmp` (due to `/tmp` exhaustion):

- **Full pytest suite (`pytest --basetemp=".../scratch/pytest_preflight_bt" -v`)**: **89 passed, 0 failed, 1 expected warning** (`92.58s`) — including all P1, P2, Lockfile v1/v2, and all 8 P3.1 tests in `tests/test_p3_1_python_management.py`.
- **Isolated P3.1 CLI smoke**: verified `python --help` subcommands, `python inspect /usr/bin/python3.14 --json`, `create --python /usr/bin/python3.14`, `python pin 3.13`, `python switch /usr/bin/python3.13`, and `python discover --json` (4 interpreters).
- **PEP 425 cross-version check**: verified `py3-none-any`, `cp313`, and `cp314` matching across Python `3.13.15` (1,263 tags) and `3.14.10` (1,350 tags).
- **Production DB copy & AIENG lockfile check**: verified schema migration, clean discovery (`0` project venvs registered), and valid `AIENG` v1 lockfile (`90` packages).

---

## 7. Required Deployment Steps (For Separately Approved Execution)

1. **Pre-deploy host check**: verify `df -h /tmp /home/kali` and clear stale `/tmp/_MEI*` directories if `/tmp` remains at 100%, confirm clean Git `HEAD` (`f15185c16e007f70f8963b11ec215e1f22c0ee4b`), and verify `89 passed`.
2. **Stage new candidate**: copy `src/` and `pyproject.toml` into `~/.pyshare-app.new/` (excluding `__pycache__`, tests, `.git`) and verify per-file SHA-256 parity against `/home/kali/Desktop/Pyshare/src`.
3. **Import smoke test on staged candidate**: run `PYTHONPATH="$HOME/.pyshare-app.new/src" /usr/bin/python3 -m pyshare --help` and `python --help`.
4. **Atomic swap (preserving all existing backups)**:
   - `mv ~/.pyshare-app ~/.pyshare-app.bak-p3_1-$(date +%Y%m%d-%H%M%S)`
   - `mv ~/.pyshare-app.new ~/.pyshare-app`
5. **Post-deploy read-only verification via global `pyshare`**:
   - `pyshare --version`
   - `pyshare python --help`
   - `pyshare stats --json` (verify `39` projects, `731` store packages, `320` shared, `0` unused)
   - `pyshare lock AIENG --check --no-index` (verify exit `0` and unchanged SHA-256 `012163da...`)
   - `pyshare check --json` (verify `0` store/symlink/lock issues; only the `23` documented `manifest_mismatch` warnings)
6. **Rollback (if any check fails)**: `mv ~/.pyshare-app ~/.pyshare-app.failed-p3_1 && mv ~/.pyshare-app.bak-p3_1-<ts> ~/.pyshare-app` and re-verify `pyshare stats --json`.

---

## 8. Remaining Risks

1. **Operational (`/tmp` tmpfs full)**: `196K` available on `/tmp` will break tools and tests relying on default `/tmp` until stale `/tmp/_MEI*` bundles are cleaned up.
2. **Narrow crash window in `_recover_python_switch`**: if a hard kill hits between DB commit (`replace_project_packages` / `update_project_python`) and `journal.advance(tx, "committed_db")`, recovery currently rolls back the venv directory while DB rows remain updated. Can be closed cleanly in a small P3.1.1 follow-up by combining those two DB updates in one transaction and checking DB state in `_recover_python_switch` (matching `_recover_project_install`).
3. **External virtualenv on `PATH`**: lack of `pyvenv.cfg` exclusion in `_candidate_search_dirs` / `discover_interpreters` allows an active non-PyShare virtualenv on `PATH` (or `--copies` venv) to populate `executable_path` (or register separately if not a symlink).
4. **Registry & launcher untouched invariant**: deploying `~/.pyshare-app` will automatically create empty table `python_interpreters` on first DB open; no project interpreter or lockfile will be altered unless `pyshare python switch` / `discover` is run explicitly.
