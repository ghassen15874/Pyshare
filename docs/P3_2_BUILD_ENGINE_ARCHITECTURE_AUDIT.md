# PyShare P3.2 — Native PEP 517/518 Build Engine Architecture & Feasibility Audit

**Status**: Read-Only Architecture & Feasibility Audit  
**HEAD Commit**: `8b017eeee6a1f25f9f648b9ec2ba25c385522dcc` (deployed code snapshot `246371ea43e4d75570f2d92559362d6606ee18fd`, `P3.1` + `P3.1.1`)  
**Production Baseline Reference**: `/home/kali/.pyshare-app/` (Python `3.14.10`)  
**Audit Constraints**: Strictly read-only relative to source code, tests, `~/.pyshare/`, `~/.pyshare-app/`, and `~/.local/bin/pyshare`.

---

## 1. Executive Summary

PyShare currently delegates source distribution (`sdist`) builds and dependency-resolution side-builds completely to external `pip` (`pip wheel --no-deps ...` and `pip install --dry-run --report`) inside `src/pyshare/resolver.py`, and rejects source distributions altogether unless `--allow-sdist` is passed. In PyShare's native dependency engine (`P2`) and Python version manager (`P3.1`/`P3.1.1`), resolver fallback, store reuse, wheel validation, deterministic lockfiles (`v2`), and interpreter/ABI checks are already mature—making `sdist` building the primary remaining external dependency in the package lifecycle.

A native **PEP 517/518 Build Engine (`P3.2`)** is **technically feasible and architecturally low-footprint**:

1. **Zero new runtime PyPI dependencies required**: `pyproject.toml` currently requires only `packaging>=23.0` (`requires-python = ">=3.10"`). Python's standard library (`tomllib` on `>=3.11`, `tarfile`, `zipfile`, `venv`, `subprocess`, `json`) plus `packaging` already provide everything needed to write an in-repo PEP 517 subprocess runner (`backend_runner`) without adding `pyproject_hooks` or `build` as mandatory dependencies. (Host verification confirmed `pyproject_hooks`, `build`, `hatchling`, `flit_core`, and system `pip` are **not** installed in `/usr/bin/python3`; `_pip_runner()` currently locates `/usr/share/python-wheels/pip-26.1.2-py3-none-any.whl`.)
2. **Direct Store Reuse for Build Dependencies**: PyShare's existing `PackageStore`, `resolve_plan()`, and `link_package_to_env()` can materialize isolated build environments inside `config.tmp_dir` (`build-env-<tx_id>`) using symlinked immutable store packages (`setuptools`, `wheel`, `hatchling`, `flit_core`, `cython`, etc.), avoiding repeated downloads and redundant copies while keeping build dependencies strictly quarantined from target project environments.
3. **Clear Security & Crash-Recovery Fit**: Extending existing patterns—pre-extraction tar member validation matching `src/pyshare/wheel.py`'s zip validator, `TransactionJournal` staging/cleanup prefixes in `src/pyshare/journal.py`, `LockManager` discipline, and `config.tmp_dir` containment—closes current `--allow-sdist` security and orphan-cleanup gaps without compromising P1 guarantees.

**Audit Verdict**: **CONDITIONAL GO** — Proceed with a three-stage rollout (`P3.2a` -> `P3.2b` -> `P3.2c`) once the interface contracts, Python `<3.11` TOML parser scope, build cache schema, and non-sandbox threat model defined below are approved.

---

## 2. Existing Architecture & Exact Code Paths

Inspection of the current repository confirms the exact execution flow and module boundaries relevant to source builds:

