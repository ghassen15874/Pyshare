# PyShare P3.2b.1 — Targeted Acceptance Fixes Report (`F-01` to `F-04`)

- **Task Phase**: `P3.2b.1` Targeted Acceptance Remediation (Development Only; No Production Deployment)
- **Repository**: `/home/kali/Desktop/Pyshare`
- **Branch / Base HEAD**: `main` @ `5615a4644ed05be535301972f503b2a45cc66200`
- **Audit Reference Preserved Unchanged**: `docs/P3_2B_1_FINAL_SOURCE_LEVEL_ACCEPTANCE_AUDIT.md`

---

## 1. Summary of Findings and Implemented Fixes

| Finding ID | Severity | Status | Summary of Fix |
|---|---|---|---|
| **F-01** | High | **Fixed** | Added `expected_sha256` & `expected_tag_key` checks to `PackageStore.find_compatible()`, preserved conflicting wheelhouse digests in `CompositeArtifactProvider`, and enforced DB `wheel_sha256` + `.pyshare-meta.json` `wheel_sha256` agreement across `ProjectManager.install()`, `ProjectManager.uninstall()`, `BuildEngine._resolve_and_populate_build_env()`, and `resolve_plan()`. |
| **F-02** | High | **Fixed** | Replaced unsafe cleanup instructions in `docs/P3_2B_1_CENTRAL_STORE_ONLY_IMPLEMENTATION_REPORT.md` Section 9 and clarified `pyshare recover` in `README.md`: explicitly documented that `pyshare recover` mutates transaction/lock/Store state, removed unconditional `chmod -R` / `rm -rf`, and required inspect-first verification (locks, journals, processes, resolved realpaths, symlinks) plus explicit operator confirmation (preferring a future dedicated CLI maintenance subcommand). |
| **F-03** | Medium | **Fixed** | Moved `locks.gc_shared` in `acquire_temporary_wheel()` and `BuildEngine.build()` to wrap both journal creation and `finally:` temporary directory cleanup + journal removal; hardened `remove_owned_tmp_path()` using recursive `O_NOFOLLOW`/`O_DIRECTORY` fd traversal (`_rmtree_dir_fd_safe()`); hardened `config.tmp_dir` permissions to `0o700` in `PyShareConfig.ensure_dirs()`. |
| **F-04** | Low | **Fixed** | Unified `ProjectManager.install()` and `ProjectManager.uninstall()` onto shared `ProjectManager._ensure_store_items()`, enforcing post-ingest `is_tag_set_compatible()` validation during `uninstall()` re-resolution without duplicating code. |

---

## 2. Exact Source References & Before / After Behavior

### F-01 — Store-First SHA-256 Integrity
- **`src/pyshare/store.py:142-215` (`PackageStore.find_compatible`)**:
  - **Before**: Selected the best tag-compatible `StorePackageRecord` purely by `(canonical_name, version, env_tags)` and verified extracted files against `.pyshare-meta.json`, ignoring resolved expected wheel SHA-256s.
  - **After**: Accepts optional `expected_sha256` and `expected_tag_key`. Prefers exact `wheel_sha256` matches among tag-compatible candidates; raises `StoreError` immediately if no compatible candidate matches `expected_sha256` while a conflicting entry exists for `(canonical_name, version, expected_tag_key)`; and when `verify=True`, verifies `.pyshare-meta.json["wheel_sha256"]` (when present) matches `expected_sha256` (`IntegrityError` on tampering). When `expected_sha256` is `None` (no hash supplied by resolver/index/adopt), preserves existing `(name, version, env_tags)` semantics cleanly.
- **`src/pyshare/solver.py:140-169` (`CompositeArtifactProvider.get_candidates`)**:
  - **Before**: Always let `StoreArtifactProvider` (`source="store"`) overwrite any candidate with the same `(version, tag_key)` from `WheelhouseArtifactProvider` (`source="wheel"`), masking differing `--find-links` digests before `find_compatible()` ran.
  - **After**: Lets `"store"` deduplicate `(version, tag_key)` only when digests match (or either digest is absent); preserves explicit external wheel candidates whose `wheel_sha256` genuinely differs so downstream Store-first verification detects and rejects conflicts deterministically.
