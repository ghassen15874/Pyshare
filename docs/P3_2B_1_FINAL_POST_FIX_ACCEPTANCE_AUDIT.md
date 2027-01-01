# PyShare P3.2b.1 — Final Post-Fix Independent Acceptance Audit

- **Audit Type**: Strictly Read-Only, Post-Fix Independent Source-Level Acceptance Audit
- **Repository**: `/home/kali/Desktop/Pyshare`
- **Branch / Base HEAD**: `main` @ `5615a4644ed05be535301972f503b2a45cc66200`
- **Reports Reviewed**:
  - `docs/P3_2B_1_CENTRAL_STORE_ONLY_IMPLEMENTATION_REPORT.md`
  - `docs/P3_2B_1_FINAL_SOURCE_LEVEL_ACCEPTANCE_AUDIT.md` (preserved unchanged)
  - `docs/P3_2B_1_TARGETED_ACCEPTANCE_FIXES_REPORT.md` (preserved unchanged)

---

## 1. Executive Verdict

### **ACCEPT WITH CONDITIONS**

All four previously reported acceptance findings (`F-01`, `F-02`, `F-03`, `F-04`) have been substantively addressed in the source tree and documentation, and all **55 focused tests** plus all **130 regression tests** passed independently under both **Python `3.13.15`** and **Python `3.14.10`** in isolated temporary `PYSHARE_HOME` environments.

**Why `ACCEPT WITH CONDITIONS` rather than unconditional `ACCEPT`:** Two newly identified post-fix edge issues remain open in code (both bounded and non-corrupting, but materially relevant to correctness/hardening before `P3.2c` / production deployment):

1. **`[PF-01]` (Medium — `--allow-sdist` Hash Semantic Mismatch in `F-01`):** `_ensure_store_items()` (`src/pyshare/project.py:371-378`) and `resolve_plan()` (`src/pyshare/resolver.py:368-375`) pass `expected_sha256=rpkg.sha256` unconditionally even when `rpkg.is_wheel is False`. For an sdist (`pkg-1.0.0.tar.gz`, `tag_key=None`), `_resolve_with_pip()` (`src/pyshare/resolver.py:674-707`) populates `rpkg.sha256` with the **sdist tarball SHA-256**, not a built wheel SHA-256—causing `PackageStore.find_compatible()` (`src/pyshare/store.py:165-190`) to falsely raise `StoreError` against any already-stored compatible wheel of that `(name, version)`! *(Default wheel-only installs where `is_wheel=True` are unaffected.)*
2. **`[PF-02]` (Medium — Unchecked Symlink Target `chmod` in `PyShareConfig.ensure_dirs()`):** `src/pyshare/config.py:70-83` runs `directory.mkdir(parents=True, exist_ok=True)` and `os.chmod(private_dir, 0o700)` on `locks_dir`, `journal_dir`, and `tmp_dir` without checking `private_dir.is_symlink()`. If `~/.pyshare/cache/tmp` is replaced by a symlink to an external directory, `ensure_dirs()` silently `chmod`s the symlink target to `0o700`, and `remove_owned_tmp_path()`'s `.resolve()` check resolves `tmp_dir` to that external target.

*(Per audit rules, zero source/test/doc files were modified to fix these conditions.)*

---

## 2. Audit Scope and Read-Only Confirmation

- **Repository files untouched**: Zero existing Python files, tests, `README.md`, `pyproject.toml`, or prior docs were edited, formatted, deleted, or committed.
- **Only file created**: `docs/P3_2B_1_FINAL_POST_FIX_ACCEPTANCE_AUDIT.md`.
- **Production & user state untouched**: `/home/kali/.pyshare-app/`, `/home/kali/.local/bin/pyshare`, `/home/kali/.pyshare/`, SQLite registry, legacy cache directories, `AIENG`, lockfiles, and all existing project environments were left untouched (`ls -ld` timestamps verified unchanged: `.local/bin/pyshare` `Dec 3 07:28`, `.pyshare-app` `Dec 28 12:30`, `.pyshare` `Dec 28 11:54`).
- **Tests isolated**: All test executions ran with `TMPDIR=/home/kali/.pyshare/tmp` and per-test `PYSHARE_HOME` inside pytest's temporary `basetemp`.

---

## 3. Git Baseline and Complete Change Summary

Verified via `git branch --show-current`, `git rev-parse HEAD`, `git status --short`, and `git diff --stat 5615a4644ed05be535301972f503b2a45cc66200`:

