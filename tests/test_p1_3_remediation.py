"""P1.3 remediation tests: BrokenPipeError handling, project relocation, detached/legacy projects, and local override preserving modified files."""

from __future__ import annotations

import json
import os
import shutil
import subprocess
import sys
from pathlib import Path

import pytest

from pyshare.cli import main
from pyshare.config import MANIFEST_FILENAME, PyShareConfig
from pyshare.exceptions import ConfigError
from pyshare.gc import run_gc
from pyshare.integrity import check_integrity
from pyshare.project import ProjectManager
from pyshare.wheel import compute_sha256


def test_broken_pipe_exits_cleanly_without_traceback(
    tmp_path: Path,
    monkeypatch: pytest.MonkeyPatch,
    config: PyShareConfig,
    wheelhouse: Path,
    build_wheel,
) -> None:
    """Closing stdout pipe early returns 0 with empty stderr, while real errors still go to stderr."""
    monkeypatch.chdir(tmp_path)
    build_wheel("pipe-pkg", "1.0.0", files={"pipe_pkg/__init__.py": "X = 1\n" * 2000})
    mgr = ProjectManager(config)
    proj = mgr.create_project("pipe-proj")
    mgr.install(proj, ["pipe-pkg==1.0.0"], find_links=[str(wheelhouse)], no_index=True)

    env = os.environ.copy()
    src_root = str(Path(__file__).resolve().parents[1] / "src")
    env["PYTHONPATH"] = f"{src_root}:{env['PYTHONPATH']}" if env.get("PYTHONPATH") else src_root

    # Produce large output (`stats --json` / `list --json`) and close reader after 1 line
    proc = subprocess.Popen(
        [sys.executable, "-m", "pyshare", "--home", str(config.home), "stats", "--json"],
        stdout=subprocess.PIPE,
        stderr=subprocess.PIPE,
        env=env,
    )
    assert proc.stdout is not None
    assert proc.stderr is not None
    first_line = proc.stdout.readline()
    assert first_line
    proc.stdout.close()  # triggers SIGPIPE / BrokenPipeError if PyShare keeps writing
    stderr_out = proc.stderr.read().decode("utf-8", errors="replace")
    proc.stderr.close()
    rc = proc.wait(timeout=10)
    assert rc == 0
    assert "BrokenPipeError" not in stderr_out
    assert stderr_out == ""

    # Verify normal errors still report to stderr and exit non-zero
    err_proc = subprocess.run(
        [sys.executable, "-m", "pyshare", "--home", str(config.home), "list", "-p", "nonexistent-proj"],
        capture_output=True,
        text=True,
        env=env,
        check=False,
    )
    assert err_proc.returncode == 1
    assert "Error:" in err_proc.stderr


def test_relocate_moved_project_preserves_links_and_passes_check(
    tmp_path: Path,
    monkeypatch: pytest.MonkeyPatch,
    config: PyShareConfig,
    wheelhouse: Path,
    build_wheel,
) -> None:
    monkeypatch.chdir(tmp_path)
    build_wheel("reloc-pkg", "1.2.3")
    mgr = ProjectManager(config)
    proj = mgr.create_project("moved-proj", project_dir=tmp_path / "orig" / "moved-proj")
    mgr.install(proj, ["reloc-pkg==1.2.3"], find_links=[str(wheelhouse)], no_index=True)

    new_dir = tmp_path / "archive" / "moved-proj"
    new_dir.parent.mkdir(parents=True, exist_ok=True)
    shutil.move(str(proj.project_dir), str(new_dir))

    before = check_integrity(config, mgr.db)
    assert not before.ok
    assert any(
        i.kind == "manifest_mismatch" and "legacy/detached" in i.detail
        for i in before.issues
    )

    rc = main(["--home", str(config.home), "relocate", "moved-proj", str(new_dir)])
    assert rc == 0

    after = check_integrity(config, mgr.db)
    assert after.ok, f"Unexpected issues after relocate: {after.issues}"
    updated = mgr.db.get_project("moved-proj")
    assert Path(updated.project_dir) == new_dir.resolve()
    assert len(mgr.db.get_project_packages(updated.id)) == 1

    # projects.json snapshot also reflects the relocated directory
    pj = json.loads(config.projects_json_path.read_text(encoding="utf-8"))
    assert Path(pj["projects"]["moved-proj"]["project_dir"]) == new_dir.resolve()


