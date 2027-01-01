# PyShare P3.2b.1 — Central Store Only Architecture Implementation Report

- **Task Phase**: `P3.2b.1` (Development Implementation & Test Verification Only; No Production Deployment)
- **Repository**: `/home/kali/Desktop/Pyshare`
- **Branch / Base HEAD**: `main` @ `5615a4644ed05be535301972f503b2a45cc66200` (`P3.2a` accepted foundation)
- **Core Principle**: **PyShare does not persist downloaded or built package archives as internal caches. The Central Store (`~/.pyshare/store/`) is the persistent shared package layer.**

---

## 1. Architecture Before and After

### Before (`P3.2b` Initial)
- `PyShareConfig.ensure_dirs()` created both `~/.pyshare/cache/wheels/` (`wheel_cache_dir`) and `~/.pyshare/cache/builds/` (`build_cache_dir`).
- `resolver.py:acquire_wheel()` checked `cache/wheels/<filename>.whl` and persisted downloaded/built `.whl` files there indefinitely until `pyshare gc --cache`.
- `src/pyshare/build_cache.py` (`BuildCache`) persisted `<artifact>.whl`/`.tar.gz`, `build-meta.json`, and `build.log` inside `cache/builds/<cache_key>/` (`0o444`/`0o555`), duplicating identical wheel bytes across cache keys (e.g., pure `py3-none-any` builds across Python `3.13` vs `3.14`) and holding persistent internal copies alongside `store/`.

### After (`P3.2b.1` Central Store Only)
```text
                 Package Request
                       |
                       v
              Dependency Resolution
                       |
                       v
             Central Store Lookup (store.find_compatible)
                       |
                +------+------+
                |             |
             FOUND          NOT FOUND
                |             |
                v             v
          Reuse Existing   acquire_temporary_wheel()
          Store Package        (dl-* / wheelbuild-* in cache/tmp/)
                |             |
                |             v
                |      Validate SHA-256 & Wheel Structure
                |             |
                |             v
                |      store.ingest_wheel() -> Register in Store & Commit
                |             |
                |             v
                |      Delete Temporary Wheel + Staging Dir (journal removed)
                |             |
                +------+------+
                       |
                       v
                Link Project to Store (os.symlink)
```

- **Zero persistent archive caches**: Neither `~/.pyshare/cache/builds/` nor `~/.pyshare/cache/wheels/` is created, read, or written. No replacement archive cache (such as content-addressed artifact blobs) was introduced.
- **Standalone `pyshare build`**: Writes validated `.whl`/`.tar.gz` outputs **only** to the user-requested output location (`--out-dir` or `<source>/dist/`), staging internally inside `cache/tmp/build-*` and removing all internal staging directories in `finally`.
- **Unrelated metadata cache preserved**: `MetadataIndex` (`cache/metadata/`) remains solely for dependency-resolution metadata JSON (not `.whl`/`.tar.gz` binary archives) and can be cleaned on demand with `pyshare gc --cache`.

---

## 2. Files Changed

