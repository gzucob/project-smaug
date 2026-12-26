"""Verify version discovery, ordered recalculation, and database protection."""

import hashlib
import json
from pathlib import Path
from unittest.mock import AsyncMock, MagicMock, Mock

import httpx
import pytest

from smaug.analysis.infrastructure import software_recalculation as calculations
from smaug.shared.infrastructure import runtime_upgrade, software_status
from smaug.shared.runtime_release import Runtime
from tests.test_runtime_upgrade import runtime


def changed(schema: str = "001") -> Runtime:
    candidate = runtime("b", schema)
    data = json.loads(candidate.manifest)
    contract = data.pop("snapshot")
    contract.update(
        calculation_contract="v3",
        transitions=[
            {"previous": "v1", "target": "v2", "indicators": ["roe"]},
            {"previous": "v2", "target": "v3", "indicators": ["roe", "pe"]},
        ],
    )
    data["software"] = contract
    return Runtime(manifest=json.dumps(data), compose=candidate.compose)


async def test_skipped_contracts_run_once_in_order(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    contract = changed().metadata.software
    monkeypatch.setattr(calculations, "TRANSITIONS", contract.transitions)
    monkeypatch.setattr(calculations, "CALCULATION_CONTRACT_VERSION", "v3")
    with pytest.raises(ValueError, match="Missing"):
        calculations.required_indicators(contract, "v1")
    calls = []

    async def roe(session: object) -> None:
        calls.append("roe")

    async def pe(session: object) -> None:
        calls.append("pe")

    monkeypatch.setattr(calculations, "HANDLERS", {"roe": roe, "pe": pe})
    sessions = MagicMock()
    session = AsyncMock()
    sessions.begin.return_value.__aenter__.return_value = session
    await calculations.recalculate(sessions, contract, "v1")
    assert calls == ["roe", "pe"]
    session.execute.assert_awaited_once()


def test_discovery_skips_incompatible_and_prerelease(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    candidates = [runtime("c", day=22, major=18), runtime("b", day=21)]
    assets = {}
    releases = []
    for item in candidates:
        data = item.model_dump_json().encode()
        tag = item.metadata.version
        assets["/" + tag] = data
        releases.append(
            {
                "tag_name": tag,
                "draft": False,
                "prerelease": False,
                "assets": [
                    {
                        "name": "smaug-runtime.json",
                        "size": len(data),
                        "digest": "sha256:" + hashlib.sha256(data).hexdigest(),
                        "browser_download_url": "https://github.com/" + tag,
                    }
                ],
            }
        )

    def reply(request: httpx.Request) -> httpx.Response:
        if request.url.path.endswith("/releases"):
            return httpx.Response(
                200, json=[{"draft": False, "prerelease": True}, *releases]
            )
        if "/compare/" in request.url.path:
            return httpx.Response(200, json={"status": "ahead"})
        return httpx.Response(200, content=assets[request.url.path])

    client = httpx.Client
    monkeypatch.setattr(
        httpx, "Client", lambda **kwargs: client(transport=httpx.MockTransport(reply))
    )
    assert runtime_upgrade.published(runtime()) == candidates[1]


def test_notice_waits_for_activation_before_checking_releases(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    path = tmp_path / "runtime.json"
    target = runtime("b")
    discover = Mock(return_value=target)
    monkeypatch.setattr(software_status, "published", discover)
    software_status.record_runtime(runtime(), path)
    commit = target.metadata.commit
    status = software_status.software_status(path, running_commit=commit)
    assert status.pending
    assert status.installed is None
    assert status.available is None
    discover.assert_not_called()

    software_status.record_runtime(target, path)
    status = software_status.software_status(path, running_commit=commit)
    assert status.installed == target.metadata.version
    assert not status.pending
    assert status.available is None
    discover.assert_called_once_with(target)


def test_notice_retries_unavailable_service(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    path = tmp_path / "runtime.json"
    assert software_status.software_status(path).installed is None
    software_status.record_runtime(runtime(), path)
    monkeypatch.setattr(
        software_status, "published", Mock(side_effect=httpx.ConnectError("offline"))
    )
    assert software_status.software_status(path).pending
    monkeypatch.setattr(software_status, "published", lambda _: runtime("b"))
    assert (
        software_status.software_status(path).available == runtime("b").metadata.version
    )
