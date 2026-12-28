# PyShare P3.2a — Native PEP 517/518 Build Core Implementation Report

**Status**: Development Implementation Complete & Verified (Not Deployed to Production)  
**Baseline Commit**: `8b017eeee6a1f25f9f648b9ec2ba25c385522dcc`  
**Scope**: PyShare P3.2a Core PEP 517/518 Build Infrastructure (`src/` + `tests/` + `pyproject.toml`)  
**Production Safety**: `/home/kali/.pyshare-app/`, `/home/kali/.local/bin/pyshare`, `/home/kali/.pyshare/` store/registry/environments, and `AIENG` remain completely untouched.

---

## 1. Exact Modules Changed & Added

| File | Action | Purpose |
|---|---|---|
| `pyproject.toml` | Modified | Kept `requires-python = ">=3.10"` and added conditional `"tomli>=2.0; python_version < '3.11'"` without adding `tomli` to Python 3.11+ environments. |
| `src/pyshare/exceptions.py` | Modified | Added `BuildError`, `SdistError`, `BuildBackendError`, and `BuildTimeoutError` under `PyShareError`. |
| `src/pyshare/toml_compat.py` | Created | Centralized TOML abstraction (`select_toml_backend`, `loads_toml`, `load_toml_file`) using stdlib `tomllib` on Python 3.11+ and `tomli>=2` on Python 3.10. |
| `src/pyshare/sdist.py` | Created | PEP 518 `pyproject.toml` `[build-system]` parser (`parse_build_system`, `validate_backend_paths`, `validate_build_backend_spec`) and two-pass bounded sdist archive extractor (`extract_sdist_safe`) supporting `.tar.*` and `.zip`. |
| `src/pyshare/_pep517_worker.py` | Created | Pure-stdlib subprocess worker executed with `python -I`, executing PEP 517 hooks cleanly over dedicated control FDs (`--request-fd`, `--control-fd`). |
| `src/pyshare/pep517.py` | Created | Host-side PEP 517 subprocess dispatcher (`run_pep517_hook`, `build_sanitized_subprocess_env`), process-group timeout termination, and strict stdout/stderr separation. |
| `src/pyshare/build_engine.py` | Created | `BuildEngine` orchestrating task-owned build directories under `config.tmp_dir`, Store-backed isolated `build-env-*` venvs (`--without-pip` + `link_package_to_env`), dynamic build-requirement resolution, wheel validation, and atomic output placement. |
| `src/pyshare/journal.py` | Modified | Added `package_build` transaction recovery (`_recover_package_build`), `owned_dirs` live-path protection, and `build-*` orphan directory prefixes scoped strictly inside `config.tmp_dir`. |
| `tests/test_p3_2a_build_core.py` | Created | 11 deterministic offline tests covering TOML compatibility, `[build-system]` validation, all 5 PEP 517 hooks, isolation, security/traversal rejection, channel separation, timeouts, recovery, and zero project/store leakage. |

---

## 2. PEP 517 Hooks Supported

`src/pyshare/_pep517_worker.py` and `src/pyshare/pep517.py` explicitly support:

1. `get_requires_for_build_wheel` (optional per PEP 517; defaults to `[]` if omitted by backend)
2. `prepare_metadata_for_build_wheel` (optional per PEP 517; returns `hook_missing=True` cleanly if unimplemented)
3. `build_wheel` (required when building wheels)
4. `get_requires_for_build_sdist` (optional per PEP 517; defaults to `[]` if omitted)
5. `build_sdist` (required when building source distributions)

**Reserved Out-of-Scope Hooks**: PEP 660 editable hooks (`build_editable`, `get_requires_for_build_editable`, `prepare_metadata_for_build_editable`) are explicitly rejected with `UnsupportedHookError` and reserved for P3.3.

---

## 3. Isolation Design & Limitations

- **Ephemeral Task-Owned Environments**: For isolated builds (`isolated=True`, default), `BuildEngine` creates `<PYSHARE_HOME>/cache/tmp/build-env-<uuid>` using `create_venv(..., base_python=...)` (`--without-pip`) targeting the resolved base interpreter matching the project/target `EnvInfo`.
- **Store-Backed Linking Without Target Leakage**: `[build-system].requires` and dynamic `get_requires_for_build_*` requirements are resolved via `resolve_dependencies()`, verified in `PackageStore` (ingesting any missing build dependencies atomically), and symlinked exclusively into `build-env-*` via `link_package_to_env()`. Target project environments, `pyshare.json`, `pyshare.lock`, and project-package links are never modified.
- **No Built-Artifact Partial Registration**: Built `.whl`/`.tar.gz` artifacts are validated inside staged `build-out-*` (including PEP 427 validation via `validate_wheel()` and PEP 425 compatibility checks) and copied atomically to `out_dir` without registering built outputs into `store_packages`.
- **Subprocess Isolation Limits**: Worker execution runs with `<build-env>/bin/python -I`, `PYTHONNOUSERSITE=1`, `PYTHONDONTWRITEBYTECODE=1`, sanitized `PATH`/`HOME`/`TMPDIR`, and stripped `PYTHONPATH`/credentials (`GITHUB_TOKEN`, proxies, etc.). As documented in `docs/P3_2_BUILD_ENGINE_ARCHITECTURE_AUDIT.md`, this prevents accidental environment/store contamination but is **not** an OS-level container/syscall sandbox against intentionally malicious build scripts.

