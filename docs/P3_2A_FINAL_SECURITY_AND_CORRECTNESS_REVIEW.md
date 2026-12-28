# PyShare P3.2a — Independent Final Code & Security Review

**Review Type**: Strictly Read-Only Code & Security Audit  
**Reviewed Commit**: `8e2352238330dae20df7161fcd7d067fc39efdc9`  
**Implementation Report Audited**: `docs/P3_2A_BUILD_CORE_IMPLEMENTATION_REPORT.md`  
**Production Safety**: Verified no changes made to `src/`, `tests/`, `pyproject.toml`, `/home/kali/.pyshare-app/`, `/home/kali/.local/bin/pyshare`, `~/.pyshare/`, or `AIENG`.

---

## Executive Verdict

**CONDITIONAL ACCEPT (Hold P3.2b Until Mandatory Fixes Complete)**

The P3.2a foundation (`toml_compat.py`, PEP 518 `[build-system]` validation, `python -I` subprocess worker with pipe-separated control FDs, Store-backed ephemeral `build-env-*` isolation, lock ordering, and `package_build` transaction journaling) is architecturally sound and safe as an **unexposed development milestone** (`108/108` passing in isolated tests).

However, direct code inspection revealed **1 High** archive-extraction ordering bypass, **2 Medium** reliability/security issues (unbounded zip symlink read + uncaught `BrokenPipeError`/FD inheritance in `pep517.py`/`_pep517_worker.py`, plus concurrent `gc_exclusive` startup contention during parallel builds), and **2 Low** hardening defects. Because **P3.2b** introduces cached builds and user-facing `pyshare build` CLI execution on arbitrary archives, **Issues F-01 through F-04 below must be fixed and regression-tested before beginning P3.2b**.

---

## 1. Detailed Findings

### [F-01] HIGH (Confirmed) — Archive Symlink-Ancestor Bypass & Implicit Directory Collision via Entry Ordering
- **References**:
  - `src/pyshare/sdist.py`: `_check_ancestor_not_symlink` (lines 262–268), `_check_symlink_chains` (lines 271–279), `_extract_tar_safe` (lines 346–405, 408–425), `_extract_zip_safe` (lines 495–535, 540–558).
- **Issue**:
  1. In Pass 1, `_check_ancestor_not_symlink(rel, symlinks)` only checks the `symlinks` dictionary populated *so far* during sequential iteration. If an archive places `pkg-1.0/sub/payload.py` **before** a symlink entry `pkg-1.0/sub`, `_check_ancestor_not_symlink` passes for `sub/payload.py`.
  2. Implicit parent directories (`"sub"`) created by `dst.parent.mkdir(parents=True, exist_ok=True)` are not registered in `seen_paths`. A subsequent symlink or regular file named `"sub"` collides in Pass 2 at `os.symlink`/`open()`, raising an unhandled `FileExistsError` / `IsADirectoryError` rather than `SdistError` (and leaving path validation bypass risks if combined with reordered entries).
  3. `_check_symlink_chains(symlinks)` only walks exact dictionary keys (`while cur in symlinks`) and does not resolve multi-segment targets whose intermediate prefixes are symlinks (e.g., symlink `a -> dir`, symlink `b -> a/sub`).
- **Verification Status**: **Confirmed** in source inspection (no test covers out-of-order `child-before-symlink` archives).
- **Required Fix**: Build the complete normalized entry map `(rel -> kind)` and implicit parent directory set across the whole archive *first*, reject any file/symlink colliding with explicit or implicit directories cleanly as `SdistError`, then validate symlink targets, chains (across path prefixes), and ancestor-not-symlink checks over the **complete** table before extracting any entry; also verify `not dst.parent.is_symlink()` and safe non-following open before writing.

---

### [F-02] MEDIUM (Confirmed) — Unbounded Zip Symlink Memory Read & Uncaught Decompression/Truncated-Stream Exceptions
- **References**:
  - `src/pyshare/sdist.py`: `_extract_zip_safe` (lines 501–505, 557–567), `_extract_tar_safe` (lines 325–326, 441–449).
