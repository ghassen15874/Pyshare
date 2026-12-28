# PyShare P3.1.1 — Test Portability & Interpreter-Agnostic Regression Report

- **Verdict**: **`GO — PYTHON 3.13 AND 3.14 TESTS PASSED`**
- **Repository**: `/home/kali/Desktop/Pyshare`
- **Previous Verified Commit**: `6e8fad19d963ca8d49fdfa43085cf80435e76b47`
- **Production Source**: `src/` **unmodified** (production safeguards untouched; `/home/kali/.pyshare-app/` untouched)
- **Production Data**: `/home/kali/.pyshare/` (untouched)

---

## 1. Root Causes

1. **Test harness passed active virtualenv `sys.executable` as an explicit base Python**:
   - When `pytest` ran from a PyShare-managed environment interpreter (`/home/kali/.pyshare/environments/MCPGeminiVideo/bin/python`), `sys.executable` pointed inside an environment containing `pyvenv.cfg`.
   - `PythonManager.inspect_interpreter(..., allow_virtualenv=False)` accurately rejected `python=sys.executable` and `inspect_interpreter(sys.executable)` with `CompatibilityError`.
2. **Hardcoded Python `3.14` / `cp314` assumptions in tests**:
   - `tests/test_p3_1_python_management.py`, `tests/test_p3_1_1_hardening.py`, and `tests/test_p2_1_audit.py` hardcoded `"3.14"`, `"314"`, and `"cp314-cp314-manylinux_2_28_x86_64"` when creating synthetic native wheels or asserting metadata of the running interpreter (`sys.executable`), causing failures when the test runner was Python `3.13.15`.

---

## 2. Exact Test Helper Implementation (`tests/conftest.py`)