- **Wired Call Sites**:
  - `src/pyshare/project.py:356-399` (`ProjectManager._ensure_store_items`, used by both `install()` and `uninstall()`).
  - `src/pyshare/build_engine.py:211-225` (`BuildEngine._resolve_and_populate_build_env()`).
  - `src/pyshare/resolver.py:368-375` (`resolve_plan()`).

### F-02 — Legacy Cache Cleanup Documentation
- **`docs/P3_2B_1_CENTRAL_STORE_ONLY_IMPLEMENTATION_REPORT.md:143-172` (Section 9)**:
  - **Before**: Advised checking inactive processes via `pyshare recover --json` followed by raw `chmod -R u+rwx` and `rm -rf`.
  - **After**: Explicitly warns that `pyshare recover` mutates state (acquires `gc_exclusive`, removes stale locks, quarantines corrupt journals, deletes orphan tmp dirs, rolls back/forward transactions), recommends a future dedicated `O_NOFOLLOW` CLI maintenance command, and requires read-only process/lock/journal checks, symlink & resolved-path inspection, and explicit operator confirmation.
- **`README.md` (`CLI Reference` & `Storage Principle`)**:
  - **Before**: `pyshare recover` entry did not warn about state mutation and `Storage Principle` omitted legacy dir handling.
  - **After**: Explicitly states `pyshare recover` mutates journal/lock/Store state (not read-only) and clarifies legacy `cache/wheels/` and `cache/builds/` directories are never read or restored.

### F-03 — Temporary Artifact Cleanup, Lock Window & Symlink Hardening
- **`src/pyshare/resolver.py:725-885` (`acquire_temporary_wheel`) & `src/pyshare/build_engine.py:322-628` (`BuildEngine.build`)**:
  - **Before**: `with locks.gc_shared(...)` exited before `finally:` ran `remove_owned_tmp_path()` / `remove_owned_build_path()` and `journal.commit_and_remove(tx)`.
  - **After**: `with locks.gc_shared(...)` wraps journal creation (`tx = journal.begin(...)`), work staging, caller `yield`/`return`, **and** the entire `finally:` cleanup + journal removal. If cleanup raises `OSError`, the `wheel_acquire` / `package_build` journal stays intact on disk (attaching a Python exception note if an active error exists, or raising `WheelError`/`BuildError` cleanly) so `recover_pending_transactions()` can finish cleanup idempotently.
- **`src/pyshare/journal.py:1022-1102` (`_rmtree_dir_fd_safe` & `remove_owned_tmp_path`)**:
  - **Before**: Closed `dir_fd` (`O_NOFOLLOW`) after `os.fchmod(dir_fd, 0o700)` and delegated recursive cleanup to path-based `make_writable_recursive()` / `os.walk()` / `shutil.rmtree(verified_target)`.
  - **After**: Keeps traversal strictly fd-relative from `parent_fd` downward via `_rmtree_dir_fd_safe(dir_fd)` using `O_RDONLY | O_DIRECTORY | O_NOFOLLOW` + `os.fchmod(..., 0o700)` on every subdirectory and `os.lstat` + `os.unlink`/`os.rmdir(..., dir_fd=...)`, never reopening paths by string or traversing symlinks at any tree depth.
- **`src/pyshare/config.py:76-80` (`PyShareConfig.ensure_dirs`)**:
  - **After**: Adds `self.tmp_dir` to the `0o700` private-directory permission hardening list alongside `locks_dir` and `journal_dir`.

### F-04 — Uninstall Tag Compatibility
- **`src/pyshare/project.py:356-399`, `805-845`**:
  - **Before**: `ProjectManager.uninstall()` duplicated `install()`'s Store-first acquisition loop without post-ingest `is_tag_set_compatible()`.
  - **After**: Both `install()` and `uninstall()` call shared `ProjectManager._ensure_store_items()`, guaranteeing incompatible wheels raise `CompatibilityError` cleanly before `_apply_project_packages()` modifies project packages, manifest, or lockfile.

