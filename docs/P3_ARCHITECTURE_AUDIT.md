# PyShare P3 — Complete Python Ecosystem: Phase 0 Architecture Audit

**Date:** 2026-12-27  
**Baseline Commit:** `d4b786b0c626c2cadec9f3543d7dc55fe6b788cf`  
**Repository:** `/home/kali/Desktop/Pyshare`  
**Production Target:** `/home/kali/.pyshare-app`  
**Test Baseline:** 81 passing tests (1 pre-existing expected duplicate-zip `UserWarning`)

---

## 1. Executive Summary

PyShare P1, P2, P2.1, and P2.2 established a production-tested foundation: an immutable central package store (`0444`/`0555`), process-safe `fcntl.flock` coordination, write-ahead transaction journaling with `fsync`, SQLite `WAL` registry tracking, PEP 425 ABI/platform separation, strict PEP 427 wheel extraction, a native store-aware backtracking solver with `pip`/`uv` fallback, dependency graph queries, deterministic v2 lockfiles, and v1 lockfile compatibility (`pyshare lock <proj> --check` and explicit `--migrate`). Live production currently manages **39 isolated environments**, **731 central store packages**, **2,016 links**, and **58.03% storage savings** (`~27.59 GB` reclaimed).

Extending PyShare into a complete Python ecosystem (**P3**: Python Version Management, Editable Installs, Git Dependencies, Build & Publish, and Workspaces) requires keeping P1/P2 invariants strictly intact while eliminating five structural gaps verified in the current codebase:

1. **Interpreter Management (`env.py`)** only wraps pre-existing binaries passed via `--python`; it has no discovery registry, `.python-version` support, managed toolchain store, or in-place environment interpreter switching/re-linking.
2. **Editable Installs (PEP 660)** do not exist; PyShare's central store hardens extracted wheels `0444`/`0555` and rejects executable/untracked mutability unless `--local` copies are materialized. Editable packages must never reside inside the shared immutable store.
3. **Git Dependencies** are explicitly rejected by `metadata.parse_requirement_strict()` (`only local file:// .whl references are safely supported`) and `resolver.parse_requirements_file()` has no `-e` support.
4. **Build & Publish (PEP 517/518)** relies entirely on delegating `--allow-sdist` to `pip wheel`; PyShare has no standalone isolated PEP 517 wheel/sdist builder and no upload/publish pipeline (`twine` is also absent from `/usr/bin/python3`).
5. **Workspaces** do not exist; multi-project operations today are independent except for opportunistic wheel deduplication in `store_packages` and read-only cross-project reporting via `graph.shared_with_other_projects()`.

**Key Architectural Recommendation:** Implement P3 strictly in dependency order — **(1) Python Version Management -> (2) PEP 517/518 Build Engine -> (3) PEP 660 Editable Installs -> (4) Git Dependencies -> (5) Build Publish -> (6) Workspaces** — so Editable Installs, Git Dependencies, and Workspaces all reuse a single hardened, isolated PEP 517 build subsystem and unified store/local storage rules rather than inventing overlapping subprocess hacks.

---

## 2. Verified Current Architecture

### 2.1 Existing Module Inventory (`src/pyshare/`)

Inspected directly across all 22 modules:

| Module | Verified Responsibility | Key Contracts / Limits |
| :--- | :--- | :--- |
| `config.py` | `PyShareConfig` home/dir paths (`store/`, `environments/`, `registry/{locks,journal,pyshare.db,projects.json}`, `cache/{wheels,tmp}`) | `ensure_dirs()` locks `locks/` & `journal/` to `0o700`. No `toolchains/`, `git/`, `builds/`, or workspace config paths yet. |
| `db.py` | `RegistryDB` (SQLite `WAL`, `synchronous=FULL`, `BEGIN IMMEDIATE`, `FOREIGN KEY ... ON DELETE RESTRICT`, auto `projects.json` snapshot) | Tables: `projects`, `store_packages`, `project_packages` (includes `storage_mode` `'shared'|'local'`). |
| `env.py` | `create_venv()`, `inspect_python_env()`, `_derive_tags_for_interpreter()`, `is_tag_set_compatible()` | Creates `--without-pip` venvs; inspects PEP 425 tags (handles interpreters without `packaging` installed via sysconfig probe, verified on Python 3.13.18). |
| `wheel.py` | PEP 427 validation (`1.x` wheels, `purelib`/`platlib`/`scripts`, zip slip/symlink/special-bit/duplicate-entry rejection), immutable `0444`/`0555` extraction + `.pyshare-meta.json` | Explicitly rejects `.data/headers/`, `.data/data/`, and non-`1.x` wheel versions. Warns on `.pth` and `.sqlite/.db` payloads. |
| `store.py` | `PackageStore`: `find_compatible()`, `verify_entry()` (SHA-256 + `0444`/`0555` + uid ownership + untracked file scan), `ingest_wheel()`, `remove_unused_entry()` | Enforces `_assert_inside_store()`; refuses mutations outside `~/.pyshare/store/`. |
| `linker.py` | `link_package_to_env()`, `copy_package_to_env_writable()`, `convert_linked_package_to_local()`, `unlink_paths_from_env()` | Links per-file so each venv owns local `__pycache__/` and merges namespace packages (`google.*`, `jaraco.*`). |
| `metadata.py` | `TargetEnvironment`, `PackageMetadata`, `MetadataIndex`, `parse_requirement_strict()`, `parse_core_metadata()`, `evaluate_marker()` | Uses `packaging` 26.2 + stdlib. `parse_requirement_strict()` rejects any `req.url` except `file://...whl`. |
| `solver.py` | `StoreArtifactProvider`, `WheelhouseArtifactProvider`, `InMemoryArtifactProvider`, `CompositeArtifactProvider`, `resolve_with_backtracking()`, `ResolutionConflictError` | Deterministic MRV backtracking with store-first ordering, additive extras, cycle handling, and multi-chain conflict formatting. |
| `graph.py` | `DependencyGraph` (`direct_packages`, `transitive_packages`, `dependencies_of`, `dependents_of`, `explain_why`, `impact_of_change`, `orphaned_if_removed`, `detect_cycles`, `shared_with_other_projects`) | Built strictly from validated metadata + evaluated markers/extras. |
| `lockfile.py` | `build_lockfile_v2()`, `validate_lockfile_payload()`, `verify_lockfile_artifacts()`, `check_lockfile_sync()`, `migrate_lockfile_v1_to_v2()` | Deterministic timestamp-free v2 with `lock_sha256` & `manifest_sha256`; read-only v1 `--check` and explicit `--migrate` compatibility. |
| `resolver.py` | `parse_requirements_file()`, `merge_requirements()`, `resolve_plan()`, `resolve_dependencies()`, `acquire_wheel()` | Native solver for offline `--no-index` / `native` / local `auto`; falls back to `pip --dry-run --report` or `uv pip compile` for remote index lookups; optional `--allow-sdist` invokes `pip wheel --no-deps`. |
| `project.py` | `ProjectManager`: `create_project()`, `install()`, `uninstall()`, `remove_project()`, `relocate_project()`, `switch_package_to_local()`, `plan_resolution()`, `inspect_conflicts()`, `build_project_graph()`, `check_lockfile_status()`, `migrate_project_lockfile()` | Two-phase install (Phase 1 store verify/ingest; Phase 2 journaled env link + DB + atomic manifest/lockfile + full rollback). |
| `locks.py` & `journal.py` | Process-safe `fcntl.flock` lock hierarchy (`gc` -> `project` -> `store` -> `registry`), `(boot_id, start_time)` PID liveness checks, durable JSON journals + `recover_pending_transactions()` | `fsync_dir` durability boundaries and idempotent crash recovery across all mutation phases. |
| `gc.py`, `stats.py`, `integrity.py`, `adopt.py`, `cli.py` | Orphan-safe GC (trash staging), physical vs virtual savings metrics, store+env+lockfile+manifest checker (`--repair`), venv scan/migration, and CLI entry points | Verified 0 store/symlink/lockfile issues across 39 live environments (21 existing detached/moved `manifest_mismatch` warnings cleanly preserved). |

### 2.2 Verified Host Toolchain (`/usr/bin/python3` = `3.14.10`)

- **Interpreters present**: `/usr/bin/python3` (`3.14.10`), `/home/kali/.local/bin/python3.13` (`3.13.18`, without system `packaging`). Python `3.10`–`3.12` are not installed on the host.
- **System CLI tools**: `git 2.53.0`, `uv 0.13.14`.
- **Installed Python packages on `/usr/bin/python3`**: `tomllib` (stdlib), `packaging 26.2`, `setuptools`, `build`.
- **Absent globally**: `pip`, `wheel`, `twine`, `editables`, `hatchling`, `flit_core` (note `/usr/share/python-wheels/` provides offline `pip-26.1.2` and `setuptools-78.1.1` wheels).

---

## 3. Five Feature Gap Analyses

### 3.1 Python Version Management

- **Existing implementation**: `env.py:create_venv()` accepts `base_python` passed via `pyshare create --python` or `init --python` and probes Python version + PEP 425 tags in `inspect_python_env()`. `projects` table records `python_version`, `python_executable`, and `abi_tags_json`.
- **Missing functionality**:
  - Automatic discovery of installed system/pyenv/mise/user interpreters (`PATH`, `/usr/bin`, `~/.local/bin`, `/opt`, `~/.pyenv/versions`, `~/.pyshare/toolchains`).
  - Toolchain registry & pinned interpreter resolution (`.python-version` file, `pyshare.json:python_version` range vs pinned binary, e.g. `3.13` resolving to `/home/kali/.local/bin/python3.13`).
  - Switching a project's Python interpreter safely (`pyshare python use <ver>`) with automatic compatibility check + relinking/rebuilding native extensions against new ABI tags (never silently leaving `cp313` binaries symlinked inside a `cp314` venv!).
  - Managed toolchain installation/uninstallation (verified standalone Python distributions under `~/.pyshare/toolchains/` or optional delegation to `uv python install` when authorized).
  - Lifecycle safety: refusing to remove a managed interpreter still referenced by any registered project in `projects.python_executable`.
- **Reusable modules**: `env.py` (`inspect_python_env`, `_derive_tags_for_interpreter`, `is_tag_set_compatible`), `metadata.py` (`TargetEnvironment`, `is_python_compatible`), `locks.py`, `journal.py`, `integrity.py`.
- **New modules & APIs required**: `src/pyshare/python_manager.py` (`PythonInterpreter`, `discover_interpreters()`, `resolve_interpreter(spec)`, `install_managed_python()`, `remove_managed_python()`, `switch_project_python(project, target_spec)`).
- **CLI commands**:
  - `pyshare python list [--available] [--json]`
  - `pyshare python install <version>` / `pyshare python uninstall <version>`
  - `pyshare python pin <version>` (writes `.python-version` or updates manifest constraint)
  - `pyshare env switch-python <version> [-p <project>]`
