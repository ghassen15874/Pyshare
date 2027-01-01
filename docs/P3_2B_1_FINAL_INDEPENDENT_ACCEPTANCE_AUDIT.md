# P3.2b.1 — Independent Final Acceptance Audit
## Final Verification of PF-01 and PF-02

- **Audit Type**: Strictly Read-Only Independent Final Acceptance Audit
- **Repository**: `/home/kali/Desktop/Pyshare`
- **Branch / Base HEAD**: `main` @ `5615a4644ed05be535301972f503b2a45cc66200`
- **Implementation & Prior Reports Audited Against Actual Source**:
  - `docs/P3_2B_1_CENTRAL_STORE_ONLY_IMPLEMENTATION_REPORT.md`
  - `docs/P3_2B_1_FINAL_SOURCE_LEVEL_ACCEPTANCE_AUDIT.md`
  - `docs/P3_2B_1_TARGETED_ACCEPTANCE_FIXES_REPORT.md`
  - `docs/P3_2B_1_FINAL_POST_FIX_ACCEPTANCE_AUDIT.md`
  - `docs/P3_2B_1_FINAL_TWO_CONDITIONAL_FIXES_REPORT.md`

---

## 1. Executive Verdict

### **ACCEPT**

Both previously open conditional findings (**PF-01** and **PF-02**) are completely and cleanly closed in source code, regression tests, and documentation. Across the entire P3.2b.1 implementation:

- **Zero Critical, High, or Medium findings remain open.**
- **PF-01**: SDist source digests (`sdist_sha256` / `expected_sdist_sha256`) and built wheel digests (`sha256` / `expected_wheel_sha256`) are cleanly separated end-to-end; pinned SDist archives are validated byte-for-byte **before** calling `pip wheel`; unpinned SDists reuse verified compatible Store entries offline; and pinned SDists do **not** falsely claim Store tarball provenance.
- **PF-02**: `PyShareConfig.ensure_dirs()` and `_ensure_private_dir_safe()` initialize and `0o700`-harden `locks_dir`, `journal_dir`, and `tmp_dir` strictly through `O_RDONLY | O_DIRECTORY | O_NOFOLLOW` descriptors, `os.lstat`, owner `st_uid` validation, and `os.fchmod`, rejecting symlinks without modifying or disclosing external targets.
- **Central Store Only architecture holds**: Zero persistent internal wheel or build caches exist anywhere in `src/`, temporary artifacts clean safely across success, exception, and crash-recovery boundaries, and **64/64 targeted tests** plus **132/132 complete regression tests** independently passed on both **Python `3.13.15`** and **Python `3.14.10`**.

---

## 2. Exact Git Baseline and Working-Tree Status

Verified via `git branch --show-current`, `git rev-parse HEAD`, `git status --short`, and `git diff --stat 5615a4644ed05be535301972f503b2a45cc66200`:

- **Branch / Base HEAD**: `main` @ `5615a4644ed05be535301972f503b2a45cc66200` (cleanly preserved; zero commits/pushes/resets performed).
- **Modified tracked files (`13`, `+937 / -293` lines)**:
  - `README.md`, `src/pyshare/adopt.py`, `src/pyshare/build_engine.py`, `src/pyshare/cli.py`, `src/pyshare/config.py`, `src/pyshare/gc.py`, `src/pyshare/journal.py`, `src/pyshare/project.py`, `src/pyshare/python_manager.py`, `src/pyshare/resolver.py`, `src/pyshare/sdist.py`, `src/pyshare/solver.py`, `src/pyshare/store.py`