| Area | Verified Module & Symbols | Current Behavior |
|---|---|---|
| **CLI Entry & Flags** | `src/pyshare/cli.py` (`_cmd_install`, `build_parser`) | `pyshare install` defines `--allow-sdist` (`action="store_true"`). `resolve`, `conflicts`, `graph`, `why`, and `lock` do not expose build options; no `pyshare build` subcommand exists. |
| **Project Install Flow** | `src/pyshare/project.py` (`ProjectManager.install`, `_apply_project_packages`) | Calls `resolve_dependencies(..., allow_sdist=allow_sdist, resolver=resolver, store=self.store)`. For any resolved item missing from `self.store.find_compatible(...)`, calls `acquire_wheel(..., allow_sdist=allow_sdist)` then `self.store.ingest_wheel(wheel_path)`. Links via `_apply_project_packages()` under `project_install` journal + `gc_shared`/`project_lock`. |
| **Native Solver Eligibility** | `src/pyshare/resolver.py` (`_can_use_local_native_solver`, `resolve_plan`, `resolve_dependencies`) | `_can_use_local_native_solver()` returns `False` whenever `allow_sdist=True`, `not no_index`, or any remote URL/index is present. Consequently, `--allow-sdist` forces remote/external `pip` fallback instead of native backtracking resolution. |
| **External Pip Runner & Sdist Build** | `src/pyshare/resolver.py` (`_pip_runner`, `_resolve_with_pip`, `_resolve_with_uv_then_pip`, `acquire_wheel`) | `_pip_runner()` looks up `importlib.util.find_spec("pip")`, then `/usr/share/python-wheels/pip-*.whl` via `PYTHONPATH`, then sibling `python3.*` binaries. `_resolve_with_pip()` runs `pip --python <exe> install --dry-run --ignore-installed ... --report <json>` (passing `--only-binary :all:` unless `allow_sdist=True`, and rejecting non-wheel artifacts if `not allow_sdist`). `acquire_wheel()` tries `file://` `.whl`, `~/.pyshare/cache/wheels/`, and `pip download --only-binary :all:`; only if `allow_sdist=True` does it invoke `pip --python <exe> wheel --no-deps --wheel-dir <config.tmp_dir>/wheelbuild-<uuid> <url_or_spec>`. |
| **Wheel Validation & Ingestion** | `src/pyshare/wheel.py` (`validate_wheel`, `_validate_zip_member`, `extract_wheel_to_store`) & `src/pyshare/store.py` (`PackageStore.ingest_wheel`) | Strictly validates `.whl` zip layout (`purelib`/`platlib`/`scripts` data dirs, symlink/setuid rejection, path traversal checks, `2 GiB` per-file / `4 GiB` total caps, `Wheel-Version` `1.x`, SHA-256 hashing) and extracts read-only (`0444`/`0555`/`0755`) under `store/<name>/<version>/<tag_key>/` using `store_entry_lock` and `store_ingest` journal. |
| **Environment & Linker** | `src/pyshare/env.py` (`EnvInfo`, `inspect_python_env`, `create_venv`) & `src/pyshare/linker.py` (`link_package_to_env`) | `create_venv()` creates isolated `--without-pip` symlink venvs. `link_package_to_env()` verifies store file SHA-256s and creates file-level symlinks into `env_info.site_packages` and entry-point scripts in `env_info.bin_dir` — directly reusable for ephemeral build venvs. |
| **Metadata & Providers** | `src/pyshare/metadata.py` (`TargetEnvironment`, `MetadataIndex`, `PackageMetadata`) & `src/pyshare/solver.py` (`StoreArtifactProvider`, `WheelhouseArtifactProvider`, `CompositeArtifactProvider`) | Indexes verified wheels and store packages cleanly via `PackageProvider.get_candidates()`, parses PEP 508 markers and PEP 425 tags (`is_wheel_compatible_with_env`, `is_python_compatible`). Currently only supports wheels (`metadata_from_wheel`), with no sdist/source-tree provider. |
| **Config, Journal & Cleanup** | `src/pyshare/config.py` (`PyShareConfig`), `src/pyshare/journal.py` (`recover_pending_transactions`), `src/pyshare/locks.py` (`LockManager`) | `PyShareConfig` places temp artifacts in `config.tmp_dir` (`~/.pyshare/cache/tmp`). `recover_pending_transactions()` already sweeps orphaned prefixes `("stage-", "adopt-", "dl-", "wheelbuild-", "gc-trash-")` in `config.tmp_dir`. |
| **Lockfile Format** | `src/pyshare/lockfile.py` (`build_lockfile_v2`, `validate_lockfile_payload`) | Lockfile `v2` records `wheel_filename`, `wheel_sha256`, `tag_key`, `wheel_tags`, `requires_python`, `requires_dist`, and `lock_sha256`. No source-artifact provenance fields (e.g., `sdist_sha256` or build backend inputs) currently exist. |
| **Host Environment Probe (`/usr/bin/python3`)** | Read-only host verification | Python `3.14.10`, 8 logical CPUs (`os.cpu_count()`), `tomllib`/`tarfile`/`zipfile` in stdlib, `packaging` & `setuptools` in `/usr/lib/python3/dist-packages`, `/usr/share/python-wheels/{pip-26.1.2,setuptools-78.1.1}`, `/home/kali/.local/bin/uv`, `/usr/bin/gcc`. No `pyproject_hooks`, `build`, `hatchling`, `flit_core`, or `pip` in system `site-packages`. |

---

## 3. PEP 517 / PEP 518 Compliance Matrix

