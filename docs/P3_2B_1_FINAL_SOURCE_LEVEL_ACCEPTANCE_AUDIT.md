# PyShare P3.2b.1 — Final Source-Level Acceptance Audit

- **Audit Type**: Strictly Read-Only, Source-Level Acceptance Audit
- **Repository**: `/home/kali/Desktop/Pyshare`
- **Branch / Base HEAD**: `main` @ `5615a4644ed05be535301972f503b2a45cc66200`
- **Implementation Report Reviewed**: `docs/P3_2B_1_CENTRAL_STORE_ONLY_IMPLEMENTATION_REPORT.md`
- **Independent Verification Basis**: Line-by-line source inspection, full-repository pattern audit, Git diff/status inspection, and independent dual-interpreter regression execution under isolated temporary `PYSHARE_HOME` directories.

---

## 1. Executive Verdict

### **ACCEPT WITH CONDITIONS**

The P3.2b.1 refactoring successfully eliminates persistent internal archive caches (`cache/builds/`, `cache/wheels/`, `BuildCache`), cleanly implements journaled temporary wheel acquisition (`acquire_temporary_wheel()`), preserves standalone `pyshare build` isolation (`register=False`), maintains lock hierarchy safety, and passes the complete offline regression suite independently under both **Python `3.13.15` (`127 passed, 0 failed, 1 intentional warning`)** and **Python `3.14.10` (`127 passed, 0 failed, 1 intentional warning`)**.

However, full source-level inspection identified **two High-severity** and **two Medium/Low-severity** conditions that should be resolved before considering P3.2b.1 ready for P3.2c/production promotion:

1. **[High] Store-first lookup (`find_compatible()`) ignores resolved `wheel_sha256` and source/build provenance** in `ProjectManager.install()`, `ProjectManager.uninstall()`, and `BuildEngine._resolve_and_populate_build_env()` — silently reusing an existing `(name, version, tag_key)` Store entry even when `ResolvedPackage.sha256` explicitly differs (`F-01`).
2. **[High] Legacy cache cleanup guidance in `docs/P3_2B_1_CENTRAL_STORE_ONLY_IMPLEMENTATION_REPORT.md` Section 9 is unsafe**: it instructs admins to run `pyshare recover --json` to "check" for active processes (despite `recover` being a mutating recovery command) followed by unguarded `chmod -R u+rwx` / `rm -rf` (`F-02`).

*(Note: This audit is strictly read-only; no source, test, config, or existing documentation files were modified to fix these findings.)*

---

## 2. Scope and Read-Only Safety Confirmation

### Verified Repository & Production Baseline
- **Branch / HEAD**: `main` @ `5615a4644ed05be535301972f503b2a45cc66200` (unchanged).
- **Zero existing files edited**: All uncommitted/untracked P3.2b.1 source, test, and doc files were preserved byte-identical (`src/pyshare/build_cache.py` remains deleted).
- **Zero side effects on Production or User Data**:
  - `/home/kali/.pyshare-app/` untouched
  - `/home/kali/.local/bin/pyshare` untouched
  - `/home/kali/.pyshare/` Store, `pyshare.db`, legacy caches, `AIENG`, lockfiles, and all existing project environments untouched.
  - `pyshare recover` was **NOT** run against any real home directory.
- **Only deliverable created by this audit**: `docs/P3_2B_1_FINAL_SOURCE_LEVEL_ACCEPTANCE_AUDIT.md`.

### Independent Regression Run Executed During This Audit
Using existing PyShare interpreters and isolated temporary directories (`TMPDIR=/home/kali/.pyshare/tmp`, `PYSHARE_HOME` per-test under pytest `basetemp`):
- `/home/kali/.pyshare/environments/MCPGeminiVideo/bin/python` (`3.13.15`): **`127 passed, 1 warning in 93.01s`**
- `/usr/bin/python3` (`3.14.10`): **`127 passed, 1 warning in 72.32s`**