- **Issue**:
  1. `_extract_zip_safe` checks `if info.file_size > 4096:` (line 502) and then calls `zf.read(info)` (line 504). Because ZIP headers can spoof `file_size = 1` for a massive compressed payload, `zf.read(info)` can allocate unbounded memory in Pass 1 before `_stream_copy_bounded()` ever runs. Additionally, non-UTF-8 symlink payloads raise raw `UnicodeDecodeError` instead of `SdistError`.
  2. Corrupt/truncated archives failing inside `tf.getmembers()` (line 326) or during `_stream_copy_bounded` reads raise raw `tarfile.TarError`, `zipfile.BadZipFile`, `zlib.error`, `lzma.LZMAError`, or `EOFError` instead of `SdistError` (because `try/except` wraps only `tarfile.open()` / `zipfile.ZipFile()` instantiation, not reading members).
- **Verification Status**: **Confirmed** in source inspection.
- **Required Fix**: Stream symlink payloads with bounded `sf.read(4097)` checking `len(raw) > 4096` and decode inside `try/except UnicodeDecodeError`; wrap member enumeration and extraction streams to convert archive/decompression errors cleanly into `SdistError`.

---

### [F-03] MEDIUM (Confirmed) — Uncaught `BrokenPipeError` + Unreaped Child Process in `run_pep517_hook` & Inheritable `control_fd` in Grandchildren
- **References**:
  - `src/pyshare/pep517.py`: `run_pep517_hook` (lines 222–240).
  - `src/pyshare/_pep517_worker.py`: `main` (lines 187–213).
- **Issue**:
  1. In `pep517.py` lines 222–233, if the spawned worker process exits prematurely (e.g., invalid/non-Python executable or crash before reading `req_r`), `os.write(req_w, ...)` raises uncaught `BrokenPipeError` (`OSError`). `proc.communicate()` / `proc.wait()` is skipped in that exception path, leaking an unreaped child process and losing captured `stderr` diagnostics instead of raising `BuildBackendError`.
  2. `ctrl_w` is passed with `os.set_inheritable(ctrl_w, True)`. Inside `_pep517_worker.py`, `main()` does not clear inheritable (`CLOEXEC`) on `args.control_fd` before executing `hook_fn()`. Any long-lived child process or daemon spawned by a backend inherits `control_fd`, potentially keeping `ctrl_r` open after `_pep517_worker` exits cleanly.
- **Verification Status**: **Confirmed** in source inspection.
- **Required Fix**: Catch `(BrokenPipeError, OSError)` on `os.write(req_w, ...)` in `pep517.py` and still reap `proc.communicate(timeout=timeout)` to produce a structured `BuildBackendError`; call `os.set_inheritable(args.control_fd, False)` immediately upon entering `_pep517_worker.main()`.

---

### [F-04] MEDIUM (Potential Contention) — Unconditional `gc_exclusive` Serialization via `recover_pending_transactions()` in `BuildEngine.build()`
- **References**:
  - `src/pyshare/build_engine.py`: `BuildEngine.build` (lines 284, 310–326).
  - `src/pyshare/journal.py`: `recover_pending_transactions` (lines 251–271), `_recover_locked` (lines 274–395).
- **Issue**:
  - `BuildEngine.build()` calls `recover_pending_transactions(self.config, self.db)` before starting. Whenever any sibling `BuildEngine.build()` or `ProjectManager.install()` has an active `build-*` dir in `config.tmp_dir` or live journal file in `journal_dir`, `recover_pending_transactions()` sees non-empty directories and attempts to acquire `locks.gc_exclusive()`, blocking up to `DEFAULT_LOCK_TIMEOUT` (30s) until the running build/install releases `gc_shared`.
  - There is **no deadlock** within a single process (locks follow strict order: `recover` finishes `gc_exclusive` -> `build` acquires `gc_shared` (1) -> `store.ingest_wheel` acquires `store_entry_lock` (3) -> `db` acquires `registry_lock` (4)), and cross-process recovery does safely skip live PIDs. However, this effectively **serializes concurrent builds or times out concurrent long builds (>30s)**.