- **Branch / Base HEAD**: `main` @ `5615a4644ed05be535301972f503b2a45cc66200`
- **Modified tracked files (`12`, `+738 / -276` lines)**:
  - `README.md`, `src/pyshare/build_engine.py`, `src/pyshare/cli.py`, `src/pyshare/config.py`, `src/pyshare/gc.py`, `src/pyshare/journal.py`, `src/pyshare/project.py`, `src/pyshare/python_manager.py`, `src/pyshare/resolver.py`, `src/pyshare/sdist.py`, `src/pyshare/solver.py`, `src/pyshare/store.py`
- **Confirmed absent from tree**: `src/pyshare/build_cache.py` (never committed to `5615a46...`, deleted from working tree; zero `src/` references remain).
- **Untracked files**:
  - Docs: `docs/P3_2A_POST_FIX_FINAL_ACCEPTANCE_AUDIT.md`, `docs/P3_2B_ARCHITECTURE_AND_FEASIBILITY_AUDIT.md`, `docs/P3_2B_IMPLEMENTATION_REPORT.md`, `docs/P3_2B_STORE_VS_BUILD_CACHE_ARCHITECTURAL_AUDIT.md`, `docs/P3_2B_1_CENTRAL_STORE_ONLY_IMPLEMENTATION_REPORT.md`, `docs/P3_2B_1_FINAL_SOURCE_LEVEL_ACCEPTANCE_AUDIT.md`, `docs/P3_2B_1_TARGETED_ACCEPTANCE_FIXES_REPORT.md`, and this report (`docs/P3_2B_1_FINAL_POST_FIX_ACCEPTANCE_AUDIT.md`)
  - Tests: `tests/test_p3_2b_build_cache_cli.py`, `tests/test_p3_2b_1_central_store_only.py`

---

## 4. F-01 SHA-256 Integrity Call-Site Matrix

Every `PackageStore.find_compatible()` definition and call site across the entire source tree (`grep -rn "find_compatible" src/ tests/`):

| File & Line | Caller | Expected SHA-256 Available? | Passed to `find_compatible()`? | Mismatch Rejected? | Remaining Limitation |
|---|---|---|---|---|---|
| `src/pyshare/store.py:142-215` | `PackageStore.find_compatible` (def) | Parameter `expected_sha256`, `expected_tag_key` | Compares DB `wheel_sha256` **and** `.pyshare-meta.json["wheel_sha256"]` (`verify=True`) | **Yes** (`StoreError` on DB conflict; `IntegrityError` on metadata tampering) | If `expected_sha256` is an sdist hash (`is_wheel=False`) & `expected_tag_key=None`, triggers false conflict (`[PF-01]`). |
| `src/pyshare/project.py:371-378` | `ProjectManager._ensure_store_items()` (called by `install()` at `498` & `uninstall()` at `840`) | Yes (`rpkg.sha256`) | **Yes** (`expected_sha256=rpkg.sha256, expected_tag_key=rpkg.tag_key`) | **Yes** for wheels | Passes `rpkg.sha256` even when `rpkg.is_wheel=False` (`[PF-01]`). |
| `src/pyshare/build_engine.py:211-217` | `BuildEngine._resolve_and_populate_build_env()` | Yes (`rpkg.sha256`; `allow_sdist=False`) | **Yes** (`expected_sha256=rpkg.sha256, expected_tag_key=rpkg.tag_key`) | **Yes** | None (`allow_sdist=False` guarantees wheel-only resolution at line `204`). |
| `src/pyshare/resolver.py:368-375` | `resolve_plan()` (remote/pip/uv fallback) | Yes (`rpkg.sha256`) | **Yes** (`expected_sha256=rpkg.sha256, expected_tag_key=rpkg.tag_key`) | **Yes** for wheels | Passes `rpkg.sha256` even when `allow_sdist=True` returns sdist hash (`[PF-01]`). |
| `src/pyshare/project.py:1395-1398` | `ProjectManager.switch_project_python()` | No external wheelhouse; targets existing installed Store pkg `(sp.name, sp.version)` for new ABI | `None` (no `expected_sha256`) | Reuses only ABI-compatible Store build for target Python; verified by `verify=True` + lockfile on subsequent runs | Appropriate for local ABI re-targeting; no index validation expected here. |
| `src/pyshare/adopt.py:284, 291` | `_adopt_distribution()` (`pyshare migrate`) | No `.whl` archive digest (scanning existing venv `site-packages/`) | `None` (no `expected_sha256`) | Verifies Store integrity (`verify=True`); pre-existing adoption semantics preserved | Inherent to adopting unpacked venvs without wheels. |