*(The single warning is the pre-existing intentional `UserWarning: Duplicate name: 'duppkg/__init__.py'` from `tests/test_p1_failures.py::test_corrupt_and_malicious_wheels_rejected`.)*

---

## 3. Findings Summary Table

| ID | Severity | Area | Summary | Exact Source Location |
|---|---|---|---|---|
| **F-01** | **High** | Area D (Store Integrity) | `store.find_compatible()` ignores resolved `rpkg.sha256` and source/build provenance during `install()`, `uninstall()`, and `BuildEngine` build-dep resolution; a wheelhouse/index SHA-256 mismatch is silently masked by prior Store entry reuse. | `src/pyshare/project.py:441-447`, `822-828`; `src/pyshare/build_engine.py:217-225`; `src/pyshare/store.py:145-169` |
| **F-02** | **High** | Area G (Cleanup Doc) | Report Section 9 treats mutating `pyshare recover --json` as a read-only active-process check and prescribes raw `chmod -R` + `rm -rf` without symlink/lock checks or explicit user confirmation. | `docs/P3_2B_1_CENTRAL_STORE_ONLY_IMPLEMENTATION_REPORT.md:145-169`; `src/pyshare/cli.py:437-440` |
| **F-03** | **Medium** | Area A/B/C (Cleanup Window) | `acquire_temporary_wheel()` releases `locks.gc_shared` before `finally:` calls `remove_owned_tmp_path()`; `remove_owned_tmp_path()` closes `dir_fd` before path-based `make_writable_recursive`/`shutil.rmtree`; `tmp_dir` lacks `0o700` permission hardening. | `src/pyshare/resolver.py:766-880`; `src/pyshare/journal.py:1061-1085`; `src/pyshare/config.py:79-83` |
| **F-04** | **Low** | Area D (`uninstall`) | `ProjectManager.uninstall()` re-acquires missing remaining dependencies without the post-ingest `is_tag_set_compatible()` check that `ProjectManager.install()` enforces. | `src/pyshare/project.py:828-841` (cf. `459-468`) |
| **F-05** | **Low** | Area A/D/B (Tests) | Missing tests for: crash right after `store.ingest_wheel()` commit prior to `dl-*` deletion; non-deletion of external `file://` wheels; SHA-256 mismatch between `ResolvedPackage.sha256` and pre-existing Store entry; missing `file://` wheel fallback error path. | `tests/test_p3_2b_1_central_store_only.py` |
| **I-01** | **Informational** | Area E (Caches) | Zero persistent `.whl`/`.tar.gz` cache paths remain in `src/`. `cache/metadata/` (`MetadataIndex`) stores small JSON dependency metadata only. | `src/pyshare/metadata.py:443-525` |

---

## 4. Transaction and Recovery Analysis (Areas A & B)

### 4.1 `acquire_temporary_wheel()` Trace (`src/pyshare/resolver.py:719-880`)
1. **External `file://` wheelhouse files (`lines 739-747`)**:
   - Checks `parsed_url.scheme == "file" and pkg.is_wheel` and `local_path.is_file()`.
   - Verifies `compute_sha256(local_path) != pkg.sha256` (if `pkg.sha256` set) and calls `validate_wheel(local_path)` **before** yielding `local_path`.
   - Returns without deleting `local_path`: **caller-owned `--find-links` / `file://` wheels are never deleted or modified.**
   - *(Note: if `local_path` does not exist on disk, execution falls through to lines 770+ passing `file://...` to `pip download --dest <dl_dir>`, which fails and cleans `<dl_dir>` safely.)*
2. **Pre-directory journaling (`lines 754-764`)**:
   - `tx = journal.begin("wheel_acquire", "acquiring", {"name": pkg.name, "version": pkg.version, "download_dir": str(work_dir)})` writes and fsyncs the journal (`0o600`) **before** `work_dir` is created (`line 767`), with `pid`, `proc_starttime`, and `boot_id`.