| File | Action | Summary of P3.2b.1 Changes |
|---|---|---|
| `src/pyshare/build_cache.py` | **Deleted** | Removed persistent `BuildCache`, `compute_build_cache_key()`, and cache metadata/log persistence completely. |
| `src/pyshare/config.py` | **Modified** | Removed `wheel_cache_dir` and `build_cache_dir` properties and removed both from `ensure_dirs()`. |
| `src/pyshare/locks.py` | **Reverted to clean base** | Removed `"build_cache": 3` lock level and `build_cache_lock()` (no other subsystem uses it). |
| `src/pyshare/stats.py` | **Reverted to clean base** | Removed `StorageStats.build_cache_bytes` and `_dir_file_bytes(config.build_cache_dir)`. |
| `src/pyshare/journal.py` | **Modified** | Removed `"cache-stage-"` orphan prefix; refactored `remove_owned_tmp_path()` cleanly (`remove_owned_build_path()` delegates to it); added `_ACQUIRE_OWNED_DIR_PREFIXES = ("dl-", "wheelbuild-")` and `_recover_wheel_acquire()` recovery handler. |
| `src/pyshare/resolver.py` | **Modified** | Replaced `acquire_wheel()` (persistent `cache/wheels/` writes/reads) with transactional `@contextmanager def acquire_temporary_wheel(...)`, journaled as `wheel_acquire` and cleaned via `remove_owned_tmp_path()`. |
| `src/pyshare/project.py` | **Modified** | Updated `ProjectManager.install()` and `switch_project_python()` to ingest via `with acquire_temporary_wheel(...) as wheel_path:` so temp wheels are deleted immediately after Store commit/failure. |
| `src/pyshare/build_engine.py` | **Modified** | Removed `BuildCache` lookup/store, `use_cache`, `cache_hit`, `cache_key`, and `cache_path`; switched `_resolve_and_populate_build_env()` to `acquire_temporary_wheel()`. |
| `src/pyshare/gc.py` | **Modified** | Removed `wheel_cache_dir` and `build_cache_dir` cleanup blocks; `include_cache=True` clears `cache/metadata/` cleanly while preserving `_collect_live_tmp_paths()` protection and `errors` reporting. |
| `src/pyshare/python_manager.py` | **Modified** | Fixed `resolve_interpreter_spec(..., register=False)` so read-only `--python` / `.python-version` lookups during `pyshare build` no longer implicitly persist `python_interpreters` DB rows. |
| `src/pyshare/cli.py` | **Modified** | Removed `build_cache_bytes` from `stats`; updated `"Wheel/tmp cache"` label to `"Metadata/tmp cache"` and `gc --cache` help to `"Also clear metadata cache"`; removed `cache_hit`/`cache_key` from `pyshare build` outputs; deprecated `--no-cache` (`argparse.SUPPRESS` + stderr deprecation notice) cleanly; passed `register=False` in `_resolve_build_target()`. |
| `README.md` | **Modified** | Documented `pyshare build`, the Central Store Only principle, and updated the `~/.pyshare/cache/` layout diagram. |
| `tests/test_p3_2b_build_cache_cli.py` | **Updated** | Removed obsolete `BuildCache` hit/corruption assertions; updated CLI/GC/stats tests for Central Store Only while retaining offline `setuptools`, CLI precedence/validation, and `P1-L1` security tests. |
| `tests/test_p3_2b_1_central_store_only.py` | **Created** | Added focused regression tests for Store-first reuse, ABI/variant conflict isolation, deleted Store non-restoration across decoy legacy caches, temporary wheel lifecycle (`dl-*`, `wheelbuild-*`), `wheel_acquire` crash recovery, symlink/unrelated-tmp safety, standalone build behavior, and CLI `--help` accuracy. |

*(Preserved pre-existing untracked docs `docs/P3_2A_POST_FIX_FINAL_ACCEPTANCE_AUDIT.md`, `docs/P3_2B_ARCHITECTURE_AND_FEASIBILITY_AUDIT.md`, `docs/P3_2B_IMPLEMENTATION_REPORT.md`, and `docs/P3_2B_STORE_VS_BUILD_CACHE_ARCHITECTURAL_AUDIT.md` untouched.)*

---

## 3. Removed Persistent Cache Paths and Code

- Deleted module: `src/pyshare/build_cache.py` (`BuildCache`, `BUILD_CACHE_SCHEMA_VERSION`, `BUILD_CACHE_META_FILENAME`, `BUILD_CACHE_LOG_FILENAME`, `compute_build_cache_key()`, `compute_source_digest()`, `build_target_abi_fingerprint()`).
- Removed `PyShareConfig.wheel_cache_dir` (`~/.pyshare/cache/wheels`) and `PyShareConfig.build_cache_dir` (`~/.pyshare/cache/builds`).
- Removed persistent `.whl` read/write paths in `src/pyshare/resolver.py` (`config.wheel_cache_dir / ...`, `os.replace(dl_whl, dest_path)`).
- Removed cache-only lock level `"build_cache"` / `build_cache_lock()`, `"cache-stage-"` orphan prefix, and `StorageStats.build_cache_bytes`.
- **Verified absent from codebase**: `grep -rn -E "build_cache|wheel_cache|BuildCache|compute_build_cache|BUILD_CACHE|cache-stage|acquire_wheel\b" src/` returns zero matches across `.py` source files.

