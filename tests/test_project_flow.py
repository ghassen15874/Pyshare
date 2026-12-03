"""End-to-end project isolation, sharing, lockfile, and conflict handling tests."""

from __future__ import annotations

import json
import subprocess
from pathlib import Path

import pytest

from pyshare.config import PyShareConfig
from pyshare.exceptions import DependencyResolutionError, UnsupportedWheelLayoutError
from pyshare.project import ProjectManager


def test_two_projects_share_requests_while_staying_isolated(
    tmp_path: Path,
    monkeypatch: pytest.MonkeyPatch,
    config: PyShareConfig,
    wheelhouse: Path,
    build_wheel,
) -> None:
    monkeypatch.chdir(tmp_path)

    # Build synthetic wheels mirroring the Project A / Project B proposal
    build_wheel("urllib3-mock", "2.2.0")
    build_wheel("requests-mock", "2.32.4", requires_dist=["urllib3-mock>=2.0"])
    build_wheel("werkzeug-mock", "3.1.0")
    build_wheel("flask-mock", "3.1.0", requires_dist=["werkzeug-mock>=3.0"])
    build_wheel("numpy-mock", "2.2.0")

    mgr = ProjectManager(config)
    proj_a = mgr.create_project("project-a")
    proj_b = mgr.create_project("project-b")

    res_a = mgr.install(
        proj_a,
        ["requests-mock==2.32.4", "flask-mock==3.1.0"],
        find_links=[str(wheelhouse)],
        no_index=True,
    )
    assert res_a.stored_count == 4
    assert res_a.reused_count == 0

    res_b = mgr.install(
        proj_b,
        ["requests-mock==2.32.4", "numpy-mock==2.2.0"],
        find_links=[str(wheelhouse)],
        no_index=True,
    )
    # requests-mock + urllib3-mock are reused from store; only numpy-mock is newly stored!
    assert res_b.reused_count == 2
    assert res_b.stored_count == 1

    # Verify same physical inode/target for requests-mock in both projects
    req_a = (
        Path(proj_a.env_path)
        / "lib"
        / f"python{proj_a.python_version.rsplit('.', 1)[0]}"
        / "site-packages"
        / "requests_mock"
        / "__init__.py"
    )
    req_b = (
        Path(proj_b.env_path)
        / "lib"
        / f"python{proj_b.python_version.rsplit('.', 1)[0]}"
        / "site-packages"
        / "requests_mock"
        / "__init__.py"
    )
    assert req_a.is_symlink() and req_b.is_symlink()
    assert req_a.resolve() == req_b.resolve()

    # Verify isolation: Project A cannot import numpy_mock; Project B cannot import flask_mock
    check_a = subprocess.run(
        [
            proj_a.python_executable,
            "-c",
            "import requests_mock, flask_mock\ntry:\n import numpy_mock\n raise SystemExit(2)\nexcept ImportError:\n print('isolated-a')",
        ],
        capture_output=True,
        text=True,
        check=True,
    )
    assert check_a.stdout.strip() == "isolated-a"

    check_b = subprocess.run(
        [
            proj_b.python_executable,
            "-c",
            "import requests_mock, numpy_mock\ntry:\n import flask_mock\n raise SystemExit(2)\nexcept ImportError:\n print('isolated-b')",
        ],
        capture_output=True,
        text=True,
        check=True,
    )
    assert check_b.stdout.strip() == "isolated-b"

    # Verify projects.json snapshot was updated
    projects_json = json.loads(config.projects_json_path.read_text(encoding="utf-8"))
    assert "project-a" in projects_json["projects"]
    assert "project-b" in projects_json["projects"]


def test_requirements_file_and_locked_install(
    tmp_path: Path,
    monkeypatch: pytest.MonkeyPatch,
    config: PyShareConfig,
    wheelhouse: Path,
    build_wheel,
) -> None:
    monkeypatch.chdir(tmp_path)
    build_wheel("dep-core", "1.0.0")
    build_wheel("web-app", "2.0.0", requires_dist=["dep-core==1.0.0"])

    mgr = ProjectManager(config)
    proj = mgr.create_project("req-proj")

    req_txt = Path(proj.project_dir) / "requirements.txt"
    req_txt.write_text(f"-f {wheelhouse}\n--no-index\nweb-app==2.0.0\n", encoding="utf-8")

    res = mgr.install(proj, requirements_files=[req_txt])
    assert res.total_packages == 2
    assert (Path(proj.project_dir) / "pyshare.lock").is_file()

    # Create second project reusing lockfile deterministically
    proj2 = mgr.create_project("req-proj-2")
    (Path(proj2.project_dir) / "pyshare.lock").write_text(
        (Path(proj.project_dir) / "pyshare.lock").read_text(encoding="utf-8"),
        encoding="utf-8",
    )
    res2 = mgr.install(proj2, locked=True)
    assert res2.total_packages == 2
    assert res2.reused_count == 2


def test_version_conflict_and_rollback_safety(
    tmp_path: Path,
    monkeypatch: pytest.MonkeyPatch,
    config: PyShareConfig,
    wheelhouse: Path,
    build_wheel,
) -> None:
    monkeypatch.chdir(tmp_path)
    build_wheel("base-lib", "1.0.0")
    build_wheel("base-lib", "2.0.0")
    build_wheel("plugin-x", "1.0.0", requires_dist=["base-lib==1.0.0"])
    build_wheel("bad-wheel", "1.0.0", extra_entries={"bad_wheel-1.0.0.data/headers/x.h": "int x;"})

    mgr = ProjectManager(config)
    proj = mgr.create_project("conflict-proj")
    mgr.install(
        proj,
        ["plugin-x==1.0.0"],
        find_links=[str(wheelhouse)],
        no_index=True,
    )

    # Conflicting requirement fails cleanly without corrupting existing packages
    with pytest.raises(DependencyResolutionError):
        mgr.install(
            proj,
            ["base-lib==2.0.0"],
            find_links=[str(wheelhouse)],
            no_index=True,
        )
    assert len(mgr.db.get_project_packages(proj.id)) == 2

    # Unsupported wheel layout fails BEFORE touching project links
    with pytest.raises(UnsupportedWheelLayoutError):
        mgr.install(
            proj,
            ["bad-wheel==1.0.0"],
            find_links=[str(wheelhouse)],
            no_index=True,
        )
    assert len(mgr.db.get_project_packages(proj.id)) == 2


def test_uninstall_prunes_orphaned_transitive_deps(
    tmp_path: Path,
    monkeypatch: pytest.MonkeyPatch,
    config: PyShareConfig,
    wheelhouse: Path,
    build_wheel,
) -> None:
    monkeypatch.chdir(tmp_path)
    build_wheel("child-dep", "1.0.0")
    build_wheel("parent-pkg", "1.0.0", requires_dist=["child-dep==1.0.0"])
    build_wheel("keep-pkg", "1.0.0")

    mgr = ProjectManager(config)
    proj = mgr.create_project("uninst-proj")
    mgr.install(
        proj,
        ["parent-pkg==1.0.0", "keep-pkg==1.0.0"],
        find_links=[str(wheelhouse)],
        no_index=True,
    )
    assert len(mgr.db.get_project_packages(proj.id)) == 3

    res = mgr.uninstall(
        proj,
        ["parent-pkg"],
        find_links=[str(wheelhouse)],
        no_index=True,
    )
    assert res.total_packages == 1
    remaining = mgr.db.get_project_packages(proj.id)
    assert [p.store_package.name for p in remaining] == ["keep-pkg"]
