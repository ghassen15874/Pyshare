"""P1 tests for process-safe concurrency, locking, timeouts, and stale lock recovery."""

from __future__ import annotations

import json
import multiprocessing
import os
import shutil
import subprocess
import sys
import time
from pathlib import Path

import pytest

from pyshare.config import PyShareConfig, get_config
from pyshare.db import RegistryDB
from pyshare.exceptions import LockTimeoutError, ProjectNotFoundError
from pyshare.gc import run_gc
from pyshare.integrity import check_integrity
from pyshare.locks import LockManager
from pyshare.project import ProjectManager


def _worker_install(home_str: str, project_name: str, specs: list[str], wh_str: str, err_q) -> None:
    try:
        cfg = get_config(home_str)
        mgr = ProjectManager(cfg)
        proj = mgr.db.get_project(project_name)
        mgr.install(proj, specs, find_links=[wh_str], no_index=True)
    except Exception as exc:
        err_q.put(f"{project_name}: {type(exc).__name__}: {exc}")


def _worker_gc(home_str: str, err_q) -> None:
    try:
        cfg = get_config(home_str)
        db = RegistryDB(cfg)
        run_gc(cfg, db)
    except Exception as exc:
        err_q.put(f"gc: {type(exc).__name__}: {exc}")


def _worker_remove(home_str: str, project_name: str, res_q) -> None:
    try:
        cfg = get_config(home_str)
        mgr = ProjectManager(cfg)
        mgr.remove_project(project_name)
        res_q.put(("removed", project_name))
    except ProjectNotFoundError:
        res_q.put(("not_found", project_name))
    except Exception as exc:
        res_q.put(("error", f"{type(exc).__name__}: {exc}"))


def _worker_hold_lock(home_str: str, lock_name: str, ready_ev, release_ev) -> None:
    cfg = get_config(home_str)
    lm = LockManager(cfg, timeout=5.0)
    with lm.acquire(lock_name, exclusive=True, operation="test_holder"):
        ready_ev.set()
        release_ev.wait(timeout=10.0)


def test_concurrent_install_same_package_two_processes(
    tmp_path: Path,
    monkeypatch: pytest.MonkeyPatch,
    config: PyShareConfig,
    wheelhouse: Path,
    build_wheel,
) -> None:
    monkeypatch.chdir(tmp_path)
    build_wheel("common-dep", "1.0.0")
    build_wheel("shared-top", "2.0.0", requires_dist=["common-dep==1.0.0"])

    mgr = ProjectManager(config)
    mgr.create_project("conc-a", project_dir=tmp_path / "conc-a")
    mgr.create_project("conc-b", project_dir=tmp_path / "conc-b")

    ctx = multiprocessing.get_context("spawn")
    err_q = ctx.Queue()
    p1 = ctx.Process(
        target=_worker_install,
        args=(str(config.home), "conc-a", ["shared-top==2.0.0"], str(wheelhouse), err_q),
    )
    p2 = ctx.Process(
        target=_worker_install,
        args=(str(config.home), "conc-b", ["shared-top==2.0.0"], str(wheelhouse), err_q),
    )
    p1.start()
    p2.start()
    p1.join(timeout=60)
    p2.join(timeout=60)

    assert p1.exitcode == 0 and p2.exitcode == 0
    assert err_q.empty(), err_q.get()

    assert len(mgr.db.list_store_packages()) == 2
    assert check_integrity(config, mgr.db).ok


def test_concurrent_install_different_packages_and_gc_coordination(
    tmp_path: Path,
    monkeypatch: pytest.MonkeyPatch,
    config: PyShareConfig,
    wheelhouse: Path,
    build_wheel,
) -> None:
    monkeypatch.chdir(tmp_path)
    build_wheel("pkg-alpha", "1.0.0")
    build_wheel("pkg-beta", "1.0.0")
    build_wheel("pkg-unused", "1.0.0")

    mgr = ProjectManager(config)
    # Ingest pkg-unused via a temp project then remove it so GC has real work
    tmp_proj = mgr.create_project("temp-proj", project_dir=tmp_path / "temp-proj")
    mgr.install(tmp_proj, ["pkg-unused==1.0.0"], find_links=[str(wheelhouse)], no_index=True)
    mgr.remove_project("temp-proj")

    mgr.create_project("diff-a", project_dir=tmp_path / "diff-a")
    mgr.create_project("diff-b", project_dir=tmp_path / "diff-b")

    ctx = multiprocessing.get_context("spawn")
    err_q = ctx.Queue()
    procs = [
        ctx.Process(target=_worker_install, args=(str(config.home), "diff-a", ["pkg-alpha==1.0.0"], str(wheelhouse), err_q)),
        ctx.Process(target=_worker_install, args=(str(config.home), "diff-b", ["pkg-beta==1.0.0"], str(wheelhouse), err_q)),
        ctx.Process(target=_worker_gc, args=(str(config.home), err_q)),
        ctx.Process(target=_worker_gc, args=(str(config.home), err_q)),
    ]
    for p in procs:
        p.start()
    for p in procs:
        p.join(timeout=60)
        assert p.exitcode == 0

    assert err_q.empty(), err_q.get()

    names = {sp.name for sp in mgr.db.list_store_packages()}
    assert {"pkg-alpha", "pkg-beta"}.issubset(names)
    # pkg-unused may have been deleted before or after installs depending on scheduling,
    # run final GC to verify clean convergence and zero errors
    run_gc(config, mgr.db)
    assert {sp.name for sp in mgr.db.list_store_packages()} == {"pkg-alpha", "pkg-beta"}
    assert check_integrity(config, mgr.db).ok


