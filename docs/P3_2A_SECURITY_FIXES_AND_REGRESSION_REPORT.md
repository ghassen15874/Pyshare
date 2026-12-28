# PyShare P3.2a — Security Fixes (F-01 to F-06) & Regression Report

**Status**: Fixes Implemented, Verified & Committed (Development Only — No Production Deployment)  
**Baseline Reviewed Commit**: `8e2352238330dae20df7161fcd7d067fc39efdc9`  
**Prior Review Reference**: `docs/P3_2A_FINAL_SECURITY_AND_CORRECTNESS_REVIEW.md`  
**Production Safety**: `/home/kali/.pyshare-app/`, `/home/kali/.local/bin/pyshare`, `~/.pyshare/` central store, registry, project environments, lockfiles, and `AIENG` remain completely untouched.

---

## 1. Resolution Summary (F-01 to F-06)

| Finding | Severity | Status | Primary Source Modules Modified |
|---|---|---|---|
| **F-01** Archive Symlink-Ancestor Bypass & Implicit Dir Collisions | High | **Fixed & Tested** | `src/pyshare/sdist.py` |
| **F-02** Unbounded Zip Symlink Read & Raw Decompression Exceptions | Medium | **Fixed & Tested** | `src/pyshare/sdist.py` |
| **F-03** Early Worker Exit `BrokenPipeError` & Control FD Inheritance | Medium | **Fixed & Tested** | `src/pyshare/pep517.py`, `src/pyshare/_pep517_worker.py` |
| **F-04** Concurrent Build Startup `gc_exclusive` Contention | Medium | **Fixed & Tested** | `src/pyshare/locks.py`, `src/pyshare/journal.py`, `src/pyshare/build_engine.py` |
| **F-05** Symlink-Safe Journal Recovery Cleanup | Low | **Fixed & Tested** | `src/pyshare/journal.py` |
| **F-06** Read-Only Owned Build Cleanup & Exception Preservation | Low | **Fixed & Tested** | `src/pyshare/journal.py`, `src/pyshare/build_engine.py` |

---

## 2. Root Cause & Exact Changes per Finding

### F-01 — Archive Symlink-Ancestor Bypass & Ordering Attacks
- **Root Cause**: `_check_ancestor_not_symlink` evaluated `symlinks` sequentially during iteration instead of over the full archive, implicit parent directories created by `mkdir` were omitted from `explicit_kinds`, and `_check_symlink_chains` did not evaluate multi-segment symlink prefixes or `symlink/..` collapses.
- **Code Changes** (`src/pyshare/sdist.py`):
  - `_extract_tar_safe` and `_extract_zip_safe` now collect all normalized entries first, strip any single top-level wrapper, populate `explicit_kinds` and `implicit_dirs` completely, and validate all structural invariants via `_validate_archive_graph()` **before** creating any files.
  - Added `_resolve_symlink_target_in_table()` evaluating targets segment-by-segment across all archive symlinks (catching multi-segment prefixes, delayed escapes like `d1/d2/d3/l1/../../outside`, and cycles bounded by `MAX_SYMLINK_HOPS = 8`).
  - Pass 2 extracts strictly in phase order (`dirs -> regular files -> hardlinks -> symlinks`) using `_ensure_dir_nofollow()` and `_open_regular_file_nofollow()` (`O_NOFOLLOW | O_EXCL`) so symlinks never exist while directories or files are written.

### F-02 — Zip Symlink Memory Exhaustion & Normalized Archive Exceptions
- **Root Cause**: `_extract_zip_safe` relied on spoofable `ZipInfo.file_size` before calling `zf.read(info)`, and archive member parsing/decompression errors outside `open()` raised raw stdlib exceptions (`TarError`, `BadZipFile`, `zlib.error`, `UnicodeDecodeError`).
- **Code Changes** (`src/pyshare/sdist.py`):
  - Bounded zip symlink reads using `with zf.open(info, "r") as sf: raw_sym = sf.read(MAX_SYMLINK_TARGET_BYTES + 1)`, rejecting payloads exceeding `4096` actual decompressed bytes independently of `info.file_size`.
  - Normalized `_ARCHIVE_READ_ERRORS` (`tarfile.TarError`, `zipfile.BadZipFile`, `zlib.error`, `lzma.LZMAError`, `EOFError`, `OSError`) and `UnicodeDecodeError` in `extract_sdist_safe()`, `_extract_tar_safe()`, `_extract_zip_safe()`, and `_stream_copy_bounded()` into `SdistError(...) from exc` without catching `BaseException`.

