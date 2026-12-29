"""Verify version discovery and calculation contract compatibility."""

import hashlib
import json
from itertools import pairwise
from pathlib import Path
from unittest.mock import Mock

import httpx
import pytest

from smaug.analysis.domain.indicators import (
    CALCULATION_CONTRACT_VERSION,
    PREVIOUS_CALCULATION_CONTRACTS,
    indicator_contracts,
)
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


def test_image_accepts_only_its_declared_contract_path(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    contract = changed().metadata.software
    with pytest.raises(ValueError, match="Unexpected target"):
        calculations.check_contract(contract, "v1")
    monkeypatch.setattr(calculations, "CALCULATION_CONTRACT_VERSION", "v3")
    with pytest.raises(ValueError, match="differ from image"):
        calculations.check_contract(contract, "v1")
    monkeypatch.setattr(calculations, "TRANSITIONS", contract.transitions)
    for previous in ("v1", "v2", "v3"):
        calculations.check_contract(contract, previous)
    with pytest.raises(ValueError, match="calculation_contract"):
        calculations.check_contract(contract, "unknown")


def test_contract_changes_keep_their_history() -> None:
    history = (*PREVIOUS_CALCULATION_CONTRACTS, CALCULATION_CONTRACT_VERSION)
    # Append the new version here. Never replace a released one: installations
    # still using it would stop receiving updates.
    assert history == ("last_traded_price_v1",)
    assert [(s.previous, s.target) for s in calculations.TRANSITIONS] == list(
        pairwise(history)
    )
    # Results saved under earlier versions stay readable until recalculated.
    assert all(indicator_contracts(version) for version in history)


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
