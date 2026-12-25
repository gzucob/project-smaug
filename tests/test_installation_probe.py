"""The temporary installation CLI guards the package and checks product reads."""

import sys
from pathlib import Path

import httpx
import pytest
from typer.testing import CliRunner

from smaug.entrypoints import prepare_installation as commands
from smaug.entrypoints.cli import app
from smaug.shared.config import Settings


@pytest.mark.skipif(sys.platform != "linux", reason="Installation uses Linux flock")
def test_invalid_package_cannot_reserve_or_start_a_restore(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    monkeypatch.setattr(commands, "INSTALLATION_ROOT", tmp_path)
    monkeypatch.setattr(commands, "PACKAGE_ROOT", tmp_path)
    monkeypatch.setattr(
        commands, "get_settings", lambda: Settings(runtime_context="installation")
    )
    (tmp_path / "release-manifest.json").write_text(
        '{"version":"2026.12.24-123456789abc"}'
    )
    runner = CliRunner()
    reserve = runner.invoke(app, ["installation-status", "--reserve"])
    assert reserve.exit_code == 1
    assert "Invalid release" in reserve.output
    assert not (tmp_path / "state.json").exists()
    prepare = runner.invoke(app, ["prepare-installation"])
    assert prepare.exit_code == 1
    assert "no reservation" in prepare.output


@pytest.mark.parametrize(
    ("data", "rows", "exit_code"),
    [
        ("empty", [], 1),
        ("prepared", [], 1),
        ("prepared", [{"ticker": "PETR4"}], 1),
        ("prepared", [{"ticker": "PETR4", "reference_date": "2026-09-30"}], 0),
    ],
)
def test_probe_requires_a_populated_summary(
    monkeypatch: pytest.MonkeyPatch,
    data: str,
    rows: list[dict[str, str]],
    exit_code: int,
) -> None:
    paths: list[str] = []

    def respond(client: httpx.HTTPTransport, request: httpx.Request) -> httpx.Response:
        paths.append(request.url.path)
        payload = {"ready": True, "data": data} if len(paths) == 1 else rows
        return httpx.Response(200, json=payload, request=request)

    monkeypatch.setattr(httpx.HTTPTransport, "handle_request", respond)
    result = CliRunner().invoke(app, ["check-installation"])
    assert result.exit_code == exit_code, result.exception
    assert paths == (["/ready"] if data == "empty" else ["/ready", "/analysis/summary"])