---

## 3. Transaction, Recovery & Lock Ordering Analysis

- **Lock Hierarchy**: `_LOCK_LEVELS = {"gc": 1, "project": 2, "store": 3, "registry": 4}` (`src/pyshare/locks.py:24-29`).
  - `ProjectManager.install()` / `uninstall()` acquire `gc_shared(1)` -> `project_lock(2)` -> `acquire_temporary_wheel()` (re-enters `gc_shared(1)` via same-lock `SH` shortcut in `locks.py:187-191`) -> `store_entry_lock(3)` -> SQLite WAL `transaction()`.
  - `BuildEngine.build()` runs non-blocking pre-recovery (`wait_for_lock=False`), then acquires `gc_shared(1)` -> `_resolve_and_populate_build_env()` -> `acquire_temporary_wheel()` (re-entrant `gc_shared(1)`) -> `store_entry_lock(3)`.
  - `run_gc()` acquires `gc_exclusive(1)`, blocking cleanly while any install, build, or cleanup holds `gc_shared(1)`.
- **Crash Windows Covered**:
  - Crash before `work_dir` creation -> `_recover_wheel_acquire()` removes journal idempotently.
  - Crash after `store.ingest_wheel()` commits DB + Store entry, before `dl-*`/`wheelbuild-*` cleanup -> `_recover_wheel_acquire()` removes dead staging dir & journal while preserving the verified Store package intact.
  - Crash or `PermissionError` during `finally:` cleanup -> `wheel_acquire` journal stays on disk with PID/boot identity for subsequent recovery.

---

## 4. Remaining Limitations

1. **Path resolution prior to `parent_fd` (`remove_owned_tmp_path`)**: Computing `tmp_root = tmp_dir.resolve()` and `parent_resolved = candidate.parent.resolve()` before `_open_dir_nofollow(parent_resolved)` still assumes an ancestor above `tmp_dir` is not maliciously swapped concurrently on POSIX filesystems where `realpath` -> `open` cannot be a single atomic syscall without `openat` from `/`. Enforcing `0o700` on `tmp_dir` mitigates same-host multi-user races.
2. **Expected hash optionality (`F-01` Requirement 8)**: When resolution omits `rpkg.sha256` (e.g., adopted/legacy records or hashless resolution reports), Store-first reuse validates `.pyshare-meta.json` extracted file digests against disk files, rather than verifying an external index wheel SHA-256.
3. **Host Python 3.10**: Host carries Python `3.13.15` and `3.14.10`; Python `>= 3.10` `tomli` compatibility remains tested via unit mocks.

---

## 5. New Regression Tests Added (`tests/test_p3_2b_1_central_store_only.py`)

Added `lines 429-705`:
1. **`test_f01_store_first_sha256_integrity_and_lockfile_enforcement`**: Matching hash reuses Store; mismatched wheelhouse (`wh_b`) raises `StoreError` in both `pm.install()` and `BuildEngine.build()` without altering existing Store files; `expected_sha256=None` preserves existing semantics; tampered `.pyshare-meta.json["wheel_sha256"]` raises `IntegrityError`; tampered lockfile and re-signed mismatched lockfile both raise `LockfileError`.
2. **`test_f03_post_commit_crash_recovery_concurrent_gc_and_nested_symlink_safety`**: Verifies `tmp_dir` is `0o700`; simulates crash post-`store.ingest_wheel()` commit and verifies recovery cleans `dl-*` + journal while preserving Store package; spawns a concurrent thread probing `gc_exclusive(blocking=False)` during `acquire_temporary_wheel()`'s `finally` cleanup to prove `gc_shared` protection holds through cleanup; verifies nested `0o555` + symlinked `dl-*` tree removal leaves external symlink targets intact; verifies cleanup `PermissionError` retains `wheel_acquire` journal for recovery.
3. **`test_f04_uninstall_tag_compatibility_and_file_url_safety`**: Verifies external `file://` wheels stay untouched (matching SHA-256 & inode); verifies missing `file://` wheel fails cleanly with empty `tmp_dir`; verifies `pm.uninstall()` rejects ABI-incompatible remaining dependency tags (`CompatibilityError`) without mutating existing project packages.