---

## 4. New Temporary Artifact Lifecycle (Code-Verified)

Inspected every filesystem-writing path in `resolver.py`, `project.py`, `build_engine.py`, `store.py`, and `journal.py`:

1. **Local external `--find-links` wheels (`file://`)**:
   - `acquire_temporary_wheel()` verifies SHA-256 (when known) + `validate_wheel()` and yields the caller's existing wheelhouse path **without deleting user files**.
2. **Downloaded wheels (`dl-<uuid12>`) & sdist fallback builds (`wheelbuild-<uuid12>`)**:
   - `TransactionJournal.begin("wheel_acquire", "acquiring", {"download_dir": str(work_dir)})` writes the journal **before** creating `work_dir` inside `config.tmp_dir` (`0o700`).
   - Protected under `locks.gc_shared(operation="wheel_acquire")`.
   - `pip download --only-binary :all:` / `pip wheel` writes strictly into `work_dir` (`config.tmp_dir/dl-*` or `config.tmp_dir/wheelbuild-*`).
   - After checksum + `validate_wheel()`, `journal.advance(tx, "staged", ...)` records staging and yields the temporary `.whl` path to `store.ingest_wheel(wheel_path)`.
   - `store.ingest_wheel()` validates, extracts uncompressed files into `tmp_dir/stage-*`, hardens `0o444`/`0o555`, swaps into `store/<name>/<ver>/<tag_key>/`, and commits SQLite `store_packages`.
   - Immediately upon exiting `with acquire_temporary_wheel(...)` (whether commit succeeded or an error was raised):
     - `remove_owned_tmp_path()` verifies no `..`, checks prefix (`dl-` or `wheelbuild-`), verifies `tmp_dir` containment, opens parent fd with `O_NOFOLLOW`, unlinks symlinks without traversing targets, restores write bits before removing directories, and removes ONLY `work_dir`.
     - Journal entry `wheel_acquire` is committed and removed only when deletion completes cleanly (preserved on `OSError` for `pyshare recover`).
3. **PEP 517 `BuildEngine.build()`**:
   - Task-owned `build-src-*`, `build-env-*`, `build-out-*`, `build-home-*`, and `build-meta-*` live inside `config.tmp_dir`, journaled upfront under `package_build`.
   - Final `.whl`/`.tar.gz` output is atomically published **only** to `final_out_dir` (`--out-dir` or `<source>/dist/`), and `finally` deletes all internal `build-*` staging directories before removing the `package_build` journal. Build stdout/stderr remain in memory only (`BuildResult.stdout` / `stderr`).

---

## 5. Store-First Reuse Evidence

- **Scenario 1 & 2 (Same wheel / unpinned sdist -> Store reuse)**: `ProjectManager.install()` (`src/pyshare/project.py:356-399`) and `switch_project_python()` execute `self.store.find_compatible(..., expected_sha256=rpkg.expected_wheel_sha256, ...)` **before** entering `acquire_temporary_wheel()`. Wheel digests (`rpkg.is_wheel=True`) match against `store_packages.wheel_sha256`; unpinned source distributions (`expected_sdist_sha256=None`) reuse existing verified compatible Store packages cleanly. When an sdist tarball digest is explicitly pinned (`rpkg.expected_sdist_sha256`), PyShare never substitutes an sdist digest as a wheel digest and never blindly treats an unproven Store entry as satisfying the pinned tarball constraint; instead it validates the tarball SHA-256 pre-build inside `acquire_temporary_wheel()` and enforces `wheel_sha256` uniqueness at `store.ingest_wheel()`.
- **Scenario 3 (Different ABI)**: `store.find_compatible()` filters candidates by `is_tag_set_compatible(cand.wheel_tags, env_tags)`. Verified in `test_different_abi_vs_compatible_and_variant_conflict` across `cp313` vs `cp314` wheel tags.
- **Scenario 4 (Different build settings / Store conflicts)**: `store.ingest_wheel()` (`src/pyshare/store.py:180-185`) enforces `UNIQUE(name, version, tag_key)` and raises `StoreError` if another wheel with matching `(name, version, tag_key)` has a different `wheel_sha256`. Standalone `pyshare build` executes fresh builds respecting `-C` settings and target Python without sharing stale cache entries.
- **Scenario 5 (Deliberately deleted Store package)**: Verified in `test_deleted_store_package_not_restored_from_legacy_cache`—even when poisoned legacy `cache/wheels/` and `cache/builds/` files exist on disk, deleting the Store entry forces a real re-acquisition instead of restoring from legacy cache paths.