- **Removed module**: `src/pyshare/build_cache.py` remains absent.
- **Untracked files**:
  - `tests/test_p3_2b_1_central_store_only.py`, `tests/test_p3_2b_build_cache_cli.py`
  - Prior docs `docs/P3_2A_POST_FIX_FINAL_ACCEPTANCE_AUDIT.md`, `docs/P3_2B_ARCHITECTURE_AND_FEASIBILITY_AUDIT.md`, `docs/P3_2B_IMPLEMENTATION_REPORT.md`, `docs/P3_2B_STORE_VS_BUILD_CACHE_ARCHITECTURAL_AUDIT.md`, `docs/P3_2B_1_*.md`, plus this audit file `docs/P3_2B_1_FINAL_INDEPENDENT_ACCEPTANCE_AUDIT.md`.
- **Production & user state untouched**: `/home/kali/.pyshare-app/` (`Dec 28 12:30`), `/home/kali/.local/bin/pyshare` (`Dec 3 07:28`), `/home/kali/.pyshare/` (`Dec 28 11:54`), SQLite DB, `AIENG`, lockfiles, and all existing project environments remain untouched.

---

## 3. PF-01 Detailed Findings, Source References & Scenario Verification

### A. Data Model & Propagation Audit (`src/pyshare/resolver.py`, `project.py`, `build_engine.py`, `store.py`, `solver.py`, `lockfile.py`)
Every construction and consumer of `ResolvedPackage` (`src/pyshare/resolver.py:90-120`) and `PackageStore.find_compatible()` (`src/pyshare/store.py:142-215`) was checked:
- `ResolvedPackage` maintains separate fields: `sha256` (wheel digest) and `sdist_sha256: str | None = None`, exposed safely via `expected_wheel_sha256` (`self.sha256 if self.is_wheel else None`) and `expected_sdist_sha256` (`None if self.is_wheel else (self.sdist_sha256 or self.sha256)`).
- `_resolve_with_pip()` (`resolver.py:691-739`) assigns `archive_info.hashes.sha256` (or URL `#sha256=...` fragment) to `sha256` only when `is_wheel=True`, and to `sdist_sha256` (with `sha256=None`) when `is_wheel=False`.
- `_resolve_with_uv_then_pip()` (`resolver.py:611-629`) preserves `sdist_sha256=pkg.sdist_sha256` across its adjustment pass.
- `resolve_dependencies()` native path (`resolver.py:480-505`) resolves wheels only (`allow_sdist=False` required by `_can_use_local_native_solver()`).
- Store-first call sites consistently enforce wheel vs sdist separation:
  - `ProjectManager._ensure_store_items()` (`project.py:369-385`, used by both `install()` and `uninstall()`): checks Store only when `rpkg.is_wheel or rpkg.expected_sdist_sha256 is None`, passing `expected_sha256=rpkg.expected_wheel_sha256` and `expected_tag_key=rpkg.tag_key if rpkg.is_wheel else None`.
  - `resolve_plan()` (`resolver.py:383-395`): mirrors the exact same provenance rule so `Plan.reused_from_store` never claims a Store wheel satisfies an unproven pinned sdist digest.
  - `BuildEngine._resolve_and_populate_build_env()` (`build_engine.py:209-225`): calls `resolve_dependencies(..., allow_sdist=False)` and passes `expected_sha256=rpkg.expected_wheel_sha256`.
  - `ProjectManager.switch_project_python()` (`project.py:1401`) and `_adopt_distribution()` (`adopt.py:284, 291`): match local Store entries with `expected_sha256=None` cleanly (no external tarball provenance involved).

### B. SDist Acquisition, Pre-Build Hashing & Cleanup (`src/pyshare/resolver.py:751-972`)
- **Local `file://` sdists (`lines 845-856`)**: Verified via `local_sdist.is_file()` (`DependencyResolutionError` if missing) and `compute_sha256(local_sdist) != expected_sdist_sha` (`WheelError`) **before** invoking `pip wheel`; caller-owned `file://` archives are never modified or deleted.
- **Remote / index pinned sdists (`lines 857-896`)**: Downloaded via `pip download --no-deps --no-binary :all:` into `work_dir / "sdist"` (`0o700` inside journaled `wheelbuild-*`), checked for single regular non-symlink archive, verified via `compute_sha256(dl_sdist) != expected_sdist_sha` (`WheelError`) **before** invoking `pip wheel` on `str(dl_sdist)`.
- **Containment & Cleanup (`lines 915-972`)**: Everything runs inside `locks.gc_shared` and `wheel_acquire` journal protection; `finally:` invokes FD-relative `remove_owned_tmp_path()` across success, validation errors, backend errors, or `StoreError`, removing the journal only after confirmed removal.