### F-03 — Worker Early Exit (`BrokenPipeError`) & Control FD Inheritance
- **Root Cause**: `run_pep517_hook()` did not catch `BrokenPipeError` when writing large requests to a prematurely exited child process (skipping `proc.communicate()` and diagnostics), and `_pep517_worker.py` left `control_fd` inheritable (`FD_CLOEXEC` unset) before executing backend code.
- **Code Changes**:
  - `src/pyshare/_pep517_worker.py` (`main`): Immediately calls `os.set_inheritable(fd, False)` for both `args.request_fd` and `args.control_fd` before loading or invoking any backend hook, and closes `control_fd` on control write failure.
  - `src/pyshare/pep517.py` (`run_pep517_hook`): Catches `BrokenPipeError`/`OSError` on request-pipe writes cleanly, always closes all parent pipe descriptors, reaps `proc` in `finally` (process-group `SIGKILL` + `wait` if still alive), and raises `BuildBackendError` preserving `returncode`, `stdout`, and `stderr`.

### F-04 — Concurrent Build Startup `gc_exclusive` Contention
- **Root Cause**: `BuildEngine.build()` called blocking `recover_pending_transactions()`, which acquired `locks.gc_exclusive` whenever any active `build-*` directory or journal existed in `config.tmp_dir` / `journal_dir`, stalling concurrent builds behind `gc_shared` holders.
- **Code Changes**:
  - `src/pyshare/locks.py`: Added `blocking: bool = True` to `LockManager.acquire()` and `LockManager.gc_exclusive()` while preserving `_LOCK_LEVELS` (`gc=1 < project=2 < store=3 < registry=4`) and lock-order checks unchanged.
  - `src/pyshare/journal.py`: Added `_entry_is_owned_by_live_process()`, `_collect_live_tmp_paths()`, and lock-free pre-flight `_has_recoverable_work()` (snapshotting `tmp_dir` *before* listing `journal_dir` so live tasks with pre-persisted journals are recognized); updated `recover_pending_transactions(..., wait_for_lock: bool = True)` to skip locking when only live transactions exist and catch `LockTimeoutError` gracefully when `wait_for_lock=False`.
  - `src/pyshare/build_engine.py`: Switched startup recovery to `recover_pending_transactions(self.config, self.db, wait_for_lock=False)`. Concurrent builds no longer serialize on `gc_exclusive`, live transactions are never deleted, and idle/stale recovery still runs atomically under `gc_exclusive`.

### F-05 — Symlink-Safe Journal Recovery Cleanup
- **Root Cause**: `_recover_package_build()` validated `candidate.resolve()` rather than `candidate.parent.resolve()`, allowing an out-of-scope symlink pointing into `tmp_dir` to pass validation.
- **Code Changes** (`src/pyshare/journal.py`):
  - Added shared `remove_owned_build_path(tmp_dir, candidate, ignore_errors=...)` checking lexical `..` rejection, `_BUILD_OWNED_DIR_PREFIXES`, `candidate.parent.resolve()` inside `tmp_dir.resolve()`, and opening parent/target with `O_DIRECTORY | O_NOFOLLOW` + `os.lstat(..., dir_fd=parent_fd)` so external symlinks are rejected and owned symlinks are unlinked without touching external targets.
  - Updated `_recover_package_build()` to delegate to `remove_owned_build_path()`.

### F-06 — Read-Only Owned Build Directory Cleanup & Non-Masking Exceptions
- **Root Cause**: `BuildEngine.build()` `finally` ran raw `shutil.rmtree(d)`, failing on `0400`/`0555` backend staging artifacts.
- **Code Changes** (`src/pyshare/journal.py`, `src/pyshare/build_engine.py`):
  - `remove_owned_build_path()` verifies root directory non-symlink identity atomically via `O_NOFOLLOW`, `fchmod(0o700)`, chmods nested non-symlink dirs cleanly (`is_symlink()` checked), reuses `wheel.make_writable_recursive()`, and removes via `shutil.rmtree()`.
  - `BuildEngine.build()` `finally` calls `remove_owned_build_path(..., ignore_errors=False)` and preserves any in-flight primary build exception (`add_note` on Python 3.11+, never masking the primary failure) while leaving `package_build` journal intact if cleanup fails.

---

## 3. Regression Tests Added & Execution Results