3. **Owned staging directory isolation (`lines 753, 766-855`)**:
   - `work_dir` uses prefix `"dl-"` or `"wheelbuild-"` strictly inside `config.tmp_dir` with mode `0o700`.
   - Both `pip download --dest` and `pip wheel --wheel-dir` write exclusively into `work_dir`; single `.whl` count is asserted (`len == 1`); `pkg.sha256` (for downloads) and `validate_wheel()` run **before** yielding the wheel to `store.ingest_wheel()`.
   - Journal advances cleanly to `"staged"` (`lines 807`, `854`) before yielding to caller.
4. **Cleanup semantics (`lines 856-880`)**:
   - On normal exit after `store.ingest_wheel()` commits, **and** on exception (failed download, failed validation, `StoreError`), `finally:` runs `remove_owned_tmp_path(config.tmp_dir, work_dir, prefixes=("dl-", "wheelbuild-"), ignore_errors=False)`.
   - Only when `removed` is `True` does `journal.commit_and_remove(tx)` delete the journal (`line 870`). On `OSError`, the `wheel_acquire` journal stays intact on disk and attaches a note via `add_note` if an upstream exception is active, or raises `WheelError` otherwise.

### 4.2 Explicit Crash-Window Analysis (Between `store.ingest_wheel()` Commit and Cleanup Completion)
Trace if `SIGKILL` occurs right after `store.ingest_wheel()` (`src/pyshare/store.py:230-232`) commits DB & Store entry, before `acquire_temporary_wheel()` completes `finally:` (`src/pyshare/resolver.py:856-879`):
- **State on disk**:
  - `store/<name>/<version>/<tag_key>/` is complete, `0o444`/`0o555`-hardened, and registered in `store_packages` (`store_ingest` journal already removed at `store.py:231`).
  - `cache/tmp/dl-<id>/` (or `wheelbuild-<id>/`) and `registry/journal/wheel_acquire-<id>.json` remain on disk.
- **Recovery behavior**:
  - Next operation invokes `recover_pending_transactions()`, which sees dead PID in `wheel_acquire-<id>.json` and calls `_recover_wheel_acquire()` (`src/pyshare/journal.py:1115-1152`).
  - `_recover_wheel_acquire()` verifies `download_dir` matches prefix `dl-`/`wheelbuild-` and `config.tmp_dir` containment, deletes ONLY the temporary download/build directory, leaves `store/` untouched, and removes the journal.
  - Running `_recover_wheel_acquire()` repeatedly or after missing `work_dir` is cleanly idempotent (`FileNotFoundError -> returns (True, True)` at `journal.py:1054-1055`).

### 4.3 Security & Race Analysis (`remove_owned_tmp_path` & `_collect_live_tmp_paths`)
- **Verified protections (`src/pyshare/journal.py:1019-1097`)**:
  - Rejects `NUL` bytes, `".."` path components, and any basename not starting with allowed prefixes (`("dl-", "wheelbuild-")` or `("build-src-", ...)`).
  - Resolves `candidate.parent.resolve()` against `tmp_dir.resolve()` and opens `parent_fd` with `O_RDONLY | O_DIRECTORY | O_NOFOLLOW`.
  - Uses `os.lstat(name, dir_fd=parent_fd)` and `os.unlink(name, dir_fd=parent_fd)` for symlinks/files—so an archive/link like `dl-evil -> /external` is **unlinked without traversing into `/external`**.
  - `_entry_is_owned_by_live_process()` validates `(pid, proc_starttime, boot_id)` (`journal.py:267-279`, `recover_locked` `lines 382-395`) and `_collect_live_tmp_paths()` (`lines 282-295`) includes `download_dir`, `stage_dir`, `trash_path`, and `owned_dirs`, protecting active concurrent installs/builds from GC and recovery (unless operator explicitly passes `recover --force`).