- **Lockfile & database changes**:
  - Additive SQLite table `managed_pythons (id, version, major_minor, executable_path UNIQUE, source, sha256, installed_at)`.
  - Additive optional `"requires_python"` range in `pyshare.json` alongside resolved `"python_version"`.
  - Existing lockfile `v2` `"target"` object already captures `python_version` and `python_full_version`.
- **Security implications**: Downloaded/managed interpreter archives must verify TLS + pinned SHA-256 checksums (never executing unverified tarballs/installers); untrusted relative `python` paths in `.python-version` must never override resolved executable safety without verification; managed dirs protected with safe permissions.
- **Storage implications**: Interpreters stored centrally under `~/.pyshare/toolchains/<ver>-<arch>/` and shared read-only (`pyvenv.cfg` + interpreter symlinks in `environments/<proj>/`), avoiding redundant multi-100 MB interpreter copies while GC protects active `projects.python_executable` references.
- **Compatibility risks**: Switching a project from e.g. `3.13` to `3.14` invalidates existing `cp313` binary symlinks in `environments/<proj>/`. Switch must re-resolve + relink (using `TargetEnvironment` + journaled rollback) or abort cleanly if native wheels are unavailable for the new ABI.
- **Testing requirements**: Interpreter discovery mock/fake binaries, `.python-version` precedence vs `--python`, project Python switching from 3.13 to 3.14 triggering ABI re-resolution and preserving shared store, rollback on failed switch, refusal to uninstall a referenced toolchain.
- **Implementation complexity**: **Medium** (discovery, pinning, and ABI-safe env switching are straightforward; optional standalone archive downloader requires strict checksum catalog maintenance or `uv` delegation).

---

### 3.2 Editable Installs (PEP 660)

- **Existing implementation**: None. `wheel.py` extracts wheels read-only (`0444`/`0555`) into `~/.pyshare/store/`. `db.py` + `linker.py` support `storage_mode='local'` copying files into `venv/lib/pythonX.Y/site-packages/`, and `wheel.py` already inspects `.pth` files during validation.
- **Missing functionality**:
  - Parsing `-e /path/to/pkg` in `parse_requirements_file()` and `--editable / -e` flags on `pyshare install`.
  - PEP 660 editable wheel build orchestration (`build_editable` hook via isolated PEP 517/518 backend) or fallback editable `.pth` + static metadata extraction for local source directories.
  - Recording editable packages as strictly **project-local** (`storage_mode='editable'`, NEVER ingested into `~/.pyshare/store/`!), tracking source path + installed `.pth` / finder files + `entry_points` wrappers + `.dist-info/direct_url.json`.
  - Re-extracting declared `Requires-Dist` / `Requires-Python` dependencies of an editable project cleanly into the shared resolver graph (`pyshare resolve`, `graph`, `why`, `lock`).
  - Preventing `integrity.py` and `gc.py` from misidentifying editable `.pth` / finder hooks as `replaced_file` or orphaned store leaks.
- **Reusable modules**: `metadata.py` (`parse_core_metadata`, `PackageMetadata`), `linker.py` (script wrapper generation `_render_entry_point_script`), `solver.py`, `graph.py`, `project.py` (journaled `_apply_project_packages`), `db.py`.
- **New modules & APIs required**: `src/pyshare/editable.py` (`EditableSpec`, `prepare_editable_distribution()`, `install_editable_into_env()`, `uninstall_editable_from_env()`), plus new `SourceProvider` hooks in `solver.py` for local source metadata.
- **CLI commands**:
  - `pyshare install -e <path>` (repeatable, combinable with regular packages)
  - `pyshare uninstall <editable-pkg>` (cleanly removes `.pth`/finder/`.dist-info`/scripts + prunes unused transitive store deps)
  - `pyshare list` displaying `"editable (<path>)"` in `Store/Mode` column.
- **Lockfile & database changes**:
  - `project_packages.storage_mode` remains `'shared'|'local'` for store-backed packages; add optional table `project_editables (id, project_id REFERENCES projects(id) ON DELETE CASCADE, name, version, source_path, wheel_filename, direct_url_json, linked_paths_json, requires_dist_json, installed_at, UNIQUE(project_id, name))` so editables never pollute `store_packages` or `store_package_id NOT NULL` FK!
  - `pyshare.json`: structured `"editables": [{"path": "../my-lib", "extras": []}]` (or `-e ../my-lib` entry normalized clearly).
  - Lockfile v2 additive entry `"editables"` (or `"source_type": "editable"` entries omitted from `store_packages` checksum enforcement while preserving exact dependency edges `requires_dist` so transitive dependencies remain reproducibly locked!).
- **Security implications**:
  - PEP 660 builds execute repository build backends (`pyproject.toml` `[build-system]`) — must run inside an isolated build environment, never inside the shared `~/.pyshare/store/`.
  - Path validation (`_resolve_safe_source_dir`): prevent symlink escapes when archiving/building metadata, and never mark an editable source directory read-only (`0444`).
  - `_pth` import hooks run during Python startup — isolate strictly inside the single project's `venv/site-packages/`.