### C. Provenance Honest-Limitation Check (Critical Question Verification)
**Does the implementation provide exact source-to-wheel provenance, or compare resulting wheel bytes without storing source provenance?**
- **Verified answer**: Store entries (`store_packages` & `.pyshare-meta.json`) intentionally do **not** record `sdist_sha256` (no persistent build/source-provenance cache or DB schema change was introduced). Accordingly:
  - Both the source comment (`src/pyshare/project.py:373-376`) and `docs/P3_2B_1_FINAL_TWO_CONDITIONAL_FIXES_REPORT.md` **explicitly acknowledge** that a Store wheel cannot prove it came from a specific pinned sdist tarball.
  - Therefore, pinned sdists skip Store-first reuse (guaranteeing `pip download` + pre-build `sdist_sha256` verification + fresh temporary build), then `store.ingest_wheel()` enforces registered `wheel_sha256` equality (`StoreError` if built bytes differ, verified reuse if built bytes match).
  - *Implication*: If two distinct sdists produce differing wheel bytes, PyShare rejects conflict cleanly with `StoreError` (never overwriting); if a repeated `--allow-sdist` install pins a tarball hash, it always re-verifies the tarball and rebuilds rather than falsely asserting unproven Store provenance. Unpinned sdists and wheels reuse Store directly offline. All 7 listed scenarios are verified in code and exercised in `test_pf01_sdist_vs_wheel_hash_semantics_and_provenance`.

---

## 4. PF-02 Detailed Findings, Source References & Adversarial Review

Inspected `PyShareConfig.ensure_dirs()` (`src/pyshare/config.py:66-88`) and `_ensure_private_dir_safe()` (`lines 89-163`) line by line:
- **Symlink rejection before chmod**:
  - `ensure_dirs()` checks `os.path.islink()` on `self.home`, `store_dir`, `environments_dir`, `registry_dir`, and `cache_dir` before calling `.mkdir(exist_ok=True)`.
  - `_ensure_private_dir_safe()` opens `self.home` with `O_RDONLY | O_DIRECTORY | O_NOFOLLOW` (`home_fd`), checks `fstat(home_fd).st_uid`, creates/checks intermediate parent (`registry` / `cache`) with `os.mkdir(..., dir_fd=home_fd)`, `os.lstat`, `O_NOFOLLOW` open (`parent_fd`), and `fstat` UID validation, then creates/checks private leaf (`locks`, `journal`, `tmp`) via `os.mkdir(..., 0o700, dir_fd=parent_fd)`, explicit `os.lstat` (`S_ISLNK` / not `S_ISDIR`), atomic `O_NOFOLLOW` open (`leaf_fd`, catching `ELOOP` swap races), `fstat` UID validation, and `os.fchmod(leaf_fd, 0o700)`.
- **External symlink targets never touched**: Verified for `tmp_dir`, `locks_dir`, `journal_dir`, intermediate `cache`/`registry` symlinks, broken symlinks (Linux `mkdir` returns `EEXIST` without dereferencing broken symlinks -> caught by `os.lstat`), and `ELOOP` swap races (`test_pf02_ensure_dirs_rejects_symlinks_and_preserves_external_targets`). Error messages identify only safe configured labels (`locks_dir`, `journal_dir`, `tmp_dir`, etc.) without exposing external target paths.
- **Unrelated dirs & repeated calls preserved**: Non-private subdirs (`store/`, `environments/`, etc.) and existing files are untouched; repeated `ensure_dirs()` calls remain idempotent.
- **Repo-wide private/temp dir audit**: Replaced direct `.tmp_dir.mkdir` calls verified in `resolver.py:644`, `store.py:351`, and `adopt.py:361` (now calling `config.ensure_dirs()`). Only standalone `extract_wheel_to_store()` (`src/pyshare/wheel.py:364`) retains `tmp_dir.mkdir(parents=True, exist_ok=True)` as an internal helper fallback (all normal PyShare callers call `ensure_dirs()` beforehand).

