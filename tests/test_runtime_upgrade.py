"""Exercise runtime transitions without changing a developer installation."""

import hashlib
import json
from contextlib import nullcontext
from pathlib import Path
from unittest.mock import AsyncMock, MagicMock, Mock
from uuid import uuid4

import httpx
import pytest

from smaug.entrypoints import runtime_upgrade as launcher
from smaug.shared import installation_state
from smaug.shared.infrastructure import runtime_upgrade as upgrades
from smaug.shared.installation_state import (
    InstallationError,
    InstallationState,
    ReleaseBinding,
    load_state,
)
from smaug.shared.runtime_release import Runtime, RuntimeSettings


def runtime(
    letter: str = "a", schema: str = "001", day: int = 20, major: int = 17
) -> Runtime:
    images = {
        name: name + "@sha256:" + letter * 64
        for name in ("backend", "frontend", "mongo", "postgres")
    }
    compose = "".join(f"image: {pin}\n" for pin in images.values())
    compose += "refresh: ${AUTO_PRICE_REFRESH:-true}\nport: ${API_PORT:-8000}\n"
    manifest = {
        "version": f"2026.12.{day}-{letter * 12}",
        "commit": letter * 40,
        "schema": schema,
        "images": images,
        "files": {"compose.yaml": hashlib.sha256(compose.encode()).hexdigest()},
        "snapshot": {
            "postgres_major": major,
            "mongo_major": 8,
            "postgres_image": images["postgres"],
            "mongo_image": images["mongo"],
            "source_parser": "v1",
            "calculation_contract": "v1",
            "code_sha256": "1" * 64,
        },
    }
    return Runtime(manifest=json.dumps(manifest), compose=compose)


def test_rejects_changed_files_downgrades_and_incompatible_databases() -> None:
    current = runtime()
    with pytest.raises(ValueError, match="checksum"):
        Runtime(manifest=current.manifest, compose="changed")
    with pytest.raises(ValueError, match="Unpinned"):
        Runtime(
            manifest=current.manifest.replace("backend@sha256:", "backend:"),
            compose=current.compose,
        )
    with pytest.raises(ValueError, match="downgrade"):
        current.check_successor(runtime("b", day=19))
    with pytest.raises(ValueError, match="identity"):
        current.check_successor(runtime(schema="002"))
    with pytest.raises(ValueError, match="postgres_major"):
        current.check_successor(runtime("b", major=18))