Additional F-01 verifications:
- **Lockfile enforcement (`src/pyshare/lockfile.py:269-307`)**: Unchanged and enforced on `--locked`: `verify_lockfile_artifacts()` validates `lock_sha256`, `requires_python`, `store_rec.wheel_sha256 != expected_sha` (`LockfileError`), `store.verify_entry()`, and `is_tag_set_compatible()`.
- **Different ABI/tag isolation (`store.py:170-189`)**: Conflicting SHA checks filter by `expected_tag_key is None or cand.tag_key == expected_tag_key`, so `py3-none-any` and `cp314-...` builds of the same `(name, version)` never false-conflict or overwrite one another, and existing Store directories remain untouched when `StoreError` is raised.

---

## 5. Candidate Selection and Deduplication Analysis (`src/pyshare/solver.py`)

Inspected `CompositeArtifactProvider.get_candidates()` (`src/pyshare/solver.py:139-169`):
- **Store vs Wheelhouse hash preservation**: Previously, `StoreArtifactProvider` always overwrote matching `(version, tag_key)` candidates from `WheelhouseArtifactProvider`. Post-fix lines `155-162` keep `"store"` only when `wheel_sha256` matches (or either digest is empty); when a `--find-links` wheel has an explicit differing digest (`cand.wheel_sha256.lower() != existing.wheel_sha256.lower()`), `seen[(version, tag_key)]` switches to the wheelhouse candidate (`source="wheel"`), propagating the differing digest through `resolve_with_backtracking` -> `ResolvedPackage.sha256` -> `_ensure_store_items()` -> `StoreError`.
- **Single-key per `(version, tag_key)` across multiple `--find-links` (`[PF-03]`, Low)**: Within `CompositeArtifactProvider`, if *two* external wheelhouses `--find-links wh_a --find-links wh_b` both supply `(1.0.0, py3-none-any)` with different hashes while neither is in Store yet, `if existing is None: seen[key] = cand` (`line 146`) keeps the first wheelhouse deterministically and ignores the second.

---

## 6. F-03 FD-Relative Deletion Security Analysis (`src/pyshare/journal.py`)

Inspected `_rmtree_dir_fd_safe()` (`lines 1022-1043`) and `remove_owned_tmp_path()` (`lines 1046-1114`):
- **Prefix & containment validation (`lines 1051-1064`)**: Rejects `NUL`, `".."`, and names outside `prefixes` (`("dl-", "wheelbuild-")` or `_BUILD_OWNED_DIR_PREFIXES`); verifies `parent_resolved.is_relative_to(tmp_root)` or `== tmp_root`.
- **Descriptor-based traversal (`lines 1066-1102`)**:
  - Opens parent via `_open_dir_nofollow(parent_resolved)` (`O_RDONLY | O_DIRECTORY | O_NOFOLLOW`).
  - Inspects child with `os.lstat(name, dir_fd=parent_fd)`.
  - Symlinks (`S_ISLNK`), regular files (`S_ISREG`), and special non-dir file types fall through to `os.unlink(name, dir_fd=parent_fd)` **without dereferencing symlink targets**.
  - Directories (`S_ISDIR`) are opened atomically via `os.open(name, O_RDONLY | O_DIRECTORY | O_NOFOLLOW, dir_fd=parent_fd)`—any symlink race between `lstat` and `open` fails safely with `ELOOP`/`ENOTDIR`.
  - `_rmtree_dir_fd_safe(dir_fd)` runs `os.fchmod(dir_fd, 0o700)` on open fds only, lists via `os.scandir(dir_fd)`, `os.lstat(entry.name, dir_fd=dir_fd)`, recurses only with `O_DIRECTORY | O_NOFOLLOW` `sub_fd`, unlinks/rmdirs via `dir_fd=dir_fd`, and closes every `sub_fd` / `dir_fd` / `parent_fd` inside `try/finally`.