---

## 5. Independent Regression Verification (Python 3.13 & Python 3.14)

Executed independently during this audit (`TMPDIR=/home/kali/.pyshare/tmp PYTHONPATH=src`, offline, isolated temporary `PYSHARE_HOME` dirs):

### Targeted Suite (`64 passed, 0 failed, 0 skipped`)
Files: `tests/test_p3_2b_1_central_store_only.py`, `tests/test_p3_2b_build_cache_cli.py`, `tests/test_p3_2a_security_fixes.py`, `tests/test_p3_2a_build_core.py`, `tests/test_store_and_abi.py`, `tests/test_p1_concurrency.py`, `tests/test_p1_recovery.py`, `tests/test_p1_failures.py`, `tests/test_p2_dependency_engine.py`:

| Interpreter | Version | Exit | Result | Warnings | Duration |
|---|---|---:|---|---|---|
| `/home/kali/.pyshare/environments/MCPGeminiVideo/bin/python` | `3.13.15` | `0` | **64 passed, 0 failed, 0 skipped** | 1 *(pre-existing `duppkg` zipfile test warning)* | `37.47s` |
| `/usr/bin/python3` | `3.14.10` | `0` | **64 passed, 0 failed, 0 skipped** | 1 *(pre-existing `duppkg` zipfile test warning)* | `24.87s` |

### Complete Regression Suite (`132 passed, 0 failed, 0 skipped`)
Command: `TMPDIR=/home/kali/.pyshare/tmp PYTHONPATH=src <python> -m pytest -q`:

| Interpreter | Version | Exit | Result | Warnings | Duration |
|---|---|---:|---|---|---|
| `/home/kali/.pyshare/environments/MCPGeminiVideo/bin/python` | `3.13.15` | `0` | **132 passed, 0 failed, 0 skipped** | 1 *(pre-existing `duppkg` zipfile test warning)* | `40.49s` |
| `/usr/bin/python3` | `3.14.10` | `0` | **132 passed, 0 failed, 0 skipped** | 1 *(pre-existing `duppkg` zipfile test warning)* | `115.94s` |

*(No tests were modified or skipped. Live Python `3.10` remains unavailable on host; `>=3.10` `toml_compat` is covered by unit mocks.)*

---

## 6. Repository-Wide Cache & Temporary-Artifact Integrity Findings

- Verified `0` references to `BuildCache`, `build_cache`, `wheel_cache`, `acquire_wheel`, `cache-stage`, `cache_hit`, `cache_key`, or `build_cache_bytes` in `src/`, `README.md`, or `pyproject.toml`.
- `cache/metadata/` (`MetadataIndex`) stores small resolver metadata JSON only—never `.whl`/`.tar.gz` archives.
- Central Store (`~/.pyshare/store/`) is the sole persistent shared package layer; standalone `pyshare build` outputs persist only in user-requested `--out-dir`/`dist/`.

---

## 7. Finding Closure Classification

