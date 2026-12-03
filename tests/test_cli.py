"""End-to-end CLI tests covering every primary PyShare command."""

from __future__ import annotations

import json
from pathlib import Path

import pytest

from pyshare.cli import main


def test_cli_full_workflow(
    tmp_path: Path,
    monkeypatch: pytest.MonkeyPatch,
    pyshare_home: Path,
    wheelhouse: Path,
    build_wheel,
    capsys: pytest.CaptureFixture[str],
) -> None:
    monkeypatch.chdir(tmp_path)
    build_wheel("req-cli", "2.32.4")
    build_wheel("flask-cli", "3.1.0", requires_dist=["req-cli==2.32.4"])

    assert main(["create", "my-app"]) == 0
    app_dir = tmp_path / "my-app"
    assert (app_dir / "pyshare.json").is_file()

    monkeypatch.chdir(app_dir)
    assert main(["install", "flask-cli==3.1.0", "-f", str(wheelhouse), "--no-index"]) == 0

    capsys.readouterr()
    assert main(["list", "--json"]) == 0
    list_out = json.loads(capsys.readouterr().out)
    assert list_out["project"] == "my-app"
    assert {p["name"] for p in list_out["packages"]} == {"flask-cli", "req-cli"}

    assert main(["store", "--json"]) == 0
    store_out = json.loads(capsys.readouterr().out)
    assert len(store_out) == 2

    assert main(["stats", "--json"]) == 0
    stats_out = json.loads(capsys.readouterr().out)
    assert stats_out["projects"] == 1
    assert stats_out["store_packages"] == 2

    assert main(["projects", "--json"]) == 0
    projs_out = json.loads(capsys.readouterr().out)
    assert [p["name"] for p in projs_out] == ["my-app"]

    assert main(["check"]) == 0
    assert main(["env"]) == 0
    assert main(["run", "--", "python", "-c", "import flask_cli, req_cli; print('ok')"]) == 0

    assert main(["remove", "my-app"]) == 0
    capsys.readouterr()
    assert main(["gc", "--json"]) == 0
    gc_out = json.loads(capsys.readouterr().out)
    assert len(gc_out["removed_packages"]) == 2