- **Idempotency & error retention**: Missing `name` (`FileNotFoundError`) returns `(True, True)`; missing `candidate.parent` returns `(True, True)`. On `OSError` when `ignore_errors=False`, cleanup raises and leaves the journal intact on disk.
- **Residual risks**:
  1. Path resolution `tmp_dir.resolve()` / `candidate.parent.resolve()` before `_open_dir_nofollow()` (`lines 1056-1066`) carries a standard POSIX path-to-fd TOCTOU window if an ancestor dir above `tmp_dir` is mutable by an adversary (`[PF-02]`).
  2. `_rmtree_dir_fd_safe` holds one open fd per directory level + `os.scandir` entries list in memory (`[PF-04]`, `RLIMIT_NOFILE`/Python recursion limit only on >~1000-level adversarial directory nesting).

---

## 7. `tmp_dir` Permission and Symlink Analysis (`src/pyshare/config.py`)

Inspected `PyShareConfig.ensure_dirs()` (`src/pyshare/config.py:67-83`):
- **Good**: Sets `0o700` on `locks_dir`, `journal_dir`, and `tmp_dir` without modifying permissions of `home`, `store_dir`, `environments_dir`, `registry_dir`, or `cache_dir`. Works cleanly for legitimate user-owned existing directories.
- **Gap (`[PF-02]`, Medium)**: `directory.mkdir(parents=True, exist_ok=True)` (`line 78`) and `os.chmod(private_dir, 0o700)` (`line 81`) do **not** test `private_dir.is_symlink()` or `stat().st_uid`. A pre-existing symlink at `tmp_dir` (or `locks_dir` / `journal_dir`) causes `os.chmod` to modify the **symlink target's** permissions, and any `OSError` is silently caught at `line 82`.

---

## 8. Lock Hierarchy and Transaction Recovery Analysis

- **Lock Levels (`src/pyshare/locks.py:24-29`)**: `gc (1) < project (2) < store (3) < registry (4)`. Strictly enforced in `LockManager.acquire()` (`lines 172-235`); same-lock re-entrancy (`line 187-191`) allows held `(1, 'gc', 'SH')` to re-enter `'SH'` cleanly without failing or upgrading.
- **Call-chain lock verification**:
  - `ProjectManager.install()` (`project.py:409-498`) & `uninstall()` (`789-849`): `gc_shared(1)` -> `project_lock(2)` -> `acquire_temporary_wheel` (`gc_shared(1)` re-entrant) -> `store.ingest_wheel` (`store_entry_lock(3)`) -> SQLite WAL.
  - `BuildEngine.build()` (`build_engine.py:294, 326-628`): non-blocking recovery (`wait_for_lock=False`) before locking, then `gc_shared(1)` wraps `journal.begin("package_build")`, `_resolve_and_populate_build_env` (`acquire_temporary_wheel` + `store_entry_lock(3)`), PEP 517 hooks, atomic `dist/` copy, `finally:` cleanup, and `journal.commit_and_remove(tx)`. Concurrent builds still overlap (`LOCK_SH`), while blocking `run_gc()` (`gc_exclusive(1)`) cleanly. No excessively broad exclusive lock or deadlock risk introduced.
- **Journal & crash-recovery verification (`src/pyshare/resolver.py:766-885`, `journal.py:281-315`, `1115-1152`)**:
  - In `acquire_temporary_wheel()`, `with locks.gc_shared` now encloses `journal.begin("wheel_acquire")`, `work_dir` creation (`0o700`), download/wheel build, `yield`, `finally:` `remove_owned_tmp_path()`, AND `journal.commit_and_remove(tx)`.
  - `_collect_live_tmp_paths()` (`journal.py:281-295`) reads `download_dir`, `stage_dir`, `trash_path`, and `owned_dirs`, and `_entry_is_owned_by_live_process()` validates `(pid, proc_starttime, boot_id)` (`lines 267-279`).
  - If a crash occurs after `store.ingest_wheel()` commits DB + Store (`store.py:230-232`) and before temporary cleanup, `_recover_wheel_acquire()` (`journal.py:1115-1152`) safely deletes ONLY the owned `dl-*`/`wheelbuild-*` directory inside `tmp_dir` without disturbing the committed Store package, and repeated `recover` invocations are idempotent.

---

## 9. F-04 Compatibility Analysis (`src/pyshare/project.py`)