---

## 6. Transaction and Rollback Guarantees

- Interrupted `wheel_acquire` transactions are recovered cleanly by `recover_pending_transactions()` (`_recover_wheel_acquire` in `src/pyshare/journal.py`), deleting dead-PID `dl-*` / `wheelbuild-*` dirs inside `config.tmp_dir` without following external symlinks (`test_interrupted_acquire_recovery_live_protection_and_symlink_safety`).
- Live active `wheel_acquire` and `package_build` directories remain listed in `_collect_live_tmp_paths(journal.list_entries())`, preventing `run_gc()` and concurrent `recover_pending_transactions()` calls from deleting staging artifacts belonging to active processes.
- All P1 guarantees (`store_ingest` journal, `project_install` rollback, `LockManager` hierarchy `gc(1) < project(2) < store(3) < registry(4)`) remain completely intact.

---

## 7. Standalone `pyshare build` Behavior

- `pyshare build [source]` continues supporting `--wheel` (default), `--sdist`, `--sdist --wheel`, `-o/--out-dir`, `-p/--project`, `--python`, `--no-isolation`, `-C/--config-setting`, `-f/--find-links`, `--no-index`, `-i/--index-url`, `--extra-index-url`, `--resolver`, `-v/--verbose`, and `--json`.
- Target resolution precedence (`--python` > `-p/--project` > `.python-version` > local `pyshare.json` > active base Python) executes strictly read-only relative to SQLite `python_interpreters` and project links (`register=False` fix in `cli.py` and `python_manager.py`).
- Internal build dependencies resolved during `BuildEngine._resolve_and_populate_build_env()` continue reusing/ingesting into `Central Store` via `acquire_temporary_wheel()` (zero persistent wheel copies retained).

---

## 8. CLI Compatibility Decisions

- **`--no-cache` on `pyshare build`**: Retained as a hidden (`help=argparse.SUPPRESS`) deprecated compatibility option so existing automation does not exit with argparse errors; passing `--no-cache` prints a clear notice to `stderr` while keeping `--json` stdout valid, and `pyshare build --help` no longer advertises persistent caching.
- **JSON & console outputs**: Removed `"cache_hit"`, `"cache_key"`, and `"build_cache_bytes"` from CLI JSON and `[cache hit]`/`[cache miss]` labels from console output; console build summary prints `[isolated, sha256=...]` or `[no-isolation, sha256=...]`.
- **`pyshare stats` & `pyshare gc --cache`**: `stats` reports `Metadata/tmp cache` (`cache_bytes`) without non-existent persistent artifact cache fields; `gc --cache` safely cleans `cache/metadata/` alongside `tmp/` without relying on deleted `cache/wheels` or `cache/builds`.

---

## 9. Legacy Cache Inspect-First Maintenance Guidance (Not Executed Here)

Existing installations upgraded from earlier versions may still contain legacy `~/.pyshare/cache/wheels/` or `~/.pyshare/cache/builds/` directories on disk. **P3.2b.1 never reads, writes, or restores packages from these directories** and leaves them completely untouched during development and runtime.

> [!IMPORTANT]
> **`pyshare recover` is NOT a read-only inspection command.** Invoking `pyshare recover` (with or without `--json`) acquires `gc_exclusive`, deletes stale lock files, quarantines corrupt journals, removes orphaned temporary staging directories, and rolls forward or rolls back interrupted Store/project transactions. Never run `pyshare recover` merely to check whether PyShare processes are active.