- **Storage implications**: Editable package source stays cleanly in the developer's workspace directory (zero store duplication); all **transitive** dependencies of the editable package continue sharing `~/.pyshare/store/` via standard file-level symlinks!
- **Compatibility risks**: Legacy `setup.py`-only packages without `pyproject.toml` `[build-system]` require default `setuptools.build_meta` PEP 660 fallback (or `build_editable` shim), which may fail for ancient custom `distutils` setup scripts unless clear diagnostics are surfaced.
- **Testing requirements**: Build & install PEP 660 editable local package (`src/` layout & flat layout), verify live source edit immediately visible on import without reinstall, verify shared transitive deps deduplicated in store, verify uninstall cleanup & `check_integrity()` pass, verify rejection if `-e` targets another project's shared store.
- **Implementation complexity**: **Medium** (clean once PEP 517/518 builder exists; moderate without it).

---

### 3.3 Git Dependencies

- **Existing implementation**: None. `metadata.parse_requirement_strict()` explicitly rejects `git+https://...`, `git+ssh://...`, etc.
- **Missing functionality**:
  - Parsing PEP 508 Git URLs: `<name>[extras] @ git+<scheme>://<host>/<repo>.git[@<ref>][#egg=...&subdirectory=...]`.
  - Safe deterministic Git clone/fetch caching under `~/.pyshare/cache/git/<normalized-repo-hash>/` (bare mirror / worktree checkout with process-safe `fcntl.flock`).
  - Ref resolution (`main`, tag `v1.2.3`, or 40-char commit SHA) into an **immutable commit SHA** during resolution so two runs produce deterministic lockfiles.
  - Subdirectory packaging (`#subdirectory=packages/subpkg`) with strict path-containment check (`subpath` inside repo checkout, no `..` traversal).
  - Building a validated wheel from the checked-out commit (reusing PEP 517 builder) and storing it centrally keyed with commit provenance!
  - Private repo auth via standard `git` / SSH agent / `GIT_ASKPASS` / `.netrc` **without** capturing, logging, or persisting credentials into `pyshare.json`, `pyshare.lock`, `pyshare.db`, or journals!
- **Reusable modules**: `locks.py` (`fcntl.flock`), `metadata.py`, `wheel.py` (`validate_wheel`), `store.py` (`ingest_wheel`), `lockfile.py`, PEP 517 builder (Stage 3.2).
- **New modules & APIs required**: `src/pyshare/git_source.py` (`GitSpec`, `parse_git_requirement()`, `GitCacheManager`: `resolve_commit_sha()`, `checkout_immutable()`, `scrub_url_credentials()`).
- **CLI commands**:
  - `pyshare install "my-pkg @ git+https://github.com/org/repo.git@v1.2.0"`
  - `pyshare install -r requirements.txt` (accepting safe `git+...` lines)
  - `pyshare lock --update-git` / `pyshare cache clean --git` (or integrated into `pyshare gc --cache`).
- **Lockfile & database changes**:
  - Store Git-built wheels in `store/` using a commit-qualified `tag_key` or version/tag salt (e.g. `<tag_key>+git.<short12>`) OR a `source_packages` column `git_commit` (`store_packages.origin_json` / unique key `(name, version, tag_key)` with commit-aware tag_key) so two different commits of the same unbumped `version="0.1.0"` NEVER collide in `store/`!
  - Lockfile v2 per-package additive fields: `"source": {"type": "git", "url": "<sanitized_url>", "requested_ref": "<ref>", "commit": "<40-hex-sha>", "subdirectory": "..."}`. Lockfile validation guarantees `commit` is an immutable 40-char hex SHA and built wheel matches `wheel_sha256`.
- **Security implications**:
  - **High surface**:
    - Never log credentials embedded in URLs (`https://token@host/...` -> scrub credentials immediately or reject plaintext tokens unless redacted!).
    - Disable Git client hooks (`-c core.hooksPath=/dev/null`), external filter/smudge commands, and symlinks outside repo (`-c core.symlinks=false` or post-checkout traversal check); opt-in `--submodules` or shallow `--depth` checks safely.
    - Enforce `subdirectory` stays inside checkout root via `Path.resolve()`.
    - Build isolation mandatory: untrusted repository `setup.py` / backend code executes inside isolated `tmp` build venv, never touching `~/.pyshare/store/`.
- **Storage implications**: Bare Git cache deduplicates clones per upstream URL under `~/.pyshare/cache/git/`; built wheels are stored once physically per `(name, version, tag_key, git_commit_sha)` and symlinked across projects like any PyPI wheel! Two projects pinning the same commit share 1 physical store copy.
- **Compatibility risks**: Mutable branch refs (`@main`) drift over time if resolved fresh vs locked — mitigated by locking immutable commit SHA in `pyshare.lock` and honoring `pyshare install --locked` / `pyshare lock --check` without hitting network when commit + wheel already reside in store.
- **Testing requirements**: Local bare Git repositories in `tmp_path` (0 network access!): branch vs tag vs commit SHA resolution, `#subdirectory=` build, credential scrubbing in lockfiles/logs/journals, immutable commit sharing between two projects, same-version different-commit isolation in store, malicious `..` subdirectory & symlink escape rejection.
- **Implementation complexity**: **Medium-High** (depends cleanly on PEP 517 builder + store key commit differentiation).

---

### 3.4 Build & Publish (PEP 517/518)