def test_relocate_rejects_mismatched_or_missing_manifest(
    tmp_path: Path,
    monkeypatch: pytest.MonkeyPatch,
    config: PyShareConfig,
) -> None:
    monkeypatch.chdir(tmp_path)
    mgr = ProjectManager(config)
    mgr.create_project("alpha-proj", project_dir=tmp_path / "alpha")
    other = mgr.create_project("beta-proj", project_dir=tmp_path / "beta")

    empty_dir = tmp_path / "empty"
    empty_dir.mkdir()
    with pytest.raises(ConfigError, match="no pyshare.json"):
        mgr.relocate_project("alpha-proj", empty_dir)

    with pytest.raises(ConfigError, match="belongs to 'beta-proj'"):
        mgr.relocate_project("alpha-proj", Path(other.project_dir))


def test_detached_legacy_project_flagged_without_fabricating_manifest(
    tmp_path: Path,
    monkeypatch: pytest.MonkeyPatch,
    config: PyShareConfig,
    wheelhouse: Path,
    build_wheel,
) -> None:
    monkeypatch.chdir(tmp_path)
    build_wheel("det-pkg", "1.0.0")
    mgr = ProjectManager(config)
    proj = mgr.create_project("detached-proj", project_dir=tmp_path / "gone")
    mgr.install(proj, ["det-pkg==1.0.0"], find_links=[str(wheelhouse)], no_index=True)

    shutil.rmtree(proj.project_dir)

    report = check_integrity(config, mgr.db)
    assert not report.ok
    assert any(
        i.target == "detached-proj"
        and i.kind == "manifest_mismatch"
        and not i.repairable
        and "legacy/detached" in i.detail
        for i in report.issues
    )
    assert not Path(proj.project_dir).exists()
    assert not (Path(proj.project_dir) / MANIFEST_FILENAME).exists()
    assert Path(proj.env_path).is_dir()


def test_switch_package_to_local_preserves_modified_regular_file(
    tmp_path: Path,
    monkeypatch: pytest.MonkeyPatch,
    config: PyShareConfig,
    wheelhouse: Path,
    build_wheel,
) -> None:
    """Switching a package to local mode preserves an overwritten regular file while protecting the central store."""
    monkeypatch.chdir(tmp_path)
    build_wheel(
        "einx-sim",
        "0.4.3",
        files={
            "einx_sim/__init__.py": "VERSION = '0.4.3'\n",
            "docs/source/conf.py": "project = 'einx'\n",
        },
    )
    mgr = ProjectManager(config)
    proj = mgr.create_project("sound-sim")
    mgr.install(proj, ["einx-sim==0.4.3"], find_links=[str(wheelhouse)], no_index=True)

    site_pkg = Path(proj.env_path) / "lib"
    sp_dirs = list(site_pkg.glob("python*/site-packages"))
    assert len(sp_dirs) == 1
    sp_dir = sp_dirs[0]

    conf_dst = sp_dir / "docs" / "source" / "conf.py"
    init_dst = sp_dir / "einx_sim" / "__init__.py"
    assert conf_dst.is_symlink()
    assert init_dst.is_symlink()
    store_conf_target = conf_dst.resolve()
    store_conf_sha = compute_sha256(store_conf_target)

    # External install replaces the conf.py symlink with another package's regular file
    conf_dst.unlink()
    custom_content = "project = 'Phonemizer'\n"
    conf_dst.write_text(custom_content, encoding="utf-8")
    custom_sha = compute_sha256(conf_dst)

    before = check_integrity(config, mgr.db)
    assert not before.ok
    assert any(i.kind == "replaced_file" and str(conf_dst) in i.detail for i in before.issues)

    # Also verify detached scenario doesn't invent manifest if project_dir is missing
    updated_pp = mgr.switch_package_to_local("sound-sim", "einx-sim")
    assert updated_pp.storage_mode == "local"

    # Modified file preserved byte-for-byte; sibling symlink converted to regular writable copy
    assert not conf_dst.is_symlink() and conf_dst.is_file()
    assert compute_sha256(conf_dst) == custom_sha
    assert conf_dst.read_text(encoding="utf-8") == custom_content
    assert not init_dst.is_symlink() and init_dst.is_file()
    assert init_dst.read_text(encoding="utf-8") == "VERSION = '0.4.3'\n"

    # Central store copy remains intact and unchanged
    assert compute_sha256(store_conf_target) == store_conf_sha

    # Integrity check now passes cleanly; GC keeps store package referenced
    after = check_integrity(config, mgr.db)
    assert after.ok, f"Unexpected integrity issues: {after.issues}"
    gc_res = run_gc(config, mgr.db, dry_run=True)
    assert gc_res.removed_packages == []
