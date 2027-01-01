# PyShare P3.2b.1 — Final Two Conditional Fixes Report (`PF-01` & `PF-02`)

- **Task Phase**: `P3.2b.1` Final Conditional Remediation (Development Only; No Production Deployment)
- **Repository**: `/home/kali/Desktop/Pyshare`
- **Branch / Base HEAD**: `main` @ `5615a4644ed05be535301972f503b2a45cc66200`
- **Audit Reference Preserved Unchanged**: `docs/P3_2B_1_FINAL_POST_FIX_ACCEPTANCE_AUDIT.md`

---

## 1. PF-01 — SDist vs Wheel Hash Semantics & Store-First Provenance

### Root Cause
In `src/pyshare/resolver.py` (`_resolve_with_pip()`), `dl_info["archive_info"]["hashes"]["sha256"]` captures the hash of whatever archive pip resolved—either a `.whl` or a `.tar.gz`/`.zip` source distribution (`is_wheel=False`, `tag_key=None`). After `F-01`, `ProjectManager._ensure_store_items()` and `resolve_plan()` forwarded `rpkg.sha256` unconditionally into `PackageStore.find_compatible(expected_sha256=...)`, which compares `expected_sha256` against `store_packages.wheel_sha256`. For any sdist carrying an archive hash, that compared a **source tarball SHA-256** against a **built wheel SHA-256**, causing false `StoreError` conflicts whenever a compatible wheel was already in the Central Store. Furthermore, `acquire_temporary_wheel()` invoked `pip wheel` on sdists without verifying an expected source archive SHA-256 prior to executing the build backend.

### Design Decision & Implemented Fix
1. **Explicit archive digest separation (`src/pyshare/resolver.py:92-120`, `600-615`, `685-735`)**:
   - Added `sdist_sha256: str | None = None` alongside `sha256: str | None` on `ResolvedPackage`, plus explicit read accessors `expected_wheel_sha256` (`self.sha256 if self.is_wheel else None`) and `expected_sdist_sha256` (`None if self.is_wheel else (self.sdist_sha256 or self.sha256)`).
   - `_resolve_with_pip()` stores wheel hashes in `sha256` (`sdist_sha256=None`) and sdist hashes (from `archive_info.hashes.sha256` or URL `#sha256=...` fragments) in `sdist_sha256` (`sha256=None`). `_resolve_with_uv_then_pip()` preserves `sdist_sha256`.
2. **Pre-build SDist hash verification (`src/pyshare/resolver.py:765-875`)**:
   - Inside `acquire_temporary_wheel()` when `not pkg.is_wheel`:
     - Local `file://` sdists are verified via `compute_sha256(local_sdist) == expected_sdist_sha` **before** calling `pip wheel` (and caller-owned `file://` files are never deleted or modified; missing `file://` fails immediately).
     - Remote/index pinned sdists (`expected_sdist_sha` present) are first downloaded into `work_dir / "sdist"` using `pip download --no-deps --no-binary :all:`, verified byte-for-byte via `compute_sha256(dl_sdist) == expected_sdist_sha` **before** running `pip wheel` on that verified tarball. Because `work_dir / "sdist"` lives inside the journaled `wheelbuild-*` staging directory, it is cleaned deterministically in `finally:`.
3. **Store-First Provenance Semantics (`src/pyshare/project.py:356-399`, `src/pyshare/resolver.py:355-395`, `src/pyshare/build_engine.py:211-225`)**:
   - **Wheels (`is_wheel=True`)**: Store-first lookup matches `(canonical_name, version, env_tags)` and checks `expected_sha256=rpkg.expected_wheel_sha256`, `expected_tag_key=rpkg.tag_key`. Matches reuse Store without download/network; mismatches raise `StoreError`.
   - **Unpinned SDists (`is_wheel=False`, `expected_sdist_sha256 is None`)**: Store-first lookup runs with `expected_sha256=None`, `expected_tag_key=None`, reusing an existing verified compatible Store wheel directly with zero network download or rebuild.
   - **Pinned SDists (`is_wheel=False`, `expected_sdist_sha256` set)**: Because PyShare's Central Store preserves existing uniqueness/schema without a separate source-provenance archive cache, an existing Store wheel cannot prove it was built from that exact tarball digest. Therefore Store-first reuse does **not** treat the Store entry as satisfying the pinned sdist constraint (and `resolve_plan()` marks it under `to_acquire`, not `reused_from_store`). PyShare downloads and verifies the sdist tarball digest pre-build, builds a temporary wheel, and calls `store.ingest_wheel()`: if the resulting wheel's `wheel_sha256` matches an existing Store entry, Store verifies and reuses it; if it differs, `ingest_wheel()` raises `StoreError` without overwriting Store contents.
   - **Lockfile enforcement**: `pyshare.lock` continues recording and checking the resulting `wheel_sha256` of installed Store packages (`verify_lockfile_artifacts` in `src/pyshare/lockfile.py:269-307`), rejecting lockfile digest or Store hash mismatches.