def test_published_downloads_only_runtime_and_checks_ancestry(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    candidate = runtime("b")
    data = candidate.model_dump_json().encode()
    asset = {
        "name": "smaug-runtime.json",
        "size": len(data),
        "digest": "sha256:" + hashlib.sha256(data).hexdigest(),
        "browser_download_url": "https://github.com/runtime",
    }
    comparison = {"status": "ahead"}

    def reply(request: httpx.Request) -> httpx.Response:
        if request.url.path.endswith("/releases"):
            return httpx.Response(
                200,
                json=[
                    {
                        "tag_name": candidate.metadata.version,
                        "assets": [asset],
                        "draft": False,
                        "prerelease": False,
                    }
                ],
            )
        if "/compare/" in request.url.path:
            return httpx.Response(200, json=comparison)
        assert request.url.path == "/runtime"
        return httpx.Response(200, content=data)

    client = httpx.Client
    monkeypatch.setattr(
        httpx, "Client", lambda **kwargs: client(transport=httpx.MockTransport(reply))
    )
    assert upgrades.published(runtime()) == candidate
    comparison["status"] = "behind"
    with pytest.raises(InstallationError, match="descend"):
        upgrades.published(runtime())
    asset["digest"] = "sha256:" + "0" * 64
    with pytest.raises(InstallationError, match="checksum"):
        upgrades.published(runtime())


@pytest.fixture
def upgrade(tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> upgrades.Upgrade:
    package = runtime()
    state = InstallationState(
        phase="ready",
        installation_id=uuid4(),
        postgres_identity="1:2",
        release=ReleaseBinding(
            release=package.metadata.version, manifest_digest=package.digest
        ),
        settings=RuntimeSettings(
            api_port=8123, web_port=3000, interval=600, refresh=True
        ),
    )
    pg = Mock(path=tmp_path / "upgrade.sql")
    pg.backup.return_value = "f" * 64
    monkeypatch.setattr(installation_state, "fsync_directory", lambda _: None)
    monkeypatch.setattr(upgrades, "installation_source_lock", lambda _: nullcontext())
    monkeypatch.setattr(upgrades.Upgrade, "owners", lambda _: None)
    monkeypatch.setattr(upgrades, "published", lambda _: runtime("b", "002"))
    return upgrades.Upgrade(tmp_path, tmp_path, state, package, pg, "", Mock())


def test_activation_waits_for_probes_and_preserves_settings(
    upgrade: upgrades.Upgrade,
) -> None:
    actions = []

    def host(name: str, action: str) -> None:
        actions.append((name, action))
        if action == "probe":
            assert "refresh: false" in (upgrade.output / "trial.yaml").read_text()
            state = load_state(upgrade.root)
            assert state
            assert state.pending
            assert state.active == runtime()
            assert state.pending.phase == "verifying"

    upgrade.host = host
    upgrade.run(True)
    state = load_state(upgrade.root)
    assert state
    assert state.active == runtime("b", "002")
    assert state.previous == runtime()
    assert state.pending is None
    assert actions.index(("candidate", "check")) < actions.index(("active", "stop"))
    assert actions[-1] == ("active", "probe")
    assert not (upgrade.output / "trial.yaml").exists()
    assert "port: 8123" in (upgrade.output / "active.yaml").read_text()
    assert "refresh: true" in (upgrade.output / "active.yaml").read_text()


@pytest.mark.parametrize("step", ["check", "migrate", "probe"])
def test_failed_update_never_activates_candidate(
    upgrade: upgrades.Upgrade, step: str
) -> None:
    actions = []

    def host(name: str, action: str) -> None:
        actions.append((name, action))
        if action == step and name != "active":
            raise InstallationError("failed")

    upgrade.host = host
    with pytest.raises(InstallationError, match="failed"):
        upgrade.run(True)
    if step == "check":
        assert ("active", "stop") not in actions
        assert load_state(upgrade.root) is None
    else:
        state = load_state(upgrade.root)
        assert state
        assert state.pending is None
        assert state.active == runtime()
        assert actions[-1] == ("active", "probe")
        assert isinstance(upgrade.pg, Mock)
        upgrade.pg.recover.assert_called_once_with("f" * 64)


def test_interrupted_migration_retries_original_backup_offline(
    upgrade: upgrades.Upgrade, monkeypatch: pytest.MonkeyPatch
) -> None:
    def interrupt(name: str, action: str) -> None:
        if action == "migrate":
            raise KeyboardInterrupt

    upgrade.host = interrupt
    with pytest.raises(KeyboardInterrupt):
        upgrade.run(True)
    state = load_state(upgrade.root)
    assert state
    assert state.pending
    assert state.pending.phase == "migrating"
    monkeypatch.setattr(
        upgrades, "published", lambda _: pytest.fail("offline recovery")
    )
    assert isinstance(upgrade.pg, Mock)
    upgrade.pg.recover.side_effect = [InstallationError("restore"), None]
    for attempt in range(2):
        retry = upgrades.Upgrade(
            upgrade.root, upgrade.output, state, runtime(), upgrade.pg, "", Mock()
        )
        if not attempt:
            with pytest.raises(InstallationError, match="restore"):
                retry.run(True)
            state = load_state(upgrade.root)
            assert state
            assert state.pending
            assert state.pending.phase == "recovery_required"
        else:
            retry.run(True)
            assert retry.state.pending is None
    upgrade.pg.backup.assert_called_once_with("001")
    assert upgrade.pg.recover.call_count == 2


def test_same_version_skips_migration_and_backup(
    upgrade: upgrades.Upgrade, monkeypatch: pytest.MonkeyPatch
) -> None:
    monkeypatch.setattr(upgrades, "published", lambda current: current)
    upgrade.run(True)
    assert isinstance(upgrade.pg, Mock)
    upgrade.pg.backup.assert_not_called()
    assert isinstance(upgrade.host, Mock)
    assert all(call.args[0] == "active" for call in upgrade.host.call_args_list)


@pytest.mark.parametrize("schema", ["001", "003"])
def test_calculation_upgrade_protects_database_and_runs_after_schema(
    upgrade: upgrades.Upgrade,
    monkeypatch: pytest.MonkeyPatch,
    schema: str,
) -> None:
    from tests.test_software_updates import changed

    candidate = changed(schema)
    monkeypatch.setattr(upgrades, "published", lambda _: candidate)
    actions: list[str] = []
    upgrade.host = lambda name, action: actions.append(action)
    upgrade.run(True, confirm=lambda version: version == candidate.metadata.version)
    assert isinstance(upgrade.pg, Mock)
    upgrade.pg.backup.assert_called_once_with("001")
    assert actions.index("recalculate") < actions.index("probe")
    if schema == "003":
        assert actions.index("migrate") < actions.index("recalculate")
    else:
        assert "migrate" not in actions


def test_first_use_defers_recalculation_until_mirror_is_ready(
    upgrade: upgrades.Upgrade, monkeypatch: pytest.MonkeyPatch
) -> None:
    from tests.test_software_updates import changed

    monkeypatch.setattr(upgrades, "published", lambda _: changed())
    assert isinstance(upgrade.pg, Mock)
    upgrade.pg.mirror_ready.return_value = False
    upgrade.run(False, first_use=True)
    assert upgrade.state.active == runtime()
    upgrade.pg.backup.assert_not_called()


def test_candidate_checks_backend_code_and_alembic_path(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    candidate = runtime("b", "002")
    digest = tmp_path / "digest"
    digest.write_text(candidate.metadata.software.code_sha256)
    (tmp_path / "candidate.json").write_text(candidate.model_dump_json())
    (tmp_path / "previous-schema").write_text("001")
    (tmp_path / "previous-calculation").write_text("v1")
    monkeypatch.setattr(launcher, "required_indicators", Mock(return_value=()))
    scripts = MagicMock()
    scripts.get_current_head.return_value = "002"
    monkeypatch.setattr(launcher.ScriptDirectory, "from_config", lambda _: scripts)
    launcher.check_image(tmp_path, digest)
    scripts.iterate_revisions.assert_called_once_with("002", "001")
    digest.write_text("2" * 64)
    with pytest.raises(InstallationError, match="Backend image"):
        launcher.check_image(tmp_path, digest)


async def test_mcp_probe_requires_persisted_analysis(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    client = MagicMock()
    call = AsyncMock()
    client.__aenter__.return_value.call_tool = call
    monkeypatch.setattr(launcher, "Client", lambda *args, **kwargs: client)
    call.return_value = Mock(
        is_error=False, structured_content={"items": [{"ticker": "PETR4"}]}
    )
    await launcher.probe_mcp()
    call.assert_awaited_once_with("list_analysis_summaries", {"limit": 1})
    call.return_value = Mock(is_error=False, structured_content={"items": []})
    with pytest.raises(InstallationError, match="MCP"):
        await launcher.probe_mcp()


def test_relocated_installation_uses_saved_runtime_without_network(
    upgrade: upgrades.Upgrade, monkeypatch: pytest.MonkeyPatch
) -> None:
    upgrade.run(True)
    moved = upgrade.root / "moved"
    moved.mkdir()
    monkeypatch.setattr(upgrades, "published", lambda _: pytest.fail("offline restart"))
    host = Mock()
    reopened = upgrades.Upgrade(
        upgrade.root, moved, upgrade.state, runtime(), upgrade.pg, "", host
    )
    reopened.run(False)
    assert reopened.active == runtime("b", "002")
    assert "port: 8123" in (moved / "active.yaml").read_text()
    host.assert_called_with("active", "probe")


def test_cancel_before_service_or_database_changes(upgrade: upgrades.Upgrade) -> None:
    confirm = Mock(return_value=False)
    upgrade.run(True, confirm=confirm)
    confirm.assert_called_once_with(runtime("b").metadata.version)
    assert isinstance(upgrade.host, Mock)
    upgrade.host.assert_not_called()
    assert isinstance(upgrade.pg, Mock)
    upgrade.pg.backup.assert_not_called()


def test_first_use_falls_back_only_on_network_failure(
    upgrade: upgrades.Upgrade, monkeypatch: pytest.MonkeyPatch
) -> None:
    monkeypatch.setattr(
        upgrades, "published", Mock(side_effect=httpx.ConnectError("offline"))
    )
    upgrade.run(False, first_use=True)
    assert upgrade.state.active == runtime()
    monkeypatch.setattr(
        upgrades, "published", Mock(side_effect=InstallationError("digest"))
    )
    with pytest.raises(InstallationError, match="digest"):
        upgrade.run(False, first_use=True)


def test_software_build_without_installer_payloads(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    from scripts.installer import build_software

    monkeypatch.setattr(build_software, "validate_image", lambda _: None)
    current = runtime()
    images = current.metadata.images
    path = build_software.build_software(
        tmp_path,
        current.metadata.version,
        current.metadata.commit,
        images["backend"],
        images["frontend"],
    )
    asset = Runtime.model_validate_json(path.read_bytes())
    assert set(asset.metadata.files) == {"compose.yaml"}
    assert "snapshot" not in json.loads(asset.manifest)
    assert asset.metadata.software.code_sha256 == build_software.code_digest()
    assert list(tmp_path.iterdir()) == [path]


@pytest.mark.parametrize("line", ["ok", "ok\r", "\ufeffok\r"])
def test_launcher_replies_survive_the_console_encoding(
    monkeypatch: pytest.MonkeyPatch, line: str
) -> None:
    monkeypatch.setattr("builtins.input", lambda: line)
    assert launcher.read_reply() == "ok"