| Finding | Classification | Verification Status | Notes |
|---|---|---|---|
| **F-01** (Store-first wheel SHA-256) | **Closed** | Independently verified in code + tests | Enforced across `store.py`, `solver.py`, `project.py`, `build_engine.py`, `resolver.py`, `lockfile.py`. |
| **F-02** (Legacy cache cleanup guidance) | **Closed** | Independently verified in docs + `README.md` | `pyshare recover` state mutation explicitly warned; inspect-first explicit-confirmation guidance in place. |
| **F-03** (FD-relative cleanup & `gc_shared` window) | **Closed** | Independently verified in `journal.py`, `resolver.py`, `build_engine.py` | `_rmtree_dir_fd_safe()` & `gc_shared` hold reliably through cleanup & journal removal. |
| **F-04** (`uninstall()` tag check parity) | **Closed** | Independently verified in `project.py` | Unified via `_ensure_store_items()`. |
| **PF-01** (SDist vs wheel hash separation & pre-build check) | **Closed** | Independently verified in code + `test_pf01_*` | Clean separation without false provenance claims. |
| **PF-02** (`ensure_dirs()` symlink-safe `0o700` initialization) | **Closed** | Independently verified in `config.py` + `test_pf02_*` | Step-by-step `O_NOFOLLOW` + `fstat` + `fchmod` prevents external `chmod`. |

---

## 8. Remaining Low-Severity Limitations & Observations

All items below are low-risk observations only and do not block P3.2b.1 acceptance:
1. **`[LO-01]` Ancestor path above `self.home` & regular-file top dir (`src/pyshare/config.py:70-85`)**: System ancestor symlinks above `self.home` (e.g. `/var -> /private/var` on other OSes) are permitted intentionally; if an unexpected regular file exists right at `home`/`store_dir`/`registry_dir`/`cache_dir`, `Path.mkdir(exist_ok=True)` raises raw `FileExistsError` rather than `ConfigError`. Also `extract_wheel_to_store()` (`wheel.py:364`) uses `tmp_dir.mkdir(parents=True, exist_ok=True)` if invoked directly outside `PackageStore`/`ProjectManager`.
2. **`[LO-02]` Repeated rebuild on pinned SDist**: Because Store has no `sdist_sha256` column, repeated `allow_sdist=True` installs with a pinned tarball hash re-download and verify the tarball before ingesting, trading extra build work for provenance honesty.
3. **`[LO-03]` Adversarial UID / broken-symlink unit tests**: UID mismatch (`config.py:103, 125, 157`), symlinked `home` (`line 70`), and broken symlink `tmp_dir` paths are verified by source inspection rather than dedicated mock cases in `test_pf02`.
4. **`[LO-04]` Multi-wheelhouse same `(version, tag_key)` & POSIX assumptions**: `CompositeArtifactProvider` (`solver.py:140-169`) uses first-wheelhouse-wins across multiple `--find-links` directories; `O_NOFOLLOW` / `O_DIRECTORY` protections assume Linux/POSIX kernels; live Python `3.10` is untested on this host.

---

## 9. Production-Readiness Assessment & Recommended Next Action

### Production-Readiness Assessment
The **P3.2b.1 Central Store Only** source tree in `/home/kali/Desktop/Pyshare` is **clean, architecturally consistent, well-tested across Python `3.13.15` and `3.14.10`, and ready for acceptance (`ACCEPT`)**. Note that the live production installation (`/home/kali/.pyshare-app/`) still runs the prior deployed revision and was intentionally untouched during development.

### Recommended Next Action
1. Review the uncommitted P3.2b.1 diff and reports (`P3_2B_1_*.md`), then authorize committing & pushing P3.2b.1 to `main` (cleaning or keeping docs as desired).
2. Perform a dedicated preflight/controlled production deployment **only when explicitly ready**, following PyShare's existing backup + atomic deployment procedure (keeping any legacy `~/.pyshare/cache/{wheels,builds}` cleanup strictly inspect-first & separately confirmed).
3. Proceed to **P3.2c** (connecting `acquire_temporary_wheel(..., allow_sdist=True)` to the native PEP 517 `BuildEngine`) on top of the clean P3.2b.1 commit.

---
*End of Independent Final Acceptance Audit — Stopping cleanly and awaiting user authorization.*