Inspected `ProjectManager._ensure_store_items()` (`lines 356-399`), `install()` (`lines 490-510`), and `uninstall()` (`lines 825-855`):
- Both `install()` and `uninstall()` call the unified `_ensure_store_items()` helper before `_apply_project_packages()`.
- Any newly ingested wheel passes `is_tag_set_compatible(stored_rec.wheel_tags, env_info.supported_tags)` (`lines 393-397`); incompatible tags raise `CompatibilityError` **before** `_apply_project_packages()` modifies project symlinks, SQLite `project_packages`, `pyshare.json`, or `pyshare.lock`. (Unnecessary duplicate store lookups/ingests are avoided cleanly.)

---

## 10. F-02 Documentation Verification

Inspected all four documents verbatim:
- **`README.md`**: CLI table (`line 160`) explicitly notes `pyshare recover` *"mutates journal/lock/Store state; not read-only"*; `Storage Principle` explicitly confirms `cache/wheels/` and `cache/builds/` are never read or used by PyShare.
- **`docs/P3_2B_1_CENTRAL_STORE_ONLY_IMPLEMENTATION_REPORT.md:143-173` (Section 9)**: Replaces prior `pyshare recover --json` + `chmod -R`/`rm -rf` text with an `[!IMPORTANT]` warning that `pyshare recover` mutates state, recommends a dedicated `O_NOFOLLOW` CLI command, and requires read-only process/lock/journal inspection, symlink/realpath inspection, and explicit operator confirmation.
- **Historical reports preserved**: `docs/P3_2B_1_FINAL_SOURCE_LEVEL_ACCEPTANCE_AUDIT.md` and `docs/P3_2B_1_TARGETED_ACCEPTANCE_FIXES_REPORT.md` remain intact.

---

## 11. Full Repository Archive-Cache Sweep

Full-repository `grep -rn` (excluding `.git`, `__pycache__`, `.pytest_cache`) for `BuildCache`, `build_cache`, `wheel_cache`, `acquire_wheel`, `cache-stage`, `cache_hit`, `cache_key`, `build_cache_bytes`:
- **`src/`**: **0 matches**. Zero code paths create, read, or write persistent `.whl`/`.tar.gz` internal caches (`cache/builds/`, `cache/wheels/`, or content-addressed archive blobs). `MetadataIndex` (`src/pyshare/metadata.py:443-525`) writes JSON dependency metadata only under `cache/metadata/<sha256>.json`.
- **`README.md`, `pyproject.toml`**: **0 matches**.
- **`tests/`**: Only negative/non-existence & decoy-ignore assertions in `tests/test_p3_2b_build_cache_cli.py` and `tests/test_p3_2b_1_central_store_only.py`.
- **`docs/`**: Historical design/audit/report documentation only.
- **Verified artifact lifecycles**: Deleted Store packages are never restored from legacy caches (`test_deleted_store_package_not_restored_from_legacy_cache`); caller-owned `file://` wheels remain unmodified (`test_f04_uninstall_tag_compatibility_and_file_url_safety`); standalone `pyshare build` keeps user-requested outputs at `--out-dir`/`dist/` and cleans internal `build-*` staging.

---

## 12. Independent Regression Test Results

Independently executed during this audit with `TMPDIR=/home/kali/.pyshare/tmp PYTHONPATH=src` and isolated temporary `PYSHARE_HOME` dirs:

### Focused Regression Suites (`55 passed, 0 failed`)
Files: `tests/test_p3_2b_1_central_store_only.py`, `tests/test_p3_2b_build_cache_cli.py`, `tests/test_p3_2a_security_fixes.py`, `tests/test_p3_2a_build_core.py`, `tests/test_p1_failures.py`, `tests/test_p1_concurrency.py`, `tests/test_p2_dependency_engine.py`:

| Interpreter | Version | Result | Warnings | Duration |
|---|---|---|---|---|
| `/home/kali/.pyshare/environments/MCPGeminiVideo/bin/python` | `3.13.15` | **55 passed, 0 failed, 0 skipped** | 1 *(pre-existing `duppkg` zipfile test warning)* | `17.08s` |
| `/usr/bin/python3` | `3.14.10` | **55 passed, 0 failed, 0 skipped** | 1 *(pre-existing `duppkg` zipfile test warning)* | `20.22s` |

### Complete Regression Suite (`130 passed, 0 failed`)
Command: `TMPDIR=/home/kali/.pyshare/tmp PYTHONPATH=src <python> -m pytest -q`:

| Interpreter | Version | Result | Warnings | Duration |
|---|---|---|---|---|
| `/home/kali/.pyshare/environments/MCPGeminiVideo/bin/python` | `3.13.15` | **130 passed, 0 failed, 0 skipped** | 1 *(pre-existing `duppkg` zipfile test warning)* | `44.73s` |
| `/usr/bin/python3` | `3.14.10` | **130 passed, 0 failed, 0 skipped** | 1 *(pre-existing `duppkg` zipfile test warning)* | `80.77s` |

**Environment limitation**: Live Python `3.10` is not installed on host (`3.13.15` and `3.14.10` verified live; `>=3.10` `toml_compat` remains covered via unit mocks).

---

## 13. Residual Risks and Limitations

1. **`[PF-01]` (Medium)**: Passing `rpkg.sha256` into `find_compatible(expected_sha256=...)` when `rpkg.is_wheel is False` (`project.py:376`, `resolver.py:373`) compares an sdist archive SHA-256 against `store_packages.wheel_sha256`, raising a false `StoreError` on `--allow-sdist` whenever an sdist hash is present in pip's report and the package already exists in Store.
2. **`[PF-02]` (Medium)**: `PyShareConfig.ensure_dirs()` (`config.py:79-82`) does not guard `os.chmod(..., 0o700)` against symlinked `tmp_dir` / `locks_dir` / `journal_dir` paths (nor verify directory `st_uid` ownership).
3. **`[PF-03]` (Low)**: `CompositeArtifactProvider.get_candidates()` keeps first-seen candidate per `(version, tag_key)` across multiple `--find-links` directories.
4. **`[PF-04]` (Low)**: `_rmtree_dir_fd_safe()` recurses holding one fd per directory depth (`RLIMIT_NOFILE`-bound on >~1000-level trees).
5. **Hashless resolution inputs**: When upstream metadata omits `rpkg.sha256` (e.g., hashless `find_links` with pip/uv fallback or `adopt`), Store-first reuse verifies local `.pyshare-meta.json` extracted file digests rather than an external wheel digest.

---

## 14. Exact Source References

- `src/pyshare/store.py:142-215` (`PackageStore.find_compatible`)
- `src/pyshare/solver.py:139-169` (`CompositeArtifactProvider.get_candidates`)
- `src/pyshare/project.py:356-399`, `490-510`, `825-855`, `1395-1398` (`_ensure_store_items`, `install`, `uninstall`, `switch_project_python`)
- `src/pyshare/resolver.py:368-375`, `674-707`, `720-884` (`resolve_plan`, `_resolve_with_pip`, `acquire_temporary_wheel`)
- `src/pyshare/build_engine.py:211-225`, `294-355`, `599-628` (`_resolve_and_populate_build_env`, `build`)
- `src/pyshare/journal.py:267-315`, `1022-1152` (live PID/path checks, `_rmtree_dir_fd_safe`, `remove_owned_tmp_path`, `_recover_wheel_acquire`)
- `src/pyshare/config.py:67-83` (`ensure_dirs`)
- `src/pyshare/locks.py:24-29`, `172-235` (`_LOCK_LEVELS`, `acquire`)
- `src/pyshare/lockfile.py:269-307` (`verify_lockfile_artifacts`)
- `src/pyshare/metadata.py:443-525` (`MetadataIndex`)
- `src/pyshare/adopt.py:284-296` (`_adopt_distribution`)

---

## 15. Final Acceptance Recommendation

**Verdict: `ACCEPT WITH CONDITIONS`**

P3.2b.1 successfully removes all persistent `.whl`/`.tar.gz` internal caches and delivers strong transactional/FD-cleanup safety for wheel installs and standalone builds. Before committing/deploying or wiring `--allow-sdist` in **P3.2c**, resolve the two small bounded conditions identified above:

1. **Condition 1 (`[PF-01]`)**: Only pass `expected_sha256=rpkg.sha256 if rpkg.is_wheel else None` in `ProjectManager._ensure_store_items()` and `resolve_plan()` (so an sdist tarball digest is never compared against `store_packages.wheel_sha256`), and add an offline regression test covering `--allow-sdist` when a resolved sdist carries `sha256` and the package is already in Store.
2. **Condition 2 (`[PF-02]`)**: Guard `PyShareConfig.ensure_dirs()` against `private_dir.is_symlink()` (rejecting symlinked `locks_dir`, `journal_dir`, or `tmp_dir` with `ConfigError` before calling `mkdir`/`chmod`), with a focused unit test verifying an external symlink target is never `chmod`ded.

---
*End of Final Post-Fix Independent Acceptance Audit — Awaiting user review and explicit authorization.*