---

## 2. PF-02 — Symlink-Safe Private Directory Initialization

### Root Cause
`PyShareConfig.ensure_dirs()` (`src/pyshare/config.py`) previously ran `directory.mkdir(parents=True, exist_ok=True)` followed by path-based `os.chmod(private_dir, 0o700)` on `locks_dir`, `journal_dir`, and `tmp_dir`. If an adversary or misconfiguration planted a symlink at `tmp_dir`, `locks_dir`, `journal_dir` (or their `registry`/`cache` parent), `mkdir(exist_ok=True)` succeeded through the symlink and `os.chmod()` modified the external target's permissions.

### Implemented Fix (`src/pyshare/config.py:66-152`, `src/pyshare/store.py:350-355`, `src/pyshare/adopt.py:360-365`, `src/pyshare/resolver.py:632-650`)
1. Added explicit `os.path.islink()` rejection on `self.home` and top-level PyShare subdirs (`store`, `environments`, `registry`, `cache`) in `ensure_dirs()`.
2. Implemented `_ensure_private_dir_safe(parent_name, leaf_name, label)` using step-by-step `dir_fd` operations (`O_RDONLY | O_DIRECTORY | O_NOFOLLOW` on Linux):
   - Opens `self.home` with `O_NOFOLLOW` and checks ownership (`st_uid == euid` when `euid != 0`).
   - Creates/validates `parent_name` (`registry` / `cache`) via `os.mkdir(..., dir_fd=home_fd)`, `os.lstat`, `O_NOFOLLOW` open, and `os.fstat` ownership check.
   - Creates/validates `leaf_name` (`locks`, `journal`, `tmp`) via `os.mkdir(leaf, 0o700, dir_fd=parent_fd)`, `os.lstat`, rejects `S_ISLNK` / non-dir explicitly, opens `leaf_fd` atomically via `O_NOFOLLOW` (catching symlink-swap `ELOOP` races), checks ownership (`fstat`), and sets `0o700` strictly via `os.fchmod(leaf_fd, 0o700)` if needed.
   - Raises `ConfigError` identifying only the configured label (`locks_dir`, `journal_dir`, `tmp_dir`, `cache`, `registry`, `home`) without leaking external symlink target paths.
   - Preserves existing valid directories, contents, and non-private directory permissions (`store`, etc.), remaining safe across repeated and concurrent invocations.
3. Replaced bare `.tmp_dir.mkdir(parents=True, exist_ok=True)` calls in `resolver.py` (`_resolve_with_pip`), `store.py` (`remove_unused_entry`), and `adopt.py` (`_adopt_distribution`) with `config.ensure_dirs()`.

---

## 3. Exact Source References

- `src/pyshare/resolver.py`: lines `92-120` (`ResolvedPackage.expected_wheel_sha256` / `expected_sdist_sha256`), `355-395` (`resolve_plan`), `600-615` (`_resolve_with_uv_then_pip`), `632-735` (`_resolve_with_pip`), `751-915` (`acquire_temporary_wheel`).
- `src/pyshare/project.py`: lines `356-399` (`_ensure_store_items`).
- `src/pyshare/build_engine.py`: lines `211-225` (`_resolve_and_populate_build_env`).
- `src/pyshare/config.py`: lines `66-152` (`ensure_dirs`, `_ensure_private_dir_safe`).
- `src/pyshare/store.py`: line `351` (`remove_unused_entry` using `self.config.ensure_dirs()`).
- `src/pyshare/adopt.py`: line `361` (`_adopt_distribution` using `config.ensure_dirs()`).
- `docs/P3_2B_1_CENTRAL_STORE_ONLY_IMPLEMENTATION_REPORT.md`: Section 5 updated for pinned vs unpinned sdist provenance.
- `tests/test_p3_2b_1_central_store_only.py`: lines `749-1035` (`test_pf01_sdist_vs_wheel_hash_semantics_and_provenance`, `test_pf02_ensure_dirs_rejects_symlinks_and_preserves_external_targets`).

---

## 4. New Regression Tests Added

