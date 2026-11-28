"""Installer checks recognize real payload digests and isolate cleanup by project."""

import hashlib
import io
import json
from pathlib import Path
from zipfile import ZipFile

import pytest
from scripts.installer import installation_regression, verify_desktop, verify_prepared


def test_desktop_verifier_checks_both_release_and_embedded_snapshot_digests(
    tmp_path: Path,
) -> None:
    asset = tmp_path / "smaug-installer.exe"
    dump = b"fixture database"
    snapshot = json.dumps(
        {
            "payloads": [
                {
                    "name": "postgres.dump",
                    "size_bytes": len(dump),
                    "sha256": hashlib.sha256(dump).hexdigest(),
                }
            ]
        }
    ).encode()
    bundle = io.BytesIO()
    with ZipFile(bundle, "w") as archive:
        archive.writestr("snapshot-manifest.json", snapshot)
        archive.writestr(
            "manifest.json",
            json.dumps(
                {
                    "snapshot": {
                        "manifest_sha256": hashlib.sha256(snapshot).hexdigest()
                    },
                }
            ),
        )
        archive.writestr("postgres.dump", dump)
    payload = bundle.getvalue() + b"SMAUG-PREPARED-1"
    asset.write_bytes(payload)
    companion = asset.with_suffix(".exe.sha256")
    companion.write_text(f"{hashlib.sha256(payload).hexdigest()}  {asset.name}\n")

    verify_desktop.verify_checksum(asset)
    verify_desktop.verify_payload(asset)

    asset.write_bytes(payload[:-1] + b"?")
    with pytest.raises(ValueError, match="Checksum mismatch"):
        verify_desktop.verify_checksum(asset)
    with pytest.raises(ValueError, match="Missing prepared payload"):
        verify_desktop.verify_payload(asset)


def test_prepared_verifier_only_cleans_the_disposable_owned_project(
    tmp_path: Path,
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    commands: list[tuple[str, ...]] = []

    def docker(*args: str) -> str:
        commands.append(args)
        if args[1] == "ls":
            assert args[-1] == "label=com.docker.compose.project=smaug-scratch"
            return {
                "container": "owned-container",
                "network": "",
                "volume": "owned-volume",
            }[args[0]]
        return ""

    monkeypatch.setattr(verify_prepared, "docker_output", docker)
    verify_prepared.cleanup(tmp_path)
    assert not commands

    (tmp_path / "pending.json").write_text(
        json.dumps(
            {
                "import": {"config": {"project": "smaug-scratch"}},
            }
        )
    )
    verify_prepared.cleanup(tmp_path)

    assert [args for args in commands if args[1] == "rm"] == [
        ("container", "rm", "-f", "owned-container"),
        ("volume", "rm", "owned-volume"),
    ]


def test_installation_regression_uses_the_installed_frontend_url(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    calls: list[tuple[str, ...]] = []

    def run(*args: str) -> str:
        calls.append(args)
        return ""

    monkeypatch.setattr(installation_regression, "run", run)
    installation_regression.check_frontend_browser(18000, "offline")

    (command,) = calls
    assert command[0] == "node"
    assert Path(command[1]).name == "installed-browser.mjs"
    assert command[2:] == ("http://127.0.0.1:18000", "offline")