---

## 6. Test Execution Results (After Final Code & Test Edits)

### Focused Suites (`55 passed, 1 warning`)
Command pattern (`TMPDIR=/home/kali/.pyshare/tmp PYTHONPATH=src <python> -m pytest -q tests/test_p3_2b_1_central_store_only.py tests/test_p3_2b_build_cache_cli.py tests/test_p3_2a_security_fixes.py tests/test_p3_2a_build_core.py tests/test_p1_failures.py tests/test_p1_concurrency.py tests/test_p2_dependency_engine.py`):

| Interpreter | Version | Passed | Failed | Warnings | Duration |
|---|---|---:|---:|---:|---:|
| `/home/kali/.pyshare/environments/MCPGeminiVideo/bin/python` | `3.13.15` | **55** | **0** | 1 *(pre-existing `duppkg` zipfile test warning)* | `24.74s` |
| `/usr/bin/python3` | `3.14.10` | **55** | **0** | 1 *(pre-existing `duppkg` zipfile test warning)* | `21.14s` |

### Complete Regression Suite (`130 passed, 1 warning`)
Command pattern (`TMPDIR=/home/kali/.pyshare/tmp PYTHONPATH=src <python> -m pytest -q`):

| Interpreter | Version | Passed | Failed | Warnings | Duration |
|---|---|---:|---:|---:|---:|
| `/home/kali/.pyshare/environments/MCPGeminiVideo/bin/python` | `3.13.15` | **130** | **0** | 1 *(pre-existing `duppkg` zipfile test warning)* | `36.90s` |
| `/usr/bin/python3` | `3.14.10` | **130** | **0** | 1 *(pre-existing `duppkg` zipfile test warning)* | `73.59s` |

---

## 7. Git Status & Safety Confirmation

- **Branch / Base HEAD**: `main` @ `5615a4644ed05be535301972f503b2a45cc66200` (uncommitted working tree preserved; no commit, push, reset, or deployment executed).
- **Modified tracked files**: `README.md`, `src/pyshare/build_engine.py`, `src/pyshare/cli.py`, `src/pyshare/config.py`, `src/pyshare/gc.py`, `src/pyshare/journal.py`, `src/pyshare/project.py`, `src/pyshare/python_manager.py`, `src/pyshare/resolver.py`, `src/pyshare/sdist.py`, `src/pyshare/solver.py`, `src/pyshare/store.py` (`src/pyshare/build_cache.py` remains removed).
- **Untracked reports & tests**: `docs/P3_2A_POST_FIX_FINAL_ACCEPTANCE_AUDIT.md`, `docs/P3_2B_1_CENTRAL_STORE_ONLY_IMPLEMENTATION_REPORT.md`, `docs/P3_2B_1_FINAL_SOURCE_LEVEL_ACCEPTANCE_AUDIT.md`, `docs/P3_2B_1_TARGETED_ACCEPTANCE_FIXES_REPORT.md`, `docs/P3_2B_ARCHITECTURE_AND_FEASIBILITY_AUDIT.md`, `docs/P3_2B_IMPLEMENTATION_REPORT.md`, `docs/P3_2B_STORE_VS_BUILD_CACHE_ARCHITECTURAL_AUDIT.md`, `tests/test_p3_2b_1_central_store_only.py`, `tests/test_p3_2b_build_cache_cli.py`.
- **Production & real user data untouched**: `/home/kali/.pyshare-app`, `/home/kali/.local/bin/pyshare`, `/home/kali/.pyshare`, SQLite registry, legacy caches, `AIENG`, lockfiles, and all existing project environments were not modified.

---
*End of Targeted Acceptance Fixes Report — Stopping here and awaiting explicit review/authorization.*