1. **`test_pf01_sdist_vs_wheel_hash_semantics_and_provenance`**:
   - Verifies `_resolve_with_pip()` maps tarball hashes to `sdist_sha256` with `sha256=None` and `expected_wheel_sha256=None`.
   - Verifies mismatching downloaded and local `file://` sdist hashes fail cleanly (`WheelError`) **before** `pip wheel` is executed.
   - Verifies full `allow_sdist=True` installation ingests built wheel cleanly, removes temp `wheelbuild-*` + `sdist/`, and enforces `pyshare.lock` `wheel_sha256`.
   - Verifies unpinned sdist reuses existing compatible Store wheel directly without download/build; verified pinned sdist is marked `to_acquire` by `resolve_plan()`, verifies sdist digest pre-build, preserves Store on `StoreError` conflict if built wheel differs, and succeeds cleanly if built wheel matches.
2. **`test_pf02_ensure_dirs_rejects_symlinks_and_preserves_external_targets`**:
   - Verifies `tmp_dir`, `locks_dir`, `journal_dir` are initialized `0o700`, files inside are preserved on repeated `ensure_dirs()`, and non-private subdirs keep existing permissions.
   - Verifies symlinked `tmp_dir`, `locks_dir`, `journal_dir`, and symlinked parent `cache` raise `ConfigError` mentioning only the safe label (not the external target path) and leave external targets' permissions untouched (`0o755`).
   - Verifies simulated `ELOOP` symlink replacement between `lstat` and `open(..., O_NOFOLLOW)` raises `ConfigError`.

---

## 5. Independent Test Results (Python 3.13 & Python 3.14)

Executed offline with `TMPDIR=/home/kali/.pyshare/tmp PYTHONPATH=src` in isolated temporary `PYSHARE_HOME` dirs after final code and test edits:

### Focused Suites (`57 passed, 0 failed`)
Files: `tests/test_p3_2b_1_central_store_only.py`, `tests/test_p3_2b_build_cache_cli.py`, `tests/test_p3_2a_security_fixes.py`, `tests/test_p3_2a_build_core.py`, `tests/test_p1_failures.py`, `tests/test_p1_concurrency.py`, `tests/test_p2_dependency_engine.py`:

| Interpreter | Version | Command Summary | Result | Warnings | Duration |
|---|---|---|---|---|---|
| `/home/kali/.pyshare/environments/MCPGeminiVideo/bin/python` | `3.13.15` | `pytest -q <7 focused files>` | **57 passed, 0 failed** | 1 *(pre-existing `duppkg` zipfile test warning)* | `18.31s` |
| `/usr/bin/python3` | `3.14.10` | `pytest -q <7 focused files>` | **57 passed, 0 failed** | 1 *(pre-existing `duppkg` zipfile test warning)* | `32.24s` |

### Complete Regression Suite (`132 passed, 0 failed`)

| Interpreter | Version | Command | Result | Warnings | Duration |
|---|---|---|---|---|---|
| `/home/kali/.pyshare/environments/MCPGeminiVideo/bin/python` | `3.13.15` | `pytest -q` | **132 passed, 0 failed** | 1 *(pre-existing `duppkg` zipfile test warning)* | `54.44s` |
| `/usr/bin/python3` | `3.14.10` | `pytest -q` | **132 passed, 0 failed** | 1 *(pre-existing `duppkg` zipfile test warning)* | `45.24s` |

---

## 6. Remaining Limitations

1. **Ancestor directories above `self.home`**: `_ensure_private_dir_safe()` validates `self.home`, intermediate `registry`/`cache` dirs, and `locks`/`journal`/`tmp` via `O_NOFOLLOW` descriptors; POSIX does not enforce `O_NOFOLLOW` along system ancestor paths above `self.home` (e.g., `/var -> /private/var`).
2. **POSIX `O_NOFOLLOW` / `O_DIRECTORY`**: Linux/POSIX hosts provide `O_NOFOLLOW`, `O_DIRECTORY`, and `os.fchmod`; `getattr(os, ..., 0)` defaults would offer weaker symlink protection on non-POSIX platforms.
3. **Live Python 3.10**: Not installed on host (`3.13.15` and `3.14.10` tested live).

---

## 7. Git Status & Production Safety Confirmation

- **Branch / Base HEAD**: `main` @ `5615a4644ed05be535301972f503b2a45cc66200` (changes remain uncommitted; no commit, push, reset, or deployment performed).
- **Production & user data untouched**: `/home/kali/.pyshare-app`, `/home/kali/.local/bin/pyshare`, `/home/kali/.pyshare`, SQLite registry, legacy caches, `AIENG`, lockfiles, and all existing project environments remain untouched.

---
*End of Final Two Conditional Fixes Report — Stopping here and awaiting explicit review/authorization.*