**Recommended Future Path**: Implement a dedicated maintenance flag (e.g., a bounded `pyshare gc` legacy-cache sub-action using PyShare's own `gc_exclusive` lock and non-traversing `O_NOFOLLOW` removal with `--dry-run` + explicit confirmation) rather than ad-hoc recursive shell commands.

If an administrator must inspect legacy directories manually before such a dedicated command exists, follow this strictly **inspect-first, explicit-confirmation** sequence (never run `chmod -R` or `rm -rf` blindly):

1. **Verify no PyShare process or live transaction is active (read-only)**:
   ```bash
   ls -la ~/.pyshare/registry/journal ~/.pyshare/registry/locks
   pgrep -af "pyshare" || true
   ```
   Abort immediately if any non-empty journal file belongs to a running PID or an active `pyshare` process is running.
2. **Inspect legacy paths, resolved realpaths, symlinks, and permissions (strictly read-only)**:
   ```bash
   for legacy_dir in ~/.pyshare/cache/wheels ~/.pyshare/cache/builds; do
     if [ -L "$legacy_dir" ] || [ -e "$legacy_dir" ]; then
       realpath "$legacy_dir"
       find "$legacy_dir" -maxdepth 4 -type l -ls
       du -sh "$legacy_dir"
     fi
   done
   ```
   Stop and investigate if `$legacy_dir` itself is a symlink or contains unexpected symlinks pointing outside `~/.pyshare/cache/`.
3. **Require explicit operator confirmation** after reviewing the exact resolved paths, file counts, and byte totals above. Do not run automated unconfirmed deletion.
4. **If confirmed and clean** (zero symlinks escaping `~/.pyshare/cache/` and zero active PyShare processes), unlink any leaf files/dirs conservatively without following symlinks (e.g., using a bounded Python non-symlink directory traversal rather than unconditional `chmod -R` / `rm -rf`), then verify environment integrity via read-only `pyshare check && pyshare stats`.

---

## 10. Test Results by Interpreter

All tests ran offline using `$HOME/.pyshare/tmp` and isolated temporary `PYSHARE_HOME` directories:

### Complete Regression Suite (`pytest -q`)

| Interpreter | Python Version | Command | Result | Duration |
|---|---|---|---|---|
| `/home/kali/.pyshare/environments/MCPGeminiVideo/bin/python` | `3.13.15` | `TMPDIR=/home/kali/.pyshare/tmp PYTHONPATH=src ... -m pytest -q` | **127 passed, 0 failed, 1 pre-existing warning** | `41.99s` |
| `/usr/bin/python3` | `3.14.10` | `TMPDIR=/home/kali/.pyshare/tmp PYTHONPATH=src ... -m pytest -q` | **127 passed, 0 failed, 1 pre-existing warning** | `80.58s` |

*(The single warning is the pre-existing `UserWarning: Duplicate name: 'duppkg/__init__.py'` emitted intentionally by `tests/test_p1_failures.py::test_corrupt_and_malicious_wheels_rejected`.)*

*(Note: After adding the final 6-line CLI `--help` check to `tests/test_p3_2b_1_central_store_only.py`, both full 127-test runs passed on both Python `3.13.15` and Python `3.14.10`. Only `README.md` and this documentation report were written subsequently.)*

---

## 11. Remaining Limitations

1. **Live Python 3.10 Interpreter Unavailable**: Host has Python `3.13.15` and `3.14.10` installed; Python `3.10` compatibility (`toml_compat.py` / `tomli>=2`) remains validated through mocked unit tests.
2. **Legacy `pip wheel` inside `acquire_temporary_wheel()` (`P3.2c` scope)**: When `allow_sdist=True` is passed to `install` / `acquire_temporary_wheel()`, sdist builds still run inside temporary `wheelbuild-*` via `pip wheel`; wiring `install --allow-sdist` to the native P3.2a `BuildEngine` remains deferred to `P3.2c`.

---

## 12. Git Status & Production Safety Confirmation

- **Current Branch**: `main`
- **Current HEAD**: `5615a4644ed05be535301972f503b2a45cc66200` (all changes remain uncommitted on working tree; no commit, push, reset, or branch switch performed).
- **Production Safety Verified Read-Only**:
  - `/home/kali/.pyshare-app/` untouched
  - `/home/kali/.local/bin/pyshare` untouched
  - `/home/kali/.pyshare/` store, SQLite `pyshare.db`, legacy caches, `AIENG`, lockfiles, and all registered project environments untouched.

---
*End of Report — Ready for user review before committing, deploying, or starting P3.2c.*