- **Residual Race / Hardening Note (`[F-03]`)**:
  1. In `acquire_temporary_wheel()` (`resolver.py:766-856`) and `BuildEngine.build()` (`build_engine.py:322-598`), `locks.gc_shared` exits before the `finally:` deletion block begins. Live-PID journal detection prevents normal `gc`/`recover` interference, though `recover --force` could race if invoked manually.
  2. In `remove_owned_tmp_path()` (`journal.py:1061-1083`), `dir_fd` (`O_NOFOLLOW`) is opened to run `os.fchmod(dir_fd, 0o700)` and then closed immediately (`line 1070`), after which `make_writable_recursive(verified_target)`, `os.walk`, and `shutil.rmtree(verified_target)` operate by path name. Python 3.13/3.14 `shutil.rmtree` uses fd-safe traversal internally (`_rmtree_safe_fd`), whereas `make_writable_recursive()` / the initial path open could be affected in a hostile shared directory race; additionally `PyShareConfig.ensure_dirs()` (`config.py:79-83`) sets `0o700` on `locks_dir` and `journal_dir`, not `tmp_dir`.

---

## 5. Lock Hierarchy and Concurrency Analysis (Area C)

Verified `_LOCK_LEVELS` (`src/pyshare/locks.py:24-29`):
```python
_LOCK_LEVELS = {
    "gc": 1,
    "project": 2,
    "store": 3,
    "registry": 4,
}
```
Lock traces across all audited call chains:
- **`ProjectManager.install()`**: `gc_shared (1)` -> `project_lock (2)` -> `[optional] acquire_temporary_wheel -> gc_shared (1, re-entrant same-lock shortcut at locks.py:187-191)` -> `store.ingest_wheel -> store_entry_lock (3)` -> SQLite WAL `transaction()`. Strictly monotonic + valid re-entrant same-mode `SH` reuse.
- **`BuildEngine.build()`**: non-blocking pre-recovery (`gc_exclusive` only if `_has_recoverable_work()`) -> `gc_shared (1)` -> `_resolve_and_populate_build_env -> acquire_temporary_wheel -> gc_shared (1, re-entrant)` -> `store.ingest_wheel -> store_entry_lock (3)` -> `registry` SQLite WAL. Strictly ordered.
- **`run_gc()`**: `gc_exclusive (1)` -> `recover_pending_transactions(..., acquire_lock=False)` -> `store.remove_unused_entry -> store_entry_lock (3)`. Never conflicts with active `gc_shared (1)` holders (`install`, `acquire_temporary_wheel`, `BuildEngine.build`, `uninstall`, `switch_project_python`).
- **Precondition Warning**: Direct internal callers invoking `acquire_temporary_wheel()` **while already holding `project_lock(2)` or `store_entry_lock(3)` without having first acquired `gc_shared(1)`** would hit `LockTimeoutError: Lock order violation` (`locks.py:194-198`). Every current caller (`install`, `uninstall`, `BuildEngine._resolve_and_populate_build_env`) acquires `gc_shared(1)` upfront (`project.py:372`, `778`, `build_engine.py:322`), so no lock inversion exists today.

---

## 6. Store Identity and Hash-Integrity Analysis (Area D)

### 6.1 Verified Flows (`ProjectManager.install`, `ProjectManager.uninstall`, `BuildEngine`)
Both `ProjectManager.install()` (`src/pyshare/project.py:441-468`), `ProjectManager.uninstall()` (`lines 822-841`), and `BuildEngine._resolve_and_populate_build_env()` (`src/pyshare/build_engine.py:217-244`) call `self.store.find_compatible()` **before** invoking `acquire_temporary_wheel()`.

*(Observation on `switch_project_python()`: at `src/pyshare/project.py:1307-1400`, `switch_project_python` only searches existing `store.find_compatible()` entries during preflight validation and never calls `acquire_temporary_wheel()` at all.)*