---

## 4. Security Review

1. **Sdist Archive Extraction (`src/pyshare/sdist.py`)**:
   - Performs a strict pre-extraction validation pass over all tar/zip headers before writing any files.
   - Rejects absolute paths, Windows drive prefixes, `\x00`, `\`, `.`/`..` traversal segments, device nodes/FIFOs (`ischr`, `isblk`, `isfifo`, `isdev`, zip special modes), duplicate/conflicting normalized paths, symlinks escaping root, traversal through earlier archive symlinks, deep/cyclic symlink chains, and hardlinks escaping root or targeting non-regular files.
   - Enforces declared **and** actual streaming byte budgets (`MAX_SDIST_MEMBER_BYTES`, `MAX_SDIST_TOTAL_BYTES`, `MAX_SDIST_FILES`) to block spoofed-header compression bombs, while leaving the original source archive unmodified.
2. **Backend Path Containment**:
   - `validate_backend_paths()` in `sdist.py` AND `_validate_and_prepend_backend_paths()` in `_pep517_worker.py` both resolve `backend-path` entries relative to `source_dir.resolve()` and reject non-relative escapes or symlinks pointing outside the extracted source tree.
3. **Control vs. Diagnostic Channel Separation**:
   - JSON requests and responses flow strictly over dedicated inheritable OS pipes (`--request-fd` / `--control-fd`). Malicious or noisy `sys.stdout`/`sys.stderr` output (including spoofed JSON strings) cannot corrupt or inject control responses, while full stdout/stderr remain captured for diagnostics and `BuildBackendError` / `BuildTimeoutError`.
4. **Timeout & Resource Cleanup**:
   - Subprocesses run in their own session (`start_new_session=True`); on `TimeoutExpired`, the entire process group is terminated via `SIGKILL` (`os.killpg`) before cleanup.

---

## 5. Journal & Recovery Integration

- `BuildEngine.build()` executes under `LockManager.gc_shared(operation="package_build")`, preserving PyShare's existing lock ordering (`gc < project < store < registry`).
- Before creating any task-owned temporary directory (`build-src-*`, `build-env-*`, `build-out-*`, `build-home-*`, `build-meta-*` under `config.tmp_dir`), `TransactionJournal.begin("package_build", "initializing", ...)` persists the transaction and advances phases cleanly (`extracting_source`, `creating_build_env`, `resolving_build_deps`, `running_backend`, `verifying_output`).
- In `BuildEngine.build()` `finally`, **only** directories actually created by that build task are deleted; unrelated directories are untouched.
- If crashed or interrupted, `_recover_package_build()` in `src/pyshare/journal.py` inspects `owned_dirs`, verifies each path resolves strictly inside `config.tmp_dir.resolve()` with an approved `build-*` prefix (refusing to delete out-of-scope or unrelated directories), cleans leftover task dirs idempotently, and removes the journal entry.

---

## 6. Test Results

Tests ran using PyShare's `$HOME/.pyshare/tmp` test temporary directory isolation (`tests/conftest.py`) on both existing host Python interpreters:

### Focused Suite (`tests/test_p3_2a_build_core.py`)

| Interpreter | Version | Result | Duration |
|---|---|---|---|
| `/home/kali/.pyshare/environments/MCPGeminiVideo/bin/python` | Python `3.13.15` | `11 passed, 0 failed` | `3.02s` |
| `/usr/bin/python3` | Python `3.14.10` | `11 passed, 0 failed` | `2.91s` |

### Complete Regression Suite (`pytest -q`)

| Interpreter | Version | Result | Duration |
|---|---|---|---|
| `/home/kali/.pyshare/environments/MCPGeminiVideo/bin/python` | Python `3.13.15` | `108 passed, 0 failed, 1 warning` | `27.37s` |
| `/usr/bin/python3` | Python `3.14.10` | `108 passed, 0 failed, 1 warning` | `33.34s` |

*(The single warning is the pre-existing intentional `UserWarning: Duplicate name: 'duppkg/__init__.py'` in `tests/test_p1_failures.py::test_corrupt_and_malicious_wheels_rejected`.)*

---

## 7. Remaining Limitations

1. **Live Python 3.10 Execution**: Neither system Python (`3.14.10`) nor managed Python (`3.13.15`) is Python 3.10, so the `tomli>=2.0` branch for `< 3.11` was validated deterministically via `select_toml_backend(version_info=(3, 10, ...))` with mocked `tomli` and missing-module failure cases rather than a live Python 3.10 interpreter binary.
2. **Scoped Exclusions (Intentional for P3.2a)**: Build caching (`~/.pyshare/cache/builds/`), the `pyshare build` CLI subcommand (`P3.2b`), native `SdistArtifactProvider` / replacing `pip wheel` inside `resolver.py:acquire_wheel()` (`P3.2c`), and PEP 660 editable installs (`P3.3`) are deferred to their respective subsequent phases.

---

## 8. Recommended Next Step

Proceed to **PyShare P3.2b (Deterministic Build Cache & `pyshare build` CLI)** once reviewed and approved, building directly on `BuildEngine`, `parse_build_system`, and `run_pep517_hook`.