- **Existing implementation**: Minimal indirect wheel build in `resolver.py:acquire_wheel()` lines 536–575 (`pip wheel --no-deps ...` when `--allow-sdist` is set) plus PEP 427 wheel validator `wheel.py:validate_wheel()`. No PEP 517 hook caller, no sdist builder, no `pyproject.toml` `[build-system]` parser, no publishing client. Notice `/usr/bin/python3` has `tomllib`, `setuptools`, and `build` installed, while `twine`, `hatchling`, and `flit_core` are absent globally.
- **Missing functionality**:
  - Parsing `pyproject.toml` `[project]` & `[build-system]` (`requires`, `build-backend`, `backend-path`) via stdlib `tomllib`.
  - Ephemeral isolated build environment provisioning under `~/.pyshare/cache/tmp/build-env-*` — crucially **reusing PyShare's own central store** via symlinks for build requirements (`setuptools`, `hatchling`, `flit_core`, `wheel`, `cython`, etc.) instead of downloading redundant copies on every build!
  - Executing PEP 517 hooks (`build_wheel`, `build_sdist`, `build_editable`, `prepare_metadata_for_build_wheel`) cleanly via subprocess worker script (PEP 517 protocol) or `python -m build`.
  - Validating built `.whl` with `wheel.validate_wheel()` and inspecting `.tar.gz` sdist archive safely (`tarfile` filter / size limits).
  - Publishing (`pyshare publish`) to PyPI / private PEP 503/upload repositories (multipart HTTP POST to repository upload URL, e.g. `https://upload.pypi.org/legacy/`), supporting SHA-256 attestations, `--dry-run`, `--skip-existing`, custom `--repository-url`, and secure credentials (`PYSHARE_PUBLISH_TOKEN` / `TWINE_PASSWORD` env var or `~/.pypotrc`-compatible netrc/env prompt — **never storing tokens in repo config or lockfiles!**).
- **Reusable modules**: `tomllib` (stdlib), `wheel.py` (`validate_wheel`, `compute_sha256`), `env.py` (`create_venv`, `remove_venv`), `store.py`, `resolver.py` + `solver.py` (to resolve `[build-system].requires` into isolated build venv using central store!).
- **New modules & APIs required**:
  - `src/pyshare/builder.py` (`BuildSystemSpec`, `parse_pyproject()`, `build_artifacts(source_dir, *, wheel=True, sdist=True, editable=False, isolated=True, find_links=..., no_index=...) -> BuildResult`)
  - `src/pyshare/publisher.py` (`PublishTarget`, `upload_artifacts(dist_files, *, repository_url, username, token, skip_existing=False, dry_run=False) -> PublishReport`) — implemented via stdlib `urllib.request`/`http.client` TLS verification (avoiding forcing global `twine` dependency!).
- **CLI commands**:
  - `pyshare build [path] [--wheel] [--sdist] [--out-dir dist] [--no-isolation] [--no-index] [-f ...]`
  - `pyshare publish [dist/*] [--repository-url ...] [--token-env ...] [--skip-existing] [--dry-run] [--yes]`
- **Lockfile & database changes**: None required in core `projects`/`store_packages` tables! Build outputs live in project `dist/` (or ephemeral cache when invoked internally for Git/sdist/editable).
- **Security implications**:
  - Build isolation executes arbitrary third-party backend Python code inside `[build-system]` — isolate env in `tmp_dir`, strip sensitive parent env vars (`PYSHARE_PUBLISH_TOKEN`, `TWINE_PASSWORD`, `AWS_*`, SSH vars unless explicitly needed), clean up build venv in `finally`, validate produced wheels with `validate_wheel()`.
  - Publishing: enforce HTTPS (unless explicit `--allow-insecure-http` for local `localhost` test servers), verify upload SHA-256 + `blake2_256` digests, never log Authorization/token headers, require non-empty `dist/` check before upload.
