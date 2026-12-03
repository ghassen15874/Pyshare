# PyShare

**PyShare** is a centralized Python package storage manager for Linux (Kali/Debian/Ubuntu). It installs compatible Python wheel packages once physically into an immutable central store and links them via file-level symlinks into isolated Python `venv` environments.

## Features (v0.1.0)

- **Central Store**: One physical copy per compatible package version, Python ABI, and platform tag under `~/.pyshare/store/<package>/<version>/<tag>/`.
- **Smart Linking**: File-level symlinks into each project's isolated `venv/lib/pythonX.Y/site-packages/`, preserving per-project `__pycache__`, namespace package merging, and per-environment `console_scripts` wrappers.
- **Immutability Protection**: Central store files (`0444`/`0555`) and directories (`0555`) are hardened read-only to prevent accidental modification from any project.
- **Dependency Resolver**: Integrates with `pip` (and optionally `uv` via `--resolver uv`) to resolve full dependency graphs, handle version conflicts safely, and generate deterministic `pyshare.lock` lockfiles.
- **ABI & Platform Safety**: Inspects each project's Python interpreter PEP 425 tags so native extensions never mix across incompatible Python ABIs or platforms.
- **Strict Wheel Validation**: Supports standard PEP 427 wheels (`purelib`, `platlib`, `scripts`, `entry_points.txt`) and explicitly rejects unsupported layouts (`.data/headers/`, `.data/data/`, unsupported wheel versions, path traversal, or archive symlinks).
- **Garbage Collector**: `pyshare gc` safely removes unreferenced central store packages (`ref_count == 0`).
- **Storage Analyzer**: `pyshare stats` calculates physical vs. virtual storage and real disk space saved.
- **Integrity Checker**: `pyshare check` verifies store SHA-256 digests, read-only permissions, and project symlinks (`--repair` restores broken links).

## Installation

From the repository root:

```bash
pip install --no-build-isolation --break-system-packages -e .
```

Or run directly without modifying system site-packages:

```bash
PYTHONPATH=src python3 -m pyshare --help
```

## Quick Start

```bash
# Create two isolated projects
pyshare create project-a
pyshare create project-b

# Install dependencies in Project A
cd project-a
pyshare install requests==2.32.4 flask==3.1.0

# Install dependencies in Project B (requests==2.32.4 is reused from central store!)
cd ../project-b
pyshare install requests==2.32.4 numpy==2.2.0

# Inspect project dependencies, central store, and disk savings
pyshare list
pyshare store
pyshare stats

# Run commands inside a project's isolated environment
pyshare run -- python -c "import requests, numpy; print(requests.__file__)"

# Verify store integrity and project symlinks
pyshare check

# Install from requirements.txt or lockfile
pyshare install -r requirements.txt
pyshare install --locked

# Remove a project and garbage-collect unused store packages
pyshare remove project-a
pyshare gc

# Scan existing virtual environments and migrate them into PyShare
pyshare scan ~
pyshare migrate ~ --scan --delete-old
```

## Directory Layout

```text
~/.pyshare/
├── store/
│   └── <package>/
│       └── <version>/
│           └── <compat-tag>/
│               ├── .pyshare-meta.json
│               ├── files/
│               └── scripts/
├── environments/
│   ├── project-a/
│   └── project-b/
├── registry/
│   ├── pyshare.db
│   └── projects.json
└── cache/
    ├── wheels/
    └── tmp/
```

Set `PYSHARE_HOME` (or pass `--home <path>`) to use a custom storage root.

## Development & Tests

```bash
pytest -v
```