Added `tests/test_p3_2a_security_fixes.py` (9 comprehensive regression test functions covering F-01..F-06, cross-version `3.13 <-> 3.14` builds, ABI mismatch rejection, `need_rebuild=True` dynamic build dependencies, and mocked Python 3.10 `tomli` compatibility).

### Stage A — Focused Security Regressions (`tests/test_p3_2a_security_fixes.py`)

| Interpreter | Version | Tests | Result | Duration |
|---|---|---|---|---|
| `/home/kali/.pyshare/environments/MCPGeminiVideo/bin/python` | `3.13.15` | `9` | **9 passed, 0 failed** | `2.71s` |
| `/usr/bin/python3` | `3.14.10` | `9` | **9 passed, 0 failed** | `3.06s` |

Test functions verified:
- `test_f01_tar_and_zip_order_independent_conflicts_and_symlink_escapes`
- `test_f02_zip_symlink_bounds_and_corrupt_archives_raise_sdist_error`
- `test_f03_worker_early_exit_broken_pipe_and_control_fd_cloexec`
- `test_f04_concurrent_builds_overlap_and_preserve_live_recovery`
- `test_f04_concurrent_gc_and_simultaneous_stale_recovery`
- `test_f04_build_concurrent_with_gc_collect`
- `test_f05_symlink_safe_journal_recovery_cleanup`
- `test_f06_readonly_owned_cleanup_and_non_masking_failure`
- `test_cross_version_build_abi_mismatch_and_dynamic_env_rebuild`

### Stage B — Existing P3.2a Core Suite (`tests/test_p3_2a_build_core.py`)

| Interpreter | Version | Tests | Result | Duration |
|---|---|---|---|---|
| `/home/kali/.pyshare/environments/MCPGeminiVideo/bin/python` | `3.13.15` | `11` | **11 passed, 0 failed** | `2.64s` |
| `/usr/bin/python3` | `3.14.10` | `11` | **11 passed, 0 failed** | `3.29s` |

### Stage C — Complete Regression Suite (`pytest -q`)

| Interpreter | Version | Total Tests | Result | Duration |
|---|---|---|---|---|
| `/home/kali/.pyshare/environments/MCPGeminiVideo/bin/python` | `3.13.15` | `117` | **117 passed, 0 failed, 1 warning** | `34.47s` |
| `/usr/bin/python3` | `3.14.10` | `117` | **117 passed, 0 failed, 1 warning** | `42.39s` |

*(The single warning is the pre-existing intentional `UserWarning: Duplicate name: 'duppkg/__init__.py'` in `tests/test_p1_failures.py::test_corrupt_and_malicious_wheels_rejected`.)*

---

## 4. Cross-Version, Process & Filesystem Safety Verification

- **Cross-Version & ABI**: Verified running under Python `3.13.15` targeting `/usr/bin/python3` (`3.14.10`), and running under `/usr/bin/python3` (`3.14.10`) targeting Python `3.13.15`, producing exact target ABI tags (`cp314`/`cp313`) and rejecting mismatched ABI wheels (`CompatibilityError`, zero partial artifacts copied to `out_dir`).
- **Process Cleanup**: Verified timeout process-group kill (`SIGKILL` via `os.killpg`) reaps worker and grandchild sleep processes; early wrapper exit with large request triggers `BrokenPipeError` cleanly without zombie children; child subprocesses spawned by backend hold no `pipe:` FD matching worker `control_fd`.
- **Filesystem & Target Isolation**: Verified `0400`/`0555`/`0444` task dirs and internal symlinks clean safely while leaving external symlink targets and unrelated `config.tmp_dir` directories untouched. Verified target project environments and `store_packages` receive zero partial build registrations.
- **Production Integrity**: Confirmed `/home/kali/.pyshare-app/`, `/home/kali/.local/bin/pyshare`, `~/.pyshare/` registry/store/environments, lockfiles, and `AIENG` were not modified.

---

## 5. Remaining Limitations

1. **Live Python 3.10 Binary Unavailable**: Host provides Python `3.13.15` and `3.14.10`; the Python 3.10 `tomli>=2.0` selection path remains verified via mocked unit tests (`select_toml_backend(version_info=(3, 10, 14), ...)`).
2. **Non-Sandboxed Subprocess Execution**: As scoped in `docs/P3_2_BUILD_ENGINE_ARCHITECTURE_AUDIT.md`, PEP 517 backend hooks execute in sanitized Python `-I` venvs rather than OS containers.