- **Verification Status**: **Confirmed lock interaction / Potential concurrency bottleneck** when multiple builds run concurrently.
- **Required Fix / Design Consideration**: Do not block `BuildEngine.build()` on `gc_exclusive` for live sibling builds—either inspect journals non-blockingly for stale PIDs before deciding whether `gc_exclusive` is needed, or perform lock-timeout tolerance / non-blocking `recover_pending_transactions(wait=False)` on build startup while leaving blocking recovery to `pyshare recover` and `pyshare gc`.

---

### [F-05] LOW (Confirmed) — `_recover_package_build()` Validates Symlink Target Instead of Symlink Link Location
- **References**:
  - `src/pyshare/journal.py`: `_recover_package_build` (lines 941–973).
- **Issue**: `_recover_package_build` resolves `resolved = candidate.resolve()` and checks `resolved.is_relative_to(tmp_root)` and `resolved.name.startswith(_BUILD_OWNED_DIR_PREFIXES)`, then calls `if candidate.is_symlink(): candidate.unlink()`. If a malformed/forged journal placed `candidate` outside `tmp_dir` (e.g., `/tmp/some-link -> ~/.pyshare/cache/tmp/build-env-abc`), `resolved` would satisfy the check and `unlink()` would remove the external symlink rather than rejecting the out-of-scope path.
- **Verification Status**: **Confirmed** in source inspection.
- **Required Fix**: Check `candidate.parent.resolve().is_relative_to(tmp_root)` and `candidate.name.startswith(_BUILD_OWNED_DIR_PREFIXES)` *before* unlinking symlinks or deleting directories.

---

### [F-06] LOW (Confirmed) — `BuildEngine.build()` `finally` Cleanup Omits `make_writable_recursive()`
- **References**:
  - `src/pyshare/build_engine.py` (lines 585–599) vs `src/pyshare/journal.py` (line 971).
- **Issue**: Unlike `_recover_package_build`, `BuildEngine.build()`'s `finally` calls bare `shutil.rmtree(d)`. If a backend or unpacked sdist creates a read-only (`0555`) directory inside `build-src-*` or `build-out-*`, `shutil.rmtree` fails with `PermissionError`, sets `cleanup_ok = False`, and leaves both the directory and the `package_build` journal entry behind.
- **Verification Status**: **Confirmed** in source inspection.
- **Required Fix**: Call `make_writable_recursive(d)` prior to `shutil.rmtree(d)` in `BuildEngine.build()`'s `finally` cleanup loop.

---

### [F-07] INFORMATIONAL — Verification by Audit Area

| Review Area | Verified Behavior | Notes |
|---|---|---|
| **TOML Compatibility** | Verified `pyproject.toml:14` (`"tomli>=2.0; python_version < '3.11'"`) and `src/pyshare/toml_compat.py`. | `grep` confirmed zero direct `tomllib`/`tomli` imports outside `toml_compat.py`. `tomli` is not installed/required on 3.11+. |
| **Worker Bootstrap & Control Channel** | Verified `_pep517_worker.py` has zero `pyshare.*` or third-party imports, runs under `python -I`, strips `GITHUB_TOKEN`/`PYTHONPATH`, enforces `backend-path` containment in both `sdist.py` and `_pep517_worker.py`, kills process group via `os.killpg` on timeout, and isolates stdout/stderr from `--control-fd`. | See **F-03** for early-exit `BrokenPipeError` and `CLOEXEC`. |
| **Build Isolation & Store/Project Boundaries** | Verified `BuildEngine` resolves static + dynamic build deps against target `build_env_info`, links verified store entries via `link_package_to_env()`, validates built `.whl` with `validate_wheel()` + `is_tag_set_compatible()`, copies output atomically to `out_dir`, never mutates target project env/manifest/lockfile, and never registers built outputs in `store_packages`. | Sound architecture; see **F-06** for cleanup hardening. |
| **Journal & Locking Order** | Verified `tx = journal.begin("package_build", ...)` occurs *before* creating `owned_dirs`, phase transitions precede side effects, and locks follow `gc (1) < store (3) < registry (4)`. | See **F-04** (concurrent build blocking on `gc_exclusive`) and **F-05** (external symlink guard). |