| Standard Requirement | PEP | Current Support in PyShare | Target P3.2 Design |
|---|---|---|---|
| Parse `pyproject.toml` `[build-system]` | PEP 518 | **None** (delegated to `pip`) | Native parser via `tomllib` (defaulting per PEP 517/518 to `requires = ["setuptools>=40.8.0"]`, `build-backend = "setuptools.build_meta:__legacy__"` when absent). |
| Default & explicit `build-backend` import (`pkg.mod:obj` split) | PEP 517 | **None** | Native backend resolver supporting both `module.sub` and `module.sub:attr` hook entry points inside isolated runner subprocess. |
| `backend-path` in-tree backend loading & path containment | PEP 517 | **None** | Prepend validated `backend-path` entries to subprocess `sys.path`; strictly reject absolute paths, `..` escapes, or symlinks pointing outside `source_dir.resolve()`. |
| `get_requires_for_build_wheel(config_settings=None)` | PEP 517 | **None** | Mandatory optional-hook call returning dynamic build dependencies; merge and resolve into build env before metadata/wheel hooks. |
| `prepare_metadata_for_build_wheel(metadata_directory, config_settings=None)` | PEP 517 | **None** | Call when implemented by backend for fast dependency resolution of local source trees/sdists without always doing a full C/C++ build; fallback to `build_wheel` if unimplemented. |
| `build_wheel(wheel_directory, config_settings=None, metadata_directory=None)` | PEP 517 | **Partial** (`pip wheel` only) | Native hook execution writing `.whl` into staged `tmp_dir` output dir, immediately validated by `wheel.validate_wheel()`. |
| `get_requires_for_build_sdist` & `build_sdist` | PEP 517 | **None** | Implement in `backend_runner` for `pyshare build --sdist` so local projects can produce reproducible source distributions. |
| Optional PEP 660 editable hooks (`build_editable`, `get_requires_for_build_editable`, `prepare_metadata_for_build_editable`) | PEP 660 | **None** | Reserve hook schema/dispatcher compatibility in `P3.2` backend adapter, but keep editable installation workflow out of scope until `P3.3`. |
| Build isolation (prevent target project & host contamination) | PEP 517/518 | **Partial** (`pip wheel` temp isolation, no store reuse, inherits host env) | Ephemeral venv (`--without-pip`) created with target Python interpreter, populated via `link_package_to_env()` from PyShare's Central Store, stripped `PYTHONPATH`, `PYTHONNOUSERSITE=1`. |
| `--no-isolation` escape hatch | Standard UX | **None** | Explicit CLI flag only on `pyshare build --no-isolation` (runs hook with target/active interpreter directly without creating isolated build venv); **off by default**. |
| `config_settings` forwarding (`--config-setting` / `-C`) | PEP 517 | **None** | Parse `KEY=VALUE` (supporting repeated keys -> `list[str]` values per `build`/`pip` convention) and pass JSON-serialized dict to all backend hooks. |

---

## 4. Missing Capabilities & Current Gaps

1. **No Native `pyproject.toml` / PEP 517 Hook Protocol**: PyShare cannot inspect build requirements, resolve dynamic hooks, or invoke any PEP 517 backend (`hatchling`, `flit_core`, `pdm-backend`, `maturin`, `scikit-build-core`, `setuptools`) without invoking an external `pip wheel` black box.
2. **Zero Build-Dependency Store Reuse**: Every `pip wheel` build in `acquire_wheel()` re-creates pip's temporary build overlay and downloads/unpacks build backends externally, bypassing `~/.pyshare/store/` deduplication (`setuptools`, `wheel`, `packaging`, `cython`, etc.).
3. **No Build Cache**: Rebuilding an unmodified local source directory or re-installing an `--allow-sdist` package when the wheel was cleared or needed across two compatible projects repeats compilation from scratch.
4. **Inability to Resolve Source Trees Without Full Compilation**: `solver.py` and `metadata.py` have no path to obtain `Requires-Dist` / `Requires-Python` from an unpacked source directory or `.tar.gz`/`.zip` sdist using `prepare_metadata_for_build_wheel`.
5. **Security Gaps on Untrusted Sdists**: `acquire_wheel()` delegates archive unpacking and `setup.py` / `build-backend` invocation to `pip wheel` with full process `os.environ` inherited (exposing user tokens, `SSH_AUTH_SOCK`, proxies, etc.), no `backend-path` containment guarantee enforced by PyShare itself, and no PyShare-side tarfile traversal/symlink/extraction-size guards prior to unpacking.
6. **Resolver Coupling**: `_can_use_local_native_solver()` unconditionally disables the native backtracking solver (`P2`) whenever `allow_sdist=True`, preventing offline native resolution when an sdist + local store/wheelhouse build dependencies are available.
7. **Sdist Extraction & Journal Visibility**: Only `wheelbuild-<uuid>` prefix cleanup exists in `journal.py`; there is no structured build transaction journal (`package_build`) tracking isolated build env dirs, extracted sdist dirs, or staged build outputs during crashes.

---

## 5. Proposed Native Architecture