### 6.2 Critical Finding (`[F-01]`): Content/Hash & Provenance Bypass in Store-First Reuse
Trace of `self.store.find_compatible(rpkg.name, rpkg.version, env_info.supported_tags, verify=True)` (`src/pyshare/store.py:145-169`):
- `find_compatible()` selects candidates strictly by `(canonical_name, version)` and `is_tag_set_compatible(cand.wheel_tags, env_tags)`, then runs `verify_entry()` checking `.pyshare-meta.json` hashes on disk (`store.py:165-166`).
- Neither `find_compatible()` nor its callers inspect:
  1. **`rpkg.sha256`**: If a resolved package (`--find-links` wheel or PyPI JSON hash in `pip --report`) carries a `sha256` (`B...`) that differs from `existing_store.wheel_sha256` (`A...`), `install()` silently marks it `"reused"` (`A...`) instead of detecting the mismatch and raising `StoreError` (`Store conflict`). (Contrast with `--locked` via `verify_lockfile_artifacts()` at `src/pyshare/lockfile.py:293-299`, which **does** verify `store_rec.wheel_sha256 != expected_sha`!)
  2. **Sdist / Custom-Build Intent**: When `rpkg.is_wheel` is `False` (`--allow-sdist` when only an sdist was resolved from source/index), if an earlier package of the same `(name, version, tag_key)` is already in Store, Store reuses it without comparing build parameters (same limitation noted in `STORE_VS_BUILD_CACHE_ARCHITECTURAL_AUDIT.md`, acceptable for standard uniform wheels **only when** `rpkg.sha256` matches or isn't specified, unsafe when distinct SHA-256 artifacts exist).
- **Variant safety on Store ingestion (`store.ingest_wheel()`)**: When `find_compatible()` returns `None` or when `ingest_wheel()` runs directly with a differing `wheel_sha256` for the same `(name, version, tag_key)`, `src/pyshare/store.py:180-185` raises `StoreError` cleanly without overwriting the existing entry.
- **Deleted Store package behavior**: Because `acquire_temporary_wheel()` never reads `cache/wheels/` or `cache/builds/`, a package removed from `store/` and `store_packages` is genuinely re-acquired/re-built from source/wheelhouse even if decoy legacy cache directories exist on disk (`test_deleted_store_package_not_restored_from_legacy_cache`).

---

## 7. Full Repository Legacy-Cache Reference Audit (Area E)

Full-repository `grep -rn` (excluding `.git`, `__pycache__`, `.pytest_cache`) for `BuildCache`, `build_cache`, `wheel_cache`, `acquire_wheel`, `cache-stage`, `cache_hit`, `cache_key`, `build_cache_bytes`:

| Location Scope | Match Count | Classification | Verdict |
|---|---:|---|---|
| `src/` | **0 matches** | Implementation code | Clean — zero legacy cache references remain. |
| `README.md`, `pyproject.toml` | **0 matches** | Active configuration / CLI user doc | Clean (`README.md` documents `cache/metadata/` & `cache/tmp/`). |
| `tests/test_p3_2b_build_cache_cli.py`, `tests/test_p3_2b_1_central_store_only.py` | **11 matches** | Active test assertions | Valid: assert `"cache_hit"`/`"cache_key"`/`"build_cache_bytes"` absent, `build_cache_lock` absent, and legacy `cache/wheels` + `cache/builds` ignored if present. |
| `docs/P3_2A_*`, `docs/P3_2B_*`, `docs/P3_2_*` | Historical docs | Prior architecture & P3.2b implementation reports | Acceptable as historical audit/transition record; **Condition `[F-02]` applies to `docs/P3_2B_1_CENTRAL_STORE_ONLY_IMPLEMENTATION_REPORT.md` Section 9**. |

Also verified `MetadataIndex` (`src/pyshare/metadata.py:443-525`):
- `cache/metadata/<wheel_sha256>.json` stores JSON package metadata (`schema_version`, `wheel_sha256`, `requires_python`, `requires_dist`, `wheel_tags`) strictly for resolver speed. It **never** stores `.whl`, `.tar.gz`, or extracted package binaries.

---

## 8. Standalone Build Safety Review (Area F)

Inspected `BuildEngine.build()` (`src/pyshare/build_engine.py:261-624`) and `_resolve_build_target()` / `_cmd_build()` (`src/pyshare/cli.py:1173-1315`):
- **Output isolation**: Built artifacts are produced inside ephemeral `tmp/build-out-<suffix>/`, verified via `_validate_returned_artifact()` + `validate_wheel()` + `is_tag_set_compatible()`, and copied atomically via `_copy_artifact_atomic()` (`build_engine.py:92-104`, write temp file + `0o644` + `os.replace` + `fsync_dir`) exclusively into `final_out_dir` (`--out-dir` or `<source>/dist/`).
- **Pre-existing user output handling**: Using `_copy_artifact_atomic()` atomically replaces an identically named wheel/sdist inside `final_out_dir` without partial writes and leaves unrelated files in `final_out_dir` untouched. *(If `pyshare build --sdist --wheel` fails during the wheel stage after `--sdist` succeeds, the completed `.tar.gz` remains in `out_dir` while internal staging is still cleaned.)*
- **Zero persistent internal archive retention**: `src/pyshare/build_engine.py` deletes all `created_dirs` (`build-src-*`, `build-env-*`, `build-out-*`, `build-home-*`, `build-meta-*`) inside `finally:` before committing/removing the `package_build` journal.
- **`register=False` interpreter & project non-mutation**: `_resolve_build_target()` (`cli.py:1187, 1199`) passes `register=False` to `PythonManager.resolve_interpreter_spec()`, and `resolve_interpreter_spec()` (`src/pyshare/python_manager.py:436-450`) uses `_revalidate_record(..., remove_if_missing=False)` and `discover_interpreters(persist=False)`. Running `pyshare build --python ...`, `.python-version`, or `-p <proj>` creates **zero** SQLite `python_interpreters` writes and **zero** `project_packages` mutations.

---

## 9. Legacy Cache Cleanup Guidance Review (Area G)

Reviewed Section 9 ("Safe Legacy Upgrade Cleanup Procedure") in `docs/P3_2B_1_CENTRAL_STORE_ONLY_IMPLEMENTATION_REPORT.md:145-169`:

1. **Defect 1 — False read-only claim about `pyshare recover --json`**:
   - `_cmd_recover` (`src/pyshare/cli.py:437-440`) runs `recover_pending_transactions(config, db, force=args.force)`, which acquires `gc_exclusive`, deletes stale locks, quarantines corrupt journals, deletes orphaned tmp staging dirs, and rolls back/forward pending Store/project transactions. It is **not** a passive check for active processes.
2. **Defect 2 — Unguarded `chmod -R u+rwx` / `rm -rf`**:
   - While GNU `chmod -R` skips symlinks by default, the documented shell snippet performs no pre-check of symlinks/mountpoints under `~/.pyshare/cache/{wheels,builds}`, performs no inspect-only preview with counts/paths before mutation, checks locks only *before* deleting via the wrong command, and includes no explicit operator confirmation step.
3. **Recommended Replacement Maintenance Procedure** (inspect-first, zero `pyshare recover` misuse, explicit confirmation):
   1. Check live locks/journals strictly **read-only** without invoking `pyshare recover`: inspect `~/.pyshare/registry/journal/*.json` and active PIDs (`ls -la ~/.pyshare/registry/journal ~/.pyshare/registry/locks`). Abort if any live PyShare process is running.
   2. Inspect legacy paths strictly **read-only** (`find ~/.pyshare/cache/wheels ~/.pyshare/cache/builds -maxdepth 3 -ls 2>/dev/null || true` and verify `-type l` symlinks so no symlink target outside `~/.pyshare/cache/` is ever touched).
   3. Present the exact list and disk usage (`du -sh`) and require **explicit operator confirmation** before running removal.
   4. Remove symlinks safely with `-exec unlink {} +` / directory cleanup using Python `make_writable_recursive` (skipping symlinks!) or verified `find ... -depth` rather than blind `chmod -R` traversal, then verify health read-only via `pyshare check && pyshare stats`.

---

## 10. Remaining Limitations and Missing Tests

### Architectural Limitations (Expected / Out of Scope for P3.2b.1)
1. Live Python `3.10` interpreter absent on host (`3.13.15` & `3.14.10` tested live; `toml_compat` tested via mocks).
2. `acquire_temporary_wheel(..., allow_sdist=True)` still delegates sdist wheel building to `pip wheel` inside `wheelbuild-*`; replacing that path with native `BuildEngine` remains scheduled for `P3.2c`.

### Missing / Recommended Tests
1. **Hash-mismatch during Store-first reuse (`[F-01]`)**: Install `pkg==1.0.0` (`sha256=A`), then install into a second project with `--find-links` providing rebuilt `pkg==1.0.0` (`sha256=B != A`); verify mismatch detection rather than silent Store reuse of `A`.
2. **Post-`store.ingest_wheel` / pre-cleanup crash recovery**: Simulate crash (leave `wheel_acquire` journal + `dl-*` dir behind) *after* `store.ingest_wheel()` has already committed `store/` and DB; run `recover_pending_transactions()`, verify `dl-*` and journal are cleaned **and** committed `Store` entry remains valid and intact.
3. **External `file://` non-deletion & missing `file://` fallback**: Install via `file://` wheelhouse and assert the external `.whl` file remains untouched after `install`; also test missing `file://` path failing cleanly with zero `dl-*` leftovers.
4. **Cross-directory `uninstall()` missing post-ingest tag check (`[F-04]`)**: Verify `ProjectManager.uninstall()` validates `is_tag_set_compatible` on newly ingested wheels (mirroring `install()`).

---

## 11. Final List of Required Fixes (Conditions for Unconditional Acceptance)

1. **[Required / High — F-01] Enforce `ResolvedPackage.sha256` verification in Store-first lookup**:
   - In `PackageStore.find_compatible()` (or a wrapper / explicit parameter `expected_sha256: str | None = None`) and at all three callers (`ProjectManager.install()` `project.py:442`, `ProjectManager.uninstall()` `project.py:823`, and `BuildEngine._resolve_and_populate_build_env()` `build_engine.py:219`): when `rpkg.sha256` is present, verify `existing_store.wheel_sha256 == rpkg.sha256` (raising `StoreError` on SHA-256 conflict or declining invalid reuse cleanly just as `ingest_wheel` and `verify_lockfile_artifacts` do), and add the missing post-ingest `is_tag_set_compatible()` check in `ProjectManager.uninstall()` (`[F-04]`).
2. **[Required / High — F-02] Fix Legacy Cleanup Procedure in `docs/P3_2B_1_CENTRAL_STORE_ONLY_IMPLEMENTATION_REPORT.md` Section 9**:
   - Remove the instruction to use mutating `pyshare recover --json` as an active-process check, remove raw `chmod -R` / `rm -rf`, and replace with an inspect-first, symlink-safe, explicit-confirmation procedure.
3. **[Recommended / Medium — F-03 & F-05] Tighten cleanup lifecycle & add missing tests**:
   - Ensure `gc_shared` wraps cleanup cleanly or `tmp_dir` is created `0o700`, and add the four missing regression tests listed in Section 10.

---
*End of Source-Level Acceptance Audit — Read-only review complete; awaiting user decision on addressing F-01..F-04.*