---

## 2. Missing Test Coverage

Direct inspection of `tests/test_p3_2a_build_core.py` identified the following gaps:

1. **Out-of-order archive attacks (F-01)**: `child-before-symlink` ordering (`pkg-1.0/sub/file` before `pkg-1.0/sub -> ...`), implicit directory vs later symlink/file collision, and multi-component symlink chain resolution.
2. **Zip symlink decompression bomb & corrupt truncated archive error wrapping (F-02)**: Zip `S_IFLNK` entry spoofing `file_size=1` with large compressed body, malformed UTF-8 zip symlink, and truncated `.tar.gz`/`.zip` asserting `SdistError` instead of raw stdlib errors.
3. **Early worker startup crash (`BrokenPipeError` / zombie check) & grandchild FD inheritance (F-03)**: Failing `python_executable` exiting before reading `--request-fd`, and backend spawning a background process while `control_fd` is open.
4. **Cross-version / ABI isolated build verification**: Running `BuildEngine` from Python `3.14.10` targeting the existing Python `3.13.15` interpreter (`target_python`), plus asserting incompatible ABI wheel output (e.g., `cp314` wheel produced for `3.13` target) raises `CompatibilityError`.
5. **Dynamic build-dependency version-conflict/rebuild path**: Triggering `need_rebuild=True` in `BuildEngine._resolve_and_populate_build_env` (`build_engine.py:227-235`) when `get_requires_for_build_wheel` forces a different version of an already-linked build dependency.
6. **Concurrent build + GC/build interaction**: Two builds (or build + `pyshare gc`) validating lock behavior and ensuring active `package_build` directories are never prematurely swept by `recover_pending_transactions`.
7. **Live Python 3.10 runtime test**: Environmental limitation on host (only `3.13.15` and `3.14.10` present); Python 3.10 `tomli` selection remains covered via mocked unit test (`select_toml_backend`).

---

## 3. Mandatory Fix List Before Starting P3.2b

1. **[F-01] High**: Fix full-archive normalization, implicit-parent collision detection, and order-independent symlink-ancestor/chain validation in `src/pyshare/sdist.py` (`_extract_tar_safe`, `_extract_zip_safe`).
2. **[F-02] Medium**: Bound zip symlink target reads (`4097` bytes) and wrap archive/decompression read errors (`TarError`, `BadZipFile`, `zlib.error`, `EOFError`, `UnicodeDecodeError`) into `SdistError` in `src/pyshare/sdist.py`.
3. **[F-03] Medium**: Handle `BrokenPipeError` + reap child process cleanly in `src/pyshare/pep517.py:run_pep517_hook`, and set `os.set_inheritable(args.control_fd, False)` on startup in `src/pyshare/_pep517_worker.py`.
4. **[F-04] Medium**: Make startup recovery in `BuildEngine.build()` non-blocking when live `gc_shared` builds/installs are active (avoiding 30s serialization/timeout contention under concurrent builds).
5. **[F-05] Low**: Fix `_recover_package_build()` symlink containment check in `src/pyshare/journal.py` to check `candidate.parent.resolve().is_relative_to(tmp_root)` prior to `unlink()`.
6. **[F-06] Low**: Call `make_writable_recursive(d)` before `shutil.rmtree(d)` in `BuildEngine.build()`'s `finally` block.
7. **Add missing regression tests** covering items 1–6 (cross-version 3.14->3.13 build + ABI mismatch rejection, out-of-order archive traversal, spoofed zip symlink bomb, early worker exit, dynamic dep rebuild, and `0555` dir cleanup).