- **Storage implications**: Using PyShare's central store for `[build-system].requires` makes isolated builds near-instant and avoids duplicating `setuptools`/`hatchling` caches across builds.
- **Compatibility risks**: Offline `--no-index` builds require build backends (`setuptools`, `hatchling`, etc.) to exist in `store` or `--find-links`; `backend-path` in-tree PEP 517 backends must be restricted cleanly inside `source_dir`.
- **Testing requirements**: Build wheel + sdist using local mock PEP 517 backend and `setuptools` from local wheelhouse, test build-system isolation (build deps don't leak into project env), validate produced `.whl` with `validate_wheel()`, test `publish` against a local stdlib `http.server` mock PyPI upload endpoint verifying auth header + multipart payload + `--dry-run` + `--skip-existing` (409 handling), verify token redaction in error logs.
- **Implementation complexity**: **Medium** (stdlib `tomllib` + `packaging` + `urllib` + PyShare's existing env/store/validator keep dependency count at 0!).

---

### 3.5 Workspaces

- **Existing implementation**: None. Each project is independent in `projects` (`pyshare.json` + `pyshare.lock` + `~/.pyshare/environments/<name>`). `graph.py:shared_with_other_projects()` performs read-only reverse lookups across sibling projects, and `db.py` records project relationships cleanly.
- **Missing functionality**:
  - Workspace manifest (`pyshare-workspace.json` or `[tool.pyshare.workspace]` in root `pyproject.toml`) defining workspace `name`, `members` (glob or explicit paths, e.g. `packages/*`, `apps/api`), optional `python_version`, and shared dependency constraints (`shared_dependencies` / `[tool.pyshare.workspace.constraints]`).
  - Workspace-wide resolution & cross-project conflict checking (`pkg-api` needs `pydantic>=2.8` while `pkg-worker` needs `pydantic<2.9` -> unified consistent constraint across all workspace members, or explicit isolation toggle when members intentionally diverge!).
  - Local member-to-member dependencies (`apps/api` depends on `my-core` which is another workspace member -> linked cleanly as an editable local package without publishing to PyPI!).
  - Unified `pyshare-workspace.lock` (v2-compatible schema locking every third-party distribution + inter-member edges + per-member overrides) while keeping per-member isolated venvs OR explicit workspace shared constraints!
  - Workspace dependency graph (`pyshare workspace graph`), ordered topological sync (`pyshare workspace sync`), and cross-member `why` / impact analysis.
- **Reusable modules**: `project.py`, `solver.py`, `graph.py`, `lockfile.py`, `db.py`, `metadata.py`, plus Stage 3.3 (editable member linking) and Stage 3.2 (building workspace wheels).
- **New modules & APIs required**: `src/pyshare/workspace.py` (`WorkspaceManifest`, `WorkspaceMember`, `WorkspaceManager`: `init_workspace()`, `discover_members()`, `resolve_workspace()`, `sync_workspace()`, `workspace_graph()`, `check_workspace()`).
- **CLI commands**:
  - `pyshare workspace init [--members ...] [--python ...]`
  - `pyshare workspace list` / `pyshare workspace status`
  - `pyshare workspace resolve` / `pyshare workspace sync [--locked]`
  - `pyshare workspace graph [--json]` / `pyshare workspace check`
- **Lockfile & database changes**:
  - Additive SQLite tables:
    - `workspaces (id, name UNIQUE, root_dir UNIQUE, python_version, created_at, updated_at)`
    - `workspace_members (workspace_id REFERENCES workspaces(id) ON DELETE CASCADE, project_id REFERENCES projects(id) ON DELETE CASCADE, member_path, PRIMARY KEY (workspace_id, project_id))`
  - Dedicated workspace lockfile (`pyshare-workspace.lock`, deterministic JSON with `lock_sha256` mirroring lockfile v2 rules) mapping workspace packages cleanly without altering standalone project v1/v2 `pyshare.lock` compatibility!
- **Security implications**: Member glob expansion (`packages/*`) must verify every resolved member stays strictly inside `workspace.root_dir` (`resolve()` containment check, rejecting escaping symlinks); workspace sync locks must follow deterministic lock ordering (`gc` -> sorted member `project_lock`s) to eliminate deadlocks!
- **Storage implications**: Maximizes PyShare's core strength — all workspace members deduplicate third-party deps into `~/.pyshare/store/`, while intra-workspace package references link editably without store writes.
- **Compatibility risks**:
  - **Deadlock hazard** if concurrent `workspace sync` acquires `project_lock`s out of canonical alphabetical order -> MUST enforce sorted `project:<name>` lock acquisition order cleanly in `locks.py`!
  - Partial sync across 5 workspace members must journal multi-project state or commit each member cleanly under pre-verified `store` ingestion so failed resolution on member #4 never breaks already working members #1–#3 before commit!
  - Standalone `pyshare install` inside a workspace member directory must respect workspace lock/constraints cleanly or warn clearly.
- **Testing requirements**: Multi-member monorepo (`core`, `sdk`, `api`), intra-workspace editable links, cross-member version conflict caught before touching any member venv, consistent version selected across all members, workspace lockfile reproducibility, deterministic lock ordering under concurrent operations, glob containment escape rejection, per-member isolation preserved (`api` cannot import dev-only deps of `sdk` unless declared).
- **Implementation complexity**: **High** (depends directly on Editable Installs + Build + Python Version awareness + multi-project lock ordering).

---

## 4. Proposed Unified P3 Architecture

### 4.1 Target Filesystem Layout (`~/.pyshare/`)

Preserves all P1/P2 directories untouched while introducing cleanly scoped P3 roots:

```text
~/.pyshare/
├── store/                       # P1 immutable store (PyPI wheels + commit-pinned Git-built wheels)
├── environments/                # P1 isolated project venvs (symlinks + local overrides + editables)
├── toolchains/                  # [P3.1] Managed Python installations (optional)
├── registry/
│   ├── pyshare.db               # Additive schema migrations only (WAL + FK RESTRICT)
│   ├── projects.json            # Snapshot updated cleanly on registry commits
│   ├── locks/                   # Hierarchical fcntl locks (+ sorted multi-project lock ordering)
│   └── journal/                 # Durable write-ahead recovery journals (+ python_switch, git_ingest)
└── cache/
    ├── wheels/                  # Verified wheel cache
    ├── metadata/                # P2 SHA-256 metadata JSON cache
    ├── git/                     # [P3.4] Bare mirror / worktree cache keyed by repo hash
    └── tmp/                     # Ephemeral staging, build-env-*, and GC trash
```

### 4.2 Feature Dependency DAG

```text
[3.1 Python Version Management]
        │
        ▼
[3.2 PEP 517/518 Build Engine] ──────────────────► [3.5 Publish (PyPI/Private)]
   │                        │
   ▼                        ▼
[3.3 PEP 660 Editables]   [3.4 Git Dependencies]
   │                        │
   └───────────┬────────────┘
               ▼
       [3.6 Workspaces]
```

---

## 5. CLI & Public API Proposals

All new commands integrate cleanly under `pyshare.cli` with `--json` support, `BrokenPipeError` safety, and strict read-only behavior for inspection subcommands:

- **Python Versions**:
  - `pyshare python list [--available] [--json]`
  - `pyshare python install <ver>` / `uninstall <ver>` / `pin <ver>`
  - `pyshare env switch-python <ver> [-p <project>]`
- **Editable Installs**:
  - `pyshare install -e <path> ...` (in `project.py` & `resolver.py:parse_requirements_file`)
- **Git Dependencies**:
  - Standard PEP 508 syntax in `pyshare install "pkg @ git+https://...@ref"`, `-r requirements.txt`, and `pyshare lock`
- **Build & Publish**:
  - `pyshare build [path] [--wheel] [--sdist] [--out-dir dist] [--no-isolation]`
  - `pyshare publish [dist/*] [-r/--repository-url <url>] [--skip-existing] [--dry-run] [--yes]`
- **Workspaces**:
  - `pyshare workspace init|list|resolve|sync|graph|check`

Backward compatibility: Existing CLI syntax (`create`, `init`, `install`, `uninstall`, `resolve`, `conflicts`, `graph`, `why`, `lock`, `check`, `gc`, `recover`, `stats`, `scan`, `migrate`, `relocate`, `remove`, `run`, `env`) remains 100% preserved.

---

## 6. Database & Lockfile Implications

1. **Zero breaking SQLite migrations**: All P3 tables (`managed_pythons`, `project_editables`, `workspaces`, `workspace_members`) must be created cleanly via `CREATE TABLE IF NOT EXISTS` inside `_init_schema()` without rewriting existing `projects`, `store_packages`, or `project_packages` rows. Existing 39 production environments migrate automatically with zero downtime.
2. **Store key safety for Git-built wheels**: Non-PyPI wheels built from Git commits must never collide with PyPI distributions sharing the same version string (`0.1.0`). Include `git.<commit12>` inside `tag_key` (or `wheel_filename` build/local tag normalization consistent with PEP 427/440) and record `origin` metadata in `.pyshare-meta.json`.
3. **Lockfile v2 additive backward compatibility**:
   - Keep `schema_version = 2` for standard PyPI/local/Git/editable projects using additive optional top-level/per-entry keys only when P3 features are used (or bump cleanly to explicit `v3` *only* if workspace/multi-source semantics cannot remain backward-compatible, preserving `v1` + `v2` validators cleanly).
   - Recommended: Keep standard single-project deterministic lockfiles on `schema_version = 2` with additive `"source"` (`registry` | `git`) and `"editables"` fields canonicalized inside `lock_sha256`, and use a separate `pyshare-workspace.lock` (`workspace_schema: 1`) for multi-member workspaces.

---

## 7. Security Analysis

| Area | Primary Risk | Required Mitigation |
| :--- | :--- | :--- |
| **Python Toolchains** | Trojanned or MITM-tampered Python binary archives | Mandatory HTTPS + pinned SHA-256 verification before unpacking; `projects.python_executable` delete protection. |
| **PEP 660 Editables** | Backend arbitrary code execution & startup `.pth` injection across projects | Isolate `build_editable` backend venv; install `.pth`/finder strictly inside project's own `site-packages/`, NEVER into `~/.pyshare/store/`. |
| **Git Dependencies** | Credential leaks (`https://token@`), malicious `.git/hooks`, symlink traversal via `subdirectory=` | Strip embedded userinfo from URLs before logging/locking/DB storage; run `git` with `-c core.hooksPath=/dev/null`, `-c protocol.ext.allow=never`; pin 40-char commit SHA; verify `resolve()` containment inside repo. |
| **Build & Publish** | Unisolated build leakage; accidental PyPI token leaks in stderr/logs; insecure HTTP upload | Ephemeral store-backed build venv stripping parent tokens/secrets; validate every built `.whl` with `wheel.validate_wheel()`; HTTPS enforcement by default on `publish`; never write tokens to disk. |
| **Workspaces** | Path traversal via `members` globs (`../..`); multi-project deadlocks | Enforce `member_dir.resolve()` strictly inside `workspace_root`; acquire `project:<name>` locks strictly in alphabetical order under `gc_shared`. |

---

## 8. Compatibility Risks

1. **Production Baseline Preservation**: Production currently holds 39 projects, 731 store packages, and 2,016 links (`21` known moved/detached `manifest_mismatch` warnings). P3 schema extensions and `integrity.py` updates must keep all existing `v1`/`v2` lockfiles and shared links passing `pyshare check` cleanly.
2. **ABI Drift on Python Upgrade/Switch**: Changing a project's interpreter invalidates C/Rust extension wheels (`cp313` != `cp314`). Interpreter switching must be atomic/journaled and re-resolve native packages against the new `TargetEnvironment`.
3. **GC Reference Accounting**: Uninstalling or garbage-collecting after editable/git/workspace use must verify `project_editables` / `workspace_members` / `managed_pythons` references cleanly so shared transitive dependencies and shared toolchains are never deleted prematurely.
4. **Offline / Minimal Host Environments**: Only `setuptools` and `build` (plus offline `pip`/`setuptools` wheels in `/usr/share/python-wheels/`) are pre-installed globally on `/usr/bin/python3`; `twine`, `hatchling`, `flit_core`, `editables` are absent globally. P3 must run without demanding new system-wide package installs (resolving build backends via isolated build venvs + `--find-links` / index, and implementing lightweight HTTPS upload cleanly).

---

## 9. Test Strategy

All P3 tests must execute in isolated `tmp_path` directories and temporary `PYSHARE_HOME` roots using `/usr/bin/python3` (zero network dependence and zero modification of `~/.pyshare/`):

- **Python Management**: Mock/multi-interpreter discovery (`3.14.10` + `3.13.18` on host), `.python-version` precedence, `switch_project_python` re-linking & failure rollback, uninstall guard on referenced interpreter.
- **Build & Publish**: PEP 517 build via in-tree mock backend & local `setuptools` wheelhouse (zero network), sdist + wheel output verification via `validate_wheel()`, local `http.server` PyPI mock upload endpoint verifying multipart fields + auth headers + `--dry-run` + token redaction.
- **Editable Installs**: Local package PEP 660 / `.pth` editable install, live code edit visibility without reinstall, shared store transitive dedup, uninstall cleanup, integrity verification pass.
- **Git Dependencies**: Local bare `git` repositories in `tmp_path` testing branch/tag/commit pinning, `#subdirectory=`, credential scrubbing, two projects sharing same commit store entry, version-collision isolation across differing commits, path-escape rejection.
- **Workspaces**: Multi-package monorepo (`app -> core -> transitive external pkg`), editable member linking, unified constraint satisfaction, cross-member conflict explanation, deterministic `pyshare-workspace.lock`, deadlock-free concurrent sync, glob escape rejection.
- **Mandatory Regression Gate**: Every P3 milestone must pass the complete **81-test P1 + P2 suite** (`pytest -v`) with 0 regressions.

---

## 10. Recommended Implementation Order

Execute P3 incrementally in **five independent, testable sub-phases**:

1. **P3.1 — Python Version Management** (`python_manager.py`, `env.py`, `managed_pythons` DB table, `pyshare python ...`, `env switch-python`)
   - *Rationale*: Foundation for multi-interpreter lifecycle, clean `.python-version` handling, and safe ABI-checked switching before build/editable/workspace layers build on top of it.
2. **P3.2 — PEP 517/518 Build Engine (Build Core)** (`builder.py`, `pyshare build`)
   - *Rationale*: Isolated, central-store-accelerated PEP 517 wheel/sdist builder is a shared dependency of Editable Installs (`build_editable`), Git Dependencies (building wheels from commits), and Workspaces.
3. **P3.3 — PEP 660 Editable Installs** (`editable.py`, `project_editables`, `pyshare install -e`)
   - *Rationale*: Reuses Stage P3.2 `build_editable` cleanly while enforcing strict project-local isolation (`~/.pyshare/store/` stays 100% immutable).
4. **P3.4 — Git Dependencies** (`git_source.py`, `cache/git/`, commit-pinned `lockfile.py`, credential scrubbing)
   - *Rationale*: Reuses Stage P3.2 wheel build + P1 store deduplication cleanly via commit-qualified keys.
5. **P3.5 — Package Publishing** (`publisher.py`, `pyshare publish`)
   - *Rationale*: Pairs with Stage P3.2 artifacts via HTTPS multipart upload with zero global `twine` dependency.
6. **P3.6 — Workspaces** (`workspace.py`, `workspaces` / `workspace_members`, `pyshare-workspace.lock`, `pyshare workspace ...`)
   - *Rationale*: Built cleanly once Python selection, editable member links, PEP 517 builds, and Git/PyPI resolution all exist stably underneath.

---

## 11. Acceptance Criteria (Global P3 Gate)

1. All 81 existing P1 + P2 tests continue passing with 0 regressions and 0 skipped tests.
2. Production invariants (WAL/journal recovery, `0444`/`0555` store immutability, SHA-256 verification, GC safety, v1/v2 lockfile validation) remain intact.
3. Every P3 feature has dedicated isolated negative/failure/security tests (`path traversal`, `credential scrubbing`, `ABI mismatch`, `rollback`, `concurrency`).
4. Zero new mandatory third-party OS/system-Python dependencies introduced beyond what exists or runs in isolated temporary build environments.
5. Live production `~/.pyshare/` and its 39 registered environments remain backward-compatible and clean under `pyshare check`.

---

## 12. Feature Readiness Verdicts

| Feature | Verdict | Rationale |
| :--- | :---: | :--- |
| **1. Python Version Management** | **CONDITIONAL GO** | Host discovery, `.python-version`, lifecycle checks, and ABI-safe `switch-python` are straightforward **GO**; automated remote Python binary downloading requires explicit policy on verified archive sources/SHA-256 manifests (or `uv python` delegation). |
| **2. Build & Publish (PEP 517/518)** | **GO** | `tomllib`, `packaging`, `build`, and `setuptools` already exist on host; PyShare's store can accelerate isolated build envs cleanly, and stdlib `urllib`/`http.client` supports safe HTTPS multipart upload with strict token redaction. |
| **3. Editable Installs (PEP 660)** | **GO** | Clean fit once P3.2 `builder.py` (`build_editable`) lands; keeping editables in `project_editables` + venv `.pth`/finder hooks preserves `store/` immutability completely. |
| **4. Git Dependencies** | **CONDITIONAL GO** | **GO** once P3.2 builds wheels cleanly and P1/P2 enforces commit-SHA lockfile pinning, credential scrubbing (`user:pass@`), hook disabling, and commit-qualified store keys so identical versions at different commits never collide. |
| **5. Workspaces** | **GO** | Architectural design is clean on top of P2 `solver.py`/`graph.py` + P3.3 editables; implement **last** in P3.6 with sorted alphabetical `project_lock` acquisition to prevent deadlocks. |

---

**Recommended First Implementation Phase:** **P3.1 — Python Version Management**, followed immediately by **P3.2 — PEP 517/518 Build Engine**.

*Awaiting explicit user approval before modifying source code or beginning P3 implementation.*