Design a modular package boundary under `src/pyshare/builder/` (or `src/pyshare/build_engine.py` + `src/pyshare/backend_runner.py` to match PyShare's flat module layout in `src/pyshare/`):

```text
Source Input (local dir | .tar.gz/.zip sdist | resolved sdist URL)
   │
   ▼
[1. Sdist Validator & Unpacker]  ──(tarfile/zipfile safety checks, size caps)──► config.tmp_dir/build-src-<id>
   │
   ▼
[2. PEP 518 Parser]             ──(tomllib + strict [build-system] schema)───► static requires, backend, backend-path
   │
   ├──► [Cache Lookup] (source hash + target interpreter/ABI + backend settings + build-dep tree hash)
   │         └─► Cache HIT: validate cached .whl -> return wheel_path (skip env & backend)
   │
   ▼ (Cache MISS)
[3. Build Dependency Resolver]  ──(resolve_plan via StoreArtifactProvider + index if online)──► build StorePackageRecords
   │
   ▼
[4. Isolated Build Env Manager] ──(venv --without-pip + link_package_to_env from store)──────► config.tmp_dir/build-env-<id>
   │
   ▼
[5. PEP 517 Subprocess Adapter] ──(build-env python -I _pep517_worker.py over stdin/stdout JSON)
   │   ├─ hook: get_requires_for_build_wheel(config_settings)
   │   │    └─ if non-empty diff: incremental resolve + link missing build deps into build-env
   │   ├─ hook: prepare_metadata_for_build_wheel(...)  [when resolving metadata only]
   │   └─ hook: build_wheel(stage_out_dir, config_settings, metadata_dir)
   │
   ▼
[6. Wheel Validator & Commit]   ──(wheel.validate_wheel + tag compatibility check)
   ├─► Store in Build Cache (if cacheable)
   └─► PackageStore.ingest_wheel() (optional for `install`; copy to `--out-dir` for `pyshare build`)
```

### Component Breakdown

- **A. Sdist Archive Validator & Unpacker**: Safely unpacks `.tar.gz`, `.tar.bz2`, `.tar.xz`, `.tar`, or `.zip` sdists into a `0700` staging directory under `config.tmp_dir/build-src-<id>/`, stripping the single top-level directory (`<name>-<ver>/`) while enforcing pre-extraction symlink/hardlink/traversal/device-node/size protections.
- **B. PEP 518 Config Parser**: Parses `pyproject.toml` using `tomllib` (on Python `>=3.11`; see Section 14 for `3.10` fallback options). Validates `[build-system]` types (`requires`: `list[str]`, `build-backend`: `str`, `backend-path`: `list[str]`) and synthesizes PEP 517 legacy setuptools defaults when `[build-system]` is omitted.
- **C. Build Dependency Resolver**: Resolves static `requires` and dynamic `get_requires_for_build_*` using PyShare's existing `resolve_dependencies()` / `resolve_plan()` targeted at the **project's selected `EnvInfo`**, NOT PyShare's own CLI Python (`/usr/bin/python3`). Ensures any missing build dependencies are first ingested into `~/.pyshare/store/`.
- **D. Isolated Build Environment Manager**: Creates an ephemeral `venv` (`--without-pip`, symlinked interpreter matching project target `EnvInfo.python_executable`) under `config.tmp_dir/build-env-<id>/` and populates its `site-packages` and `bin/` via `link_package_to_env()`. Note: if `pip`/`setuptools` are explicitly requested in `[build-system].requires` or by a backend, they come from the resolved store packages—not injected unconditionally.
- **E. Native PEP 517 Backend Adapter (Zero External Deps)**: Invokes `<build-env>/bin/python -I` (isolating user site and ignoring external `PYTHON*` env vars while preserving venv `site-packages`; `-I` + venv behavior to be covered directly in `P3.2a` tests) running a small, stdlib-only helper worker over a dedicated control pipe (keeping stdout/stderr capture intact for user logs and `--verbose`, preventing backend `print()` statements from corrupting JSON responses).
- **F. Artifact Pipeline & Transaction Safety**: Wraps build temp dirs under a `package_build` transaction journal entry (`Journal` prefix `build-`), guaranteeing deterministic cleanup of `build-src-*`, `build-env-*`, and `build-out-*` on both error rollback and `recover_pending_transactions()`.

---

## 6. Central Store Integration

PyShare's Central Store (`~/.pyshare/store/<name>/<version>/<tag_key>/`) interacts with P3.2 in **two distinct roles**:

1. **Supplying Build Dependencies (Read/Link)**:
   - `[build-system].requires` packages are ingested (if absent) and verified (`verify_entry`) in `PackageStore` just like normal runtime packages, then linked via `link_package_to_env()` into `build-env-<id>`.
   - **Isolation guarantee**: Build-only packages are **never** passed to `db.replace_project_packages(project_id, ...)` or written to `pyshare.json` / `pyshare.lock`. If a build backend was newly downloaded during a build, it remains registered in `store_packages` (subject to normal `pyshare gc` later if unreferenced by any project, or protected via an active `gc_shared` lock during the build!).
   - **Concurrency lock order compliance**: Respect `src/pyshare/locks.py` hierarchy (`gc (1) < project (2) < store (3) < registry (4)`): hold `gc_shared` across build env creation + backend execution so `pyshare gc` cannot delete build-dependency store entries mid-build!
2. **Ingesting Built Wheels (Write/Reuse)**:
   - Once `build_wheel()` outputs a `.whl` to `build-out-<id>/`, PyShare runs `validate_wheel()` (`wheel.py`) and checks `is_tag_set_compatible(wheel_info.wheel_tags, target_env.supported_tags)`.
   - For `pyshare install --allow-sdist`: the built wheel is committed via `store.ingest_wheel(built_wheel_path)` (generating `.pyshare-meta.json`, hardening permissions `0444`/`0555`, computing `wheel_sha256`, recording `store_packages`), then linked into the project exactly like any PyPI wheel.
   - For `pyshare build`: defaults to writing `.whl`/`.tar.gz` into `dist/` (or `--out-dir`) **without** polluting `store_packages`, unless an explicit `--ingest` / `--store` flag is requested.
   - **Determinism caveat**: Built wheels (especially C extensions embedding build paths or timestamps unless `SOURCE_DATE_EPOCH` is set) can yield different `wheel_sha256` across machines; once ingested, `StoreArtifactProvider` + `wheel_sha256` keeps the central copy authoritative. Setting a deterministic default `SOURCE_DATE_EPOCH` (e.g., from git commit/tarball mtime or configurable seed) improves reproducibility.

---

## 7. Resolver Integration

P3.2 must bridge the gap between `solver.py` (native backtracking solver), `metadata.py`, and `resolver.py`:

1. **Pre-Resolution Sdist Metadata Extraction (`prepare_metadata_for_build_wheel`)**:
   - Introduce an `SdistArtifactProvider` / `SourceTreeArtifactProvider` implementing `PackageProvider` for local directories or cached sdist archives.
   - Rather than unconditionally compiling C extensions during version backtracking, the provider calls `prepare_metadata_for_build_wheel` inside the ephemeral build env to obtain `METADATA` (`Requires-Dist`, `Requires-Python`, `Provides-Extra`), caching the extracted metadata in `MetadataIndex` (`config.cache_dir / "metadata"`).
2. **Fixing `--allow-sdist` + Native/Offline Resolution**:
   - Update `_can_use_local_native_solver()` (or `resolve_plan()`'s provider assembly) so `--allow-sdist` with `--no-index` + `--find-links` (containing `.tar.gz`/`.whl`) can execute natively through `resolve_with_backtracking()` instead of unconditionally failing over to external `pip`.
   - When remote indexes are enabled without local coverage, P3.2 can preserve the external metadata discovery path (`pip`/`uv` candidate discovery) or restrict `pip wheel` replacement strictly inside `acquire_wheel()`, eliminating the final runtime `pip wheel` invocation cleanly.
3. **Dynamic Build Requirements & Cycle Protection**:
   - A build dependency tree can theoretically depend on another sdist (e.g., package `A` requires `hatch-vcs` from source, which requires `hatchling`).
   - Enforce a strict **build recursion depth limit** (e.g., `MAX_BUILD_DEPTH = 4`) and a **cycle-detection stack** (`frozenset` of canonical source identities currently building), failing cleanly with `DependencyResolutionError` instead of infinite recursion.
   - Dynamic requirements returned by `get_requires_for_build_wheel()` are merged with static `[build-system].requires` and resolved iteratively (verify compatibility with already-linked build packages; if conflicting constraints emerge, rebuild the ephemeral `build-env` once from the merged spec set).

---

## 8. Build Cache Design

A dedicated Build Cache should live under `config.cache_dir / "builds"` (`~/.pyshare/cache/builds/`)—separate from `wheel_cache_dir` (`~/.pyshare/cache/wheels/`, which stores downloaded pre-built wheels) and `store_dir` (`~/.pyshare/store/`, which stores extracted immutable site-packages trees):

```text
~/.pyshare/cache/builds/
  └── <cache_key_sha256>/
        ├── artifact.whl          # Validated built wheel (chmod 0444)
        ├── build-meta.json       # Audit record + inputs manifest
        └── build.log             # Captured stdout/stderr excerpt
```

### Cache Key Composition & Invalidation Rules

A cached build wheel is valid **if and only if** all of the following hash inputs match:

| Component | Exact Inputs Included | Reason |
|---|---|---|
| **Source Input** | Sdist archive SHA-256 (for `.tar.gz`/`.zip`) **or** canonical file-tree Merkle digest of tracked/non-ignored source files + `pyproject.toml` + `setup.py`/`setup.cfg` (for local source dirs) | Prevents stale builds after local edits. |
| **Target Environment ABI** | `target_env.python_major_minor`, `target_env.marker_env["sys_platform"]`, `platform_machine`, primary CPython `SOABI` / `abi_tags` priority tuple | Ensures pure `py3-none-any` and ABI-specific `cp314-cp314-linux_x86_64` wheels never cross-contaminate across Python 3.13 / 3.14 projects. |
| **Resolved Build Toolchain** | Sorted `(name, version, tag_key, wheel_sha256)` list of every package installed in `build-env` (both static and dynamic build deps) | Automatically invalidates cache if `setuptools`, `cython`, or `maturin` upgrades. |
| **Build Options** | Canonical sorted `config_settings`, `no_isolation` boolean (`no_isolation=True` results should either **not** be cached or tagged untrusted/host-specific), and PyShare `build_engine_schema_version` | Guarantees `-C` flags produce distinct cache entries. |

### Safety & Eviction
- Cache writes use `atomic_write` + `fsync_dir` staging, protected by a per-key lock (`locks.build_cache_lock(key)` or `tmp_dir` atomic rename after `validate_wheel()`).
- **Re-validation on hit**: Even on cache hit, verify `artifact.whl` SHA-256 against `build-meta.json` and run fast `validate_wheel()` header check.
- **Eviction**: `pyshare gc --cache` (which already clears `wheel_cache_dir`) should also clear `cache/builds/` (plus an optional size/age cap, e.g., LRU eviction when requested).
- **`--no-cache` bypass**: Always forces a fresh isolated build and skips reading stale cache entries.

---

## 9. Security Assessment

Building arbitrary Python packages from source executes arbitrary Python code (`setup.py`, custom `build-backend`, CMake/Cargo hooks). Unlike wheel extraction (`wheel.py`), **PEP 517 build execution cannot be safely treated as sandboxed against malicious build backends without OS-level containerization/namespaces**. PyShare must make this threat boundary explicit and enforce strong defense-in-depth for packaging risks:

| Threat Vector | Concrete Risk | Required P3.2 Mitigation |
|---|---|---|
| **Malicious Sdist Archive** | Symlink/hardlink traversal outside extract dir, absolute paths, `..` components, special devices/FIFOs, decompression bombs | Custom pre-extraction validator (modeled on `wheel.py:_validate_zip_member`) inspecting every tar/zip member BEFORE `extract`: reject symlinks escaping extraction root (or all symlinks/hardlinks if disallowed by strict policy — verify symlinks used inside real sdists vs escape targets!), reject absolute paths, `..`, device/FIFO nodes, non-regular dirs/files, duplicate dangerous entries, and enforce strict max member/total unpacked byte & file-count caps (`2 GiB` / `4 GiB` / max files). Always pass `filter="data"` on Python `>=3.12` as defense-in-depth. |
| **`backend-path` Path Traversal** | Malicious `pyproject.toml` specifying `backend-path = ["../../home/kali/.ssh"]` | Resolve every `backend-path` entry relative to `source_dir.resolve()`, verify `Path.is_relative_to(source_root)` after symlink resolution, and reject escapes immediately before spawning subprocess. |
| **Credential & Environment Leakage** | Subprocess build scripts reading `GITHUB_TOKEN`, `AWS_*`, `PYPI_TOKEN`, `SSH_AUTH_SOCK`, `PIP_EXTRA_INDEX_URL`, `PYTHONPATH`, `LD_PRELOAD`, or user site-packages | Run build subprocess with **allowlisted sanitized `env`** (`PATH`, `HOME` mapped to an ephemeral empty temp dir or scrubbed, `LANG`/`LC_ALL`, `SOURCE_DATE_EPOCH`, explicit compiler flags `CC`/`CXX`/`CFLAGS` only if configured), `PYTHONNOUSERSITE=1`, `PYTHONDONTWRITEBYTECODE=1`, and `-I` isolation flag; explicitly strip token/proxy/credential vars by default. |
| **Target Environment / Store Poisoning** | Build script writing into `~/.pyshare/store/` or target project `venv` | Run under non-writable (`0444`/`0555`) symlinked store packages inside an ephemeral `build-env-*` dir; `~/.pyshare/store/` itself is never granted write access by the build step, and store entries are symlinked targets whose immutable permissions prevent accidental in-place mutation by backends. |
| **Network Exfiltration / Non-Determinism** | Build-time hidden downloads bypassing resolver (`setup_requires`, network inside `build_wheel`) | Document clearly that local subprocess execution does **not** restrict raw network syscalls without `unshare -n`/bubblewrap; in offline `--no-index` mode strip `HTTP_PROXY`/`HTTPS_PROXY` and inject offline pip/uv env vars (`PIP_NO_INDEX=1`), and optionally support Linux `unshare --net --map-root-user` cleanly if available in future hardening (not required for P3.2 baseline). |
| **Resource Exhaustion / Hanging Builds** | Infinite build loops or runaway compiler parallelism | Configurable per-hook timeout (e.g., default 600s for `build_wheel`, 60s for metadata hooks) + process-group `SIGTERM`/`SIGKILL` cleanup (`start_new_session=True`), plus optional `RLIMIT_AS` / job parallelism caps (`MAKEFLAGS=-jN`, `CMAKE_BUILD_PARALLEL_LEVEL`, `CARGO_BUILD_JOBS`). |

---

## 10. Hardware, Resource & Performance Assessment

**Observed Host Hardware (`Kali Linux`)**:
- **CPU**: Intel i5-11320H, **8 logical CPUs** (`os.cpu_count() == 8`)
- **RAM**: **16 GiB** system memory
- **GPU**: NVIDIA RTX 3050 Laptop GPU (**4 GiB VRAM**) — unused by CPU-bound Python/C/Rust compilation; no GPU acceleration needed or recommended.
- **Filesystem Constraint Learned in P3.1.1**: System `/tmp` has previously experienced tight space exhaustion (`_MEI*` / temp exhaustion documented in `P3.1` preflight); PyShare intentionally routes scratch work through `config.tmp_dir` (`~/.pyshare/cache/tmp`, or `PYSHARE_HOME`/test `$HOME/.pyshare/tmp`).

**Resource Guardrails for P3.2**:
1. **Strictly Use `config.tmp_dir` (`TMPDIR` Exported to Subprocess)**: Both build venvs (`build-env-*`), unpacked sdists (`build-src-*`), and `TMPDIR` passed to compiler/backend subprocesses must reside under `config.tmp_dir` (`~/.pyshare/cache/tmp`), never `/tmp`.
2. **Bounded Build Concurrency**: Compiling C/C++/Rust extensions across multiple packages in parallel can easily saturate 16 GiB RAM (e.g., multiple C++ LTO/Rust builds spawning 8 threads each = 64 compiler processes). Default `max_parallel_builds = 1` (or `min(2, cpu_count // 4)`) with `build_jobs` capped (e.g., `<= 4` on 8-core / 16 GiB hosts) prevents OOM kills and swap thrashing.
3. **Ephemeral Staging Footprint & Immediate Cleanup**: Remove `build-src-*`, `build-env-*`, and `build-out-*` in `try/finally` blocks right after wheel validation + store/cache ingestion, rather than accumulating per-build venvs across installs.
4. **Disk Pre-Check**: Verify minimum free disk space under `config.tmp_dir` (e.g., warn/fail early if free space falls below a configurable floor such as 512 MiB before unpacking large sdists).

---

## 11. CLI & API Proposal

### New Top-Level Command: `pyshare build`

Consistent with existing subcommands (`create`, `install`, `lock`, `python`) in `src/pyshare/cli.py`:

```text
pyshare build [SOURCE]
  --wheel                  Build a wheel (default if neither --wheel nor --sdist is specified)
  --sdist                  Build a source distribution (.tar.gz)
  -o, --out-dir PATH       Output directory for built artifacts (default: <SOURCE>/dist)
  --python SPEC            Python version or executable to build for (defaults to project/active Python)
  --no-isolation           Disable isolated build venv; use target Python directly
  -C, --config-setting K=V Pass PEP 517 config settings to build backend (repeatable)
  --no-cache               Bypass ~/.pyshare/cache/builds/ lookup and storage
  -f, --find-links PATH    Local wheel directory for build dependencies
  --no-index               Resolve build dependencies offline from store / --find-links only
  -i, --index-url URL      Base PyPI index for build dependencies
  --extra-index-url URL    Additional index URL for build dependencies
  --resolver {auto,native,pip,uv}
  -v, --verbose            Stream live backend build output instead of buffering
  --json                   Emit machine-readable build report (artifact paths, sha256, cache_hit, build_deps)
```

### Existing Commands Impacted
- **`pyshare install --allow-sdist`**: Retains exact CLI interface; swaps `acquire_wheel()`'s internal `pip wheel` call for the native P3.2 build engine and feeds built wheels directly into `store.ingest_wheel()`.
- **`pyshare build --config-setting` / `--allow-sdist` optional parity**: Consider later in `P3.2c` whether `install` needs `--config-setting` / `--no-build-cache` flags without bloating basic `install` UX.

---

## 12. Deterministic & Synthetic Test Plan

All P3.2 tests **must run completely offline without PyPI access, using isolated `tmp_path` (`$HOME/.pyshare/tmp` via existing `tests/conftest.py`), and passing under both Python `3.13.15` and Python `3.14.10`**:

1. **Synthetic PEP 517 Backend Matrix**:
   - Minimal compliant backend (`build_wheel`, `get_requires_for_build_wheel`, `prepare_metadata_for_build_wheel`, `build_sdist`) packaged as local wheels in `--find-links` or in-tree `backend-path`.
   - Backend omitting `prepare_metadata_for_build_wheel` (verify fallback behavior).
   - Backend returning dynamic `get_requires_for_build_wheel` deps resolved from local store + wheelhouse.
   - `config_settings` multi-value (`KEY=A`, `KEY=B`) forwarding verification.
   - Missing `[build-system]` in `pyproject.toml` defaulting to legacy setuptools specs.
2. **Store Reuse & Isolation Guarantees**:
   - Verify build deps linked from `PackageStore` into `build-env-*` are reused across two builds (0 duplicate downloads/extractions) and **never** appear in target project's `pyshare list`, `pyshare.json`, or `pyshare.lock`.
   - Verify broken/tampered store build dependency fails verification rather than poisoning build.
3. **Security & Archive Hardening**:
   - Crafted `.tar.gz` and `.zip` sdists containing `../escape`, `/abs/path`, escaping symlink targets, hardlink escapes, FIFO/device entries, and `backend-path = ["../outside"]` -> all rejected with explicit `WheelError`/`ConfigError` before backend invocation.
   - Subprocess env-scrubbing test asserting mock backend cannot read `GITHUB_TOKEN`, `AWS_SECRET_ACCESS_KEY`, or user `PYTHONPATH`.
4. **Cache Correctness & Invalidation**:
   - Identical repeat build hits `~/.pyshare/cache/builds/` (backend hook counter stays 1).
   - Changing source file contents, `config_settings`, target Python (`3.13` vs `3.14`), or build-dep version strictly misses cache and rebuilds.
   - Corrupting cached `.whl` triggers automatic validation failure & clean rebuild (or explicit error).
5. **Failure, Timeout & Crash Recovery**:
   - Subprocess timeout kills backend process group and cleans `build-env-*` / `build-src-*`.
   - Simulated crash mid-build leaves `package_build` journal entry; calling `recover_pending_transactions()` cleans orphaned build temp dirs without touching `~/.pyshare/store/` or any project environment.

---

## 13. Phased Implementation Roadmap

Keep changes small, verifiable, and non-disruptive to P1/P2/P3.1:

| Phase | Scope | Acceptance Gate |
|---|---|---|
| **P3.2a — Core PEP 517 Runner, Security & Isolation** | `pyproject.toml` parser, sdist tar/zip validator & unpacker, isolated `build-env` via `PackageStore` + `link_package_to_env()`, stdlib JSON-over-pipe PEP 517 worker (`get_requires_*`, `prepare_metadata_*`, `build_wheel`, `build_sdist`), `backend-path` containment, env scrubbing, `package_build` journal recovery. | All synthetic backend, dynamic-requires, security traversal, crash-recovery tests pass on Python 3.13 & 3.14 with offline `--no-index` fixtures; zero P1–P3.1 regressions. |
| **P3.2b — Build Cache & `pyshare build` CLI** | Deterministic `cache/builds/` schema + invalidation + `gc --cache` cleanup; `pyshare build` CLI (`--wheel`, `--sdist`, `--no-isolation`, `-C`, `--no-cache`, `--out-dir`, `--python`, `--verbose`, `--json`). | Cache hit/miss/invalidation suite + real offline local-backend (`setuptools` wheel from local store/system) build end-to-end tests pass on Python 3.13 & 3.14. |
| **P3.2c — Native Resolver & `install --allow-sdist` Integration** | Integrate native build engine into `resolver.py:acquire_wheel()` (removing `pip wheel` dependency), add `SdistArtifactProvider` (`prepare_metadata_for_build_wheel`) so `--allow-sdist --no-index --find-links` works natively with `resolve_plan()`, and document lockfile v2 source-build metadata fields cleanly. | Full regression suite + real sdist->wheel->store->project install integration tests pass cleanly. |

---

## 14. Risks & Unresolved Questions

1. **Python 3.10 Compatibility (`requires-python = ">=3.10"` vs `tomllib` in `>=3.11`)**:
   - `pyproject.toml` declares `requires-python = ">=3.10"`, whereas stdlib `tomllib` landed in Python `3.11`. On this Kali host both interpreters (`3.13.15` and `3.14.10`) include `tomllib`.
   - **Decision Needed**: Either bump `requires-python = ">=3.11"` (matching modern Python support) OR declare `"tomli>=2.0; python_version < '3.11'"` in `pyproject.toml` / vendor a minimal PEP 518 TOML reader fallback for 3.10.
2. **Sdist Legitimate Internal Symlinks**:
   - Some real-world sdists contain benign relative symlinks pointing *inside* the same extracted archive root (e.g., `LICENSE` or `docs` symlinks). Rejecting all symlinks unconditionally could break valid upstream packages, whereas resolving and verifying symlink targets strictly stay inside `build_src_root` before reading preserves compatibility safely.
3. **`pip`/`setuptools` Build Legacy Edge Cases**:
   - Old packages with broken `setup.py` expecting `pip` or implicit `wheel` package presence when `[build-system]` is omitted or incomplete: PEP 517 specifies default `requires = ["setuptools>=40.8.0"]`, yet legacy `setup.py bdist_wheel` on older `setuptools` (`<70.1`) required the `wheel` package too (modern `setuptools>=70.1` includes `bdist_wheel` natively; host `/usr/share/python-wheels/setuptools-78.1.1-py3-none-any.whl` is `78.1.1`). Defaulting legacy `[build-system]` fallback to `["setuptools>=68.0", "wheel"]` or `["setuptools>=70.1"]` needs an explicit policy call.
4. **Lockfile `v2` Provenance for Built Wheels**:
   - Existing lockfiles only record `wheel_sha256` and `wheel_filename`. Decide whether `P3.2c` adds optional additive fields (e.g., `artifact_origin: "sdist_build"`, `sdist_sha256`) without breaking existing `v1`/`v2` `lock_sha256` validation for wheel-only projects.
5. **Non-Root Container / Network Sandboxing Boundary**:
   - Confirm acceptance of documenting un-sandboxed subprocess execution (plus scrubbed env & `0444` store protection) vs exploring optional Linux `unshare` namespace isolation in a post-P3 security hardening phase.

---

## 15. Verdict

### **CONDITIONAL GO**

PyShare already has the hardest infrastructure in place: an immutable SHA-256-verified Central Store, file-level venv linker, backtracking dependency solver, `TransactionJournal`, `LockManager`, `config.tmp_dir` containment, and multi-interpreter PEP 425 validation (`P3.1`/`P3.1.1`). Replacing the `pip wheel` call with a native, stdlib-backed PEP 517/518 build engine requires **no external runtime dependencies** and cleanly enables upcoming `P3.3` (Editables) and `P3.4` (Git dependencies).

**Conditions Required Before Starting `P3.2a` Implementation**:
1. Resolve the Python `3.10` `tomllib`/`tomli` vs `requires-python >= 3.11` policy question.
2. Approve the phased split (`P3.2a` core runner/security -> `P3.2b` cache & `pyshare build` CLI -> `P3.2c` `install --allow-sdist` + native resolver integration).
3. Explicitly accept the subprocess security model (hardened tar extraction + `backend-path` containment + scrubbed environment + read-only store links, while noting raw build-script OS/network syscalls are not container-sandboxed).