Added four reusable, non-production helpers in [conftest.py](file:///home/kali/Desktop/Pyshare/tests/conftest.py) without modifying any `src/` validation rules:

- `resolve_base_interpreter(candidate: str | Path | None = None) -> Path`:
  - Checks `detect_virtualenv_cfg(target)` and extracts candidate base interpreters via `resolve_virtualenv_base_candidates()`, `sys._base_executable`, `sys.base_prefix`, and `sysconfig.get_config_var("prefix")`.
  - Validates each candidate independently with `detect_virtualenv_cfg(resolved) is None` and `probe_interpreter(resolved)` (`not probed.is_virtualenv`), matching the running `major.minor` when resolving the active interpreter, and returns the canonical base executable path.
- `native_cp_tag_for(probed: ProbedInterpreter) -> str`:
  - Derives a compatible CPython `manylinux` wheel tag directly from `probed.supported_tags` / `probed.major_minor` / `probed.architecture` (e.g., `cp313-cp313-manylinux_2_28_x86_64` on Python `3.13`, `cp314-cp314-manylinux_2_28_x86_64` on Python `3.14`).
- `find_base_interpreter_for_minor(major_minor: str) -> Path | None`:
  - Locates and validates a non-virtualenv host interpreter matching exact `major.minor`.
- `find_alternate_base_interpreter(exclude_major_minor: str) -> Path`:
  - Locates a validated non-virtualenv host interpreter with a different `major.minor` for bidirectional ABI switch and recovery testing (`3.13 <-> 3.14`).

---

## 3. Dynamic Python & ABI Test Generation Changes

- **Runtime metadata & wheel tags**: Native synthetic wheels (`native-mod`, `dual-abi`, `dual-ext`, `only-cur`, `cffi`, `torch-sim`) and metadata assertions (`version`, `major_minor`, `soabi`, `platform_tag`, `abi_tags`) now derive values dynamically from `probe_interpreter(resolve_base_interpreter())` and `probe_interpreter(find_alternate_base_interpreter(...))`.
- **Cross-version boundaries preserved**:
  - `test_p21_python_version_and_abi_boundary_across_314_and_313` in [test_p2_1_audit.py](file:///home/kali/Desktop/Pyshare/tests/test_p2_1_audit.py) explicitly acquires validated `3.14` and `3.13` base interpreters via `find_base_interpreter_for_minor()` so `cp313` vs `3.14` cross-ABI rejection is genuinely exercised from both runners.
  - `test_p31_abi_safe_switch_and_incompatible_rejection` dynamically builds both an incompatible native ABI wheel (`only-cur`) and an incompatible `Requires-Python` constraint (`>=<cur>` or `<alt>`), proving rejection in both switch directions (`3.14 -> 3.13` and `3.13 -> 3.14`).
- **Virtualenv rejection preserved**:
  - `test_p311_rejects_external_symlink_and_copies_virtualenvs` continues asserting rejection for external symlink-based venvs, `--copies` venvs, explicit `--python`, `.python-version`, AND explicitly verifies `pmgr.inspect_interpreter(sys.executable)` rejects the active `MCPGeminiVideo` venv when run inside it.

---

## 4. Files & Tests Modified or Added

- [conftest.py](file:///home/kali/Desktop/Pyshare/tests/conftest.py) (`+134` lines): base-interpreter resolution, alternate-interpreter discovery, and dynamic native wheel-tag helpers.
- [test_p3_1_1_hardening.py](file:///home/kali/Desktop/Pyshare/tests/test_p3_1_1_hardening.py) (`+118/-...`): updated base-interpreter creation, dynamic native ABI tags/versions across crash recovery tests, active-venv rejection check, plus new helper test `test_p311_test_base_interpreter_helper_validation`.
- [test_p3_1_python_management.py](file:///home/kali/Desktop/Pyshare/tests/test_p3_1_python_management.py) (`+191/-...`): removed hardcoded `3.14` / `cp314` / `sys.executable` assumptions while keeping all 8 P3.1 coverage checks intact.
- [test_p2_1_audit.py](file:///home/kali/Desktop/Pyshare/tests/test_p2_1_audit.py) (`+21/-7`): updated parity native wheel tag and explicit `3.14` / `3.13` base interpreter selection.
- Added [P3_1_1_MANAGED_INTERPRETER_VERIFICATION.md](file:///home/kali/Desktop/Pyshare/docs/P3_1_1_MANAGED_INTERPRETER_VERIFICATION.md) and this report ([P3_1_1_TEST_PORTABILITY_REPORT.md](file:///home/kali/Desktop/Pyshare/docs/P3_1_1_TEST_PORTABILITY_REPORT.md)).
- **`src/` unchanged**: `git diff src/` is empty.

---

## 5. Verification Results Under Python 3.13 (PyShare-Managed `MCPGeminiVideo`)

- **Interpreter**: `/home/kali/.pyshare/environments/MCPGeminiVideo/bin/python`
- **Metadata**: Python `3.13.15`, `SOABI = cpython-313-x86_64-linux-gnu`, `arch = x86_64`, `pytest 9.2.0`, `packaging 26.4`
- **Collection**:
  - `tests/test_p3_1_1_hardening.py --collect-only -q`: **`8 tests collected`**, exit `0`
  - `tests/test_p3_1_python_management.py --collect-only -q`: **`8 tests collected`**, exit `0`
  - Full suite `--collect-only -q`: **`97 tests collected`**, exit `0`
- **Focused suites**:
  - `-m pytest tests/test_p3_1_1_hardening.py -v`: **`8 passed, 0 failed, 0 skipped, 0 warnings`** in `3.24s`, exit `0`
  - `-m pytest tests/test_p3_1_python_management.py -v`: **`8 passed, 0 failed, 0 skipped, 0 warnings`** in `4.08s`, exit `0`
- **Full regression suite** (`/home/kali/.pyshare/environments/MCPGeminiVideo/bin/python -m pytest -v`):
  - Result: **`97 passed, 0 failed, 0 skipped, 1 expected warning`** in `30.57s`, exit `0`
  - Warning: expected `UserWarning: Duplicate name: 'duppkg/__init__.py'` in `tests/test_p1_failures.py::test_corrupt_and_malicious_wheels_rejected`.
  - `$HOME/.pyshare/tmp` verified cleanly empty (`total 8`) after run.

---

## 6. Verification Results Under Python 3.14 (`/usr/bin/python3`)

- **Interpreter**: `/usr/bin/python3`
- **Metadata**: Python `3.14.10`, `SOABI = cpython-314-x86_64-linux-gnu`, `arch = x86_64`, `pytest 9.1.1`, `packaging 26.2`
- **Collection**:
  - `tests/test_p3_1_1_hardening.py --collect-only -q`: **`8 tests collected`**, exit `0`
  - `tests/test_p3_1_python_management.py --collect-only -q`: **`8 tests collected`**, exit `0`
  - Full suite `--collect-only -q`: **`97 tests collected`**, exit `0`
- **Focused suites**:
  - `-m pytest tests/test_p3_1_1_hardening.py -v`: **`8 passed, 0 failed, 0 skipped, 0 warnings`** in `4.64s`, exit `0`
  - `-m pytest tests/test_p3_1_python_management.py -v`: **`8 passed, 0 failed, 0 skipped, 0 warnings`** in `6.05s`, exit `0`
- **Full regression suite** (`/usr/bin/python3 -m pytest -v`):
  - Result: **`97 passed, 0 failed, 0 skipped, 1 expected warning`** in `42.61s`, exit `0`
  - Warning: expected `UserWarning: Duplicate name: 'duppkg/__init__.py'` in `tests/test_p1_failures.py::test_corrupt_and_malicious_wheels_rejected`.
  - `$HOME/.pyshare/tmp` verified cleanly empty (`total 8`) after run.

---

## 7. Full Regression Comparison (`3.13` vs `3.14`)

| Suite / Check | Python `3.13.15` (`MCPGeminiVideo`) | Python `3.14.10` (`/usr/bin/python3`) |
|---|---|---|
| `test_p3_1_1_hardening.py` | `8 passed, 0 failed` (`3.24s`) | `8 passed, 0 failed` (`4.64s`) |
| `test_p3_1_python_management.py` | `8 passed, 0 failed` (`4.08s`) | `8 passed, 0 failed` (`6.05s`) |
| Full Suite (`pytest -v`) | `97 passed, 0 failed, 1 warning` (`30.57s`) | `97 passed, 0 failed, 1 warning` (`42.61s`) |
| `$HOME/.pyshare/tmp` Cleanup | Clean (`total 8`) | Clean (`total 8`) |

---

## 8. Production & Git Integrity

- `/home/kali/.pyshare-app/`, `/home/kali/.local/bin/pyshare`, `/home/kali/.pyshare/`, and `AIENG/pyshare.lock` (`012163da24d92729c864d4c9ec00c77fe891561651ae750b3ed8939c1a6c5c26`) were never modified (`4` tables, `39` projects, `731` store packages, `2,016` links).
- No `.venv` was created, no packages or Python toolchains were installed, and no code under `src/` was modified.
- All portability fixes and reports were committed cleanly and pushed to `origin/main` without rewriting history.

---

## 9. Remaining Limitations

1. Host tests that explicitly exercise cross-version switching and `cp313` vs `cp314` ABI rejection (`3.13 <-> 3.14`) require at least two base Python `3.1x` (`>= 3.10`) interpreters installed on the host.
2. Production (`/home/kali/.pyshare-app/`) still runs P0 (`pyshare 0.1.0`) until a separately approved deployment is executed.
