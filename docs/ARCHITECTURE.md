# PyShare Architecture

## 1. Storage & Linking Model

PyShare separates **physical package storage** (`~/.pyshare/store/`) from **project environments** (`~/.pyshare/environments/<project>/`):

1. **Central Store (`store.py`, `wheel.py`)**
   - Each package entry is keyed by `(canonical_name, version, tag_key)` under `store/<name>/<version>/<tag_key>/`.
   - Wheels are validated strictly against PEP 427 before extraction:
     - Path traversal, absolute paths, and zip symlink entries are rejected.
     - `.dist-info/WHEEL` (`Wheel-Version: 1.x`) and `METADATA` are required.
     - `.data/purelib/`, `.data/platlib/`, and `.data/scripts/` are supported; `.data/headers/`, `.data/data/`, or unknown `.data/*` subdirectories raise `UnsupportedWheelLayoutError`.
   - Extraction happens atomically in `cache/tmp/stage-*`, computes SHA-256 digests for all files into `.pyshare-meta.json`, hardens permissions (`0444`/`0555` files, `0555` dirs), and atomically moves the entry into `store/`.

2. **Project Environments & Smart Symlinking (`env.py`, `linker.py`)**
   - Every project gets an isolated Python `venv` created via `venv.EnvBuilder(with_pip=False)`.
   - Package directories are created in `venv/lib/pythonX.Y/site-packages/`, and individual package/metadata files are symlinked to `~/.pyshare/store/.../files/...`.
   - Why file-level symlinks instead of top-level directory symlinks?
     - **Immutable store**: Python writes `__pycache__/*.pyc` inside the project's real directory in `site-packages/` rather than failing on or polluting the read-only (`0555`) central store.
     - **Namespace packages**: Distributions sharing top-level packages (e.g. `google/*`, `jaraco/*`) merge cleanly without directory symlink collisions.
   - `console_scripts`, `gui_scripts`, and `.data/scripts/` wrappers are written per project into `venv/bin/` with the project's own Python shebang.

3. **Registry (`db.py`)**
   - SQLite (`~/.pyshare/registry/pyshare.db`) enforces `FOREIGN KEY ... ON DELETE RESTRICT` from `project_packages` to `store_packages` so referenced packages cannot be deleted from the DB.
   - Every committed transaction atomically regenerates `~/.pyshare/registry/projects.json`.

4. **Resolution & Error Recovery (`resolver.py`, `project.py`)**
   - `pip --python <venv_python> install --dry-run --ignore-installed --report <file>` resolves the combined direct dependencies (`existing + requested`).
   - Compatible store entries are reused without re-downloading; missing wheels are downloaded into `cache/wheels/`, verified by SHA-256, and ingested into the store **before** mutating the project's environment.
   - Environment linking tracks created paths and rolls back to the prior state on failure.
   - `pyshare.json` (manifest) and `pyshare.lock` (exact wheel names, tags, and SHA-256 hashes) are written atomically.

5. **GC, Stats & Integrity (`gc.py`, `stats.py`, `integrity.py`)**
   - **GC**: Finds `store_packages` with zero `project_packages` references, restores write bits temporarily, removes the store directory, prunes empty parent folders, and deletes the DB row.
   - **Stats**: Compares physical store bytes (1 copy per store entry) against virtual bytes (`sum(pkg_bytes * ref_count)`).
   - **Integrity**: Verifies store file existence, SHA-256 digests against `.pyshare-meta.json`, read-only modes, and every project's symlinks/scripts (`--repair` recreates missing/broken project symlinks).