def test_concurrent_project_removal_and_install_serialize(
    tmp_path: Path,
    monkeypatch: pytest.MonkeyPatch,
    config: PyShareConfig,
    wheelhouse: Path,
    build_wheel,
) -> None:
    monkeypatch.chdir(tmp_path)
    build_wheel("race-pkg", "1.0.0")

    mgr = ProjectManager(config)
    mgr.create_project("race-proj", project_dir=tmp_path / "race-proj")

    ctx = multiprocessing.get_context("spawn")
    res_q = ctx.Queue()
    err_q = ctx.Queue()
    p_rem1 = ctx.Process(target=_worker_remove, args=(str(config.home), "race-proj", res_q))
    p_rem2 = ctx.Process(target=_worker_remove, args=(str(config.home), "race-proj", res_q))
    p_inst = ctx.Process(
        target=_worker_install,
        args=(str(config.home), "race-proj", ["race-pkg==1.0.0"], str(wheelhouse), err_q),
    )

    p_rem1.start()
    p_rem2.start()
    p_inst.start()
    for p in (p_rem1, p_rem2, p_inst):
        p.join(timeout=60)
        assert p.exitcode == 0

    outcomes = [res_q.get(timeout=5), res_q.get(timeout=5)]
    assert ("removed", "race-proj") in outcomes
    assert ("not_found", "race-proj") in outcomes
    assert all(o[0] != "error" for o in outcomes)
    # Either install ran before removal, or raised ProjectNotFoundError cleanly after removal
    if not err_q.empty():
        assert "ProjectNotFoundError" in err_q.get()
    assert check_integrity(config, mgr.db).ok


def test_lock_timeout_and_stale_lock_recovery(config: PyShareConfig) -> None:
    ctx = multiprocessing.get_context("spawn")
    ready_ev = ctx.Event()
    release_ev = ctx.Event()
    holder = ctx.Process(
        target=_worker_hold_lock,
        args=(str(config.home), "project:locked-proj", ready_ev, release_ev),
    )
    holder.start()
    try:
        assert ready_ev.wait(timeout=10.0)
        short_lm = LockManager(config, timeout=0.15)
        with pytest.raises(LockTimeoutError, match="Timed out"):
            with short_lm.project_lock("locked-proj", exclusive=True, operation="contender"):
                pass

        # Live lock must NOT be treated as stale
        statuses = short_lm.inspect_locks()
        assert any(s.lock_name == "project:locked-proj" and s.is_held and not s.is_stale for s in statuses)
        assert short_lm.recover_stale_locks() == []
    finally:
        release_ev.set()
        holder.join(timeout=10.0)

    # Simulate stale lock metadata left by a crashed PID
    lm = LockManager(config, timeout=1.0)
    stale_lock_path = config.locks_dir / "project_dead-proj.lock"
    stale_meta_path = config.locks_dir / "project_dead-proj.lock.meta.json"
    stale_lock_path.touch()
    stale_meta_path.write_text(
        json.dumps(
            {
                "lock_name": "project:dead-proj",
                "pid": 9999999,
                "mode": "EX",
                "operation": "crashed",
                "acquired_at": "2026-01-01T00:00:00Z",
            }
        ),
        encoding="utf-8",
    )
    statuses = lm.inspect_locks()
    assert any(s.lock_name == "project:dead-proj" and s.is_stale for s in statuses)
    cleared = lm.recover_stale_locks()
    assert "project:dead-proj" in cleared
    assert not stale_meta_path.exists()


@pytest.mark.skipif(shutil.which("uv") is None, reason="uv not installed")
def test_uv_resolver_integration(
    tmp_path: Path,
    monkeypatch: pytest.MonkeyPatch,
    config: PyShareConfig,
    wheelhouse: Path,
    build_wheel,
) -> None:
    monkeypatch.chdir(tmp_path)
    build_wheel("uv-leaf", "1.2.0")
    build_wheel("uv-root", "0.9.0", requires_dist=["uv-leaf>=1.0"])

    mgr = ProjectManager(config)
    proj = mgr.create_project("uv-proj")
    res = mgr.install(
        proj,
        ["uv-root==0.9.0"],
        find_links=[str(wheelhouse)],
        no_index=True,
        resolver="uv",
    )
    assert res.total_packages == 2
    assert check_integrity(config, mgr.db).ok
