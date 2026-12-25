"""The Compose candidate binds its contents to a certified snapshot."""

import hashlib
import json
import os
import shutil
import subprocess
import sys
import zipfile
from pathlib import Path

import pytest
from scripts.installer import build_compose_release as release

from tests.test_distribution_snapshot import make_snapshot
from tests.test_distribution_snapshot import snapshot as snapshot_tools

VERSION = "2026.12.24-aaaaaaaaaaaa"
COMMIT = "a" * 40
BACKEND = "registry/backend@sha256:" + "b" * 64
FRONTEND = "registry/frontend@sha256:" + "c" * 64


def test_package_binds_snapshot_and_has_portable_entrypoints(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    snapshot = tmp_path / "snapshot"
    snapshot.mkdir()
    metadata = {
        "payloads": [
            {"name": "mongo.archive.xz", "size_bytes": 123, "sha256": "d" * 64},
            {
                "name": "postgres.dump",
                "size_bytes": 4,
                "sha256": hashlib.sha256(b"dump").hexdigest(),
            },
        ],
        "coverage": dict.fromkeys(release.TABLES, 7),
        "compatibility": {"alembic_revision": "abcd"},
    }
    (snapshot / "manifest.json").write_text(json.dumps(metadata), encoding="utf-8")
    (snapshot / "postgres.dump").write_bytes(b"dump")
    contract = {
        "mongo_image": "mongo@sha256:" + "1" * 64,
        "postgres_image": "postgres@sha256:" + "2" * 64,
        "mongo_major": 8,
        "manifest_sha256": release.sha256(snapshot / "manifest.json"),
        "data_revision": "f" * 64,
    }
    monkeypatch.setattr(release, "snapshot_contract", lambda _: contract)
    assets = tmp_path / "assets"
    shutil.copytree(release.ASSETS, assets)
    (assets / "unexpected.txt").write_text("not part of the package")
    monkeypatch.setattr(release, "ASSETS", assets)
    inspected = []
    monkeypatch.setattr(release, "validate_image", inspected.append)
    archive = release.build_package(
        snapshot, tmp_path / "out", VERSION, COMMIT, BACKEND, FRONTEND
    )
    assert len(inspected) == 4
    assert archive.with_name(archive.name + ".sha256").read_text().split()[
        0
    ] == release.sha256(archive)
    with zipfile.ZipFile(archive) as zipped:
        names = set(zipped.namelist())
        assert {
            "install-windows.bat",
            "install-macos.command",
            "install-linux.sh",
            "update-windows.bat",
            "update-macos.command",
            "update-linux.sh",
            "postgres.dump",
            "snapshot-manifest.json",
            "release-manifest.json",
            "compose.yaml",
            "SHA256SUMS",
        } <= names
        assert "mongo.archive.xz" not in names
        assert "unexpected.txt" not in names
        assert "LICENSE" in names
        assert (
            json.loads(zipped.read("mongo-seed.json"))["payload"]
            == metadata["payloads"][0]
        )
        manifest = json.loads(zipped.read("release-manifest.json"))
        assert manifest["snapshot"] == contract
        assert manifest["files"] == {
            name: hashlib.sha256(zipped.read(name)).hexdigest()
            for name in names - {"release-manifest.json", "SHA256SUMS"}
        }
        assert set(zipped.read("SHA256SUMS").decode().splitlines()) == {
            f"{hashlib.sha256(zipped.read(name)).hexdigest()}  {name}"
            for name in names - {"SHA256SUMS"}
        }
        for name in ("run.sh", "install-linux.sh", "install-macos.command"):
            assert zipped.getinfo(name).external_attr >> 16 & 0o111
            assert b"\r\n" not in zipped.read(name)
        assert b"IS DISTINCT FROM 'abcd'" in zipped.read("verify.sql")
        assert b"--profile full" in zipped.read("run.sh")
        assert BACKEND.encode() in zipped.read("compose.yaml")
        assert b"SMAUG_BACKEND_IMAGE" not in zipped.read("compose.yaml")
    (snapshot / "postgres.dump").write_bytes(b"altered")
    with pytest.raises(ValueError, match="Staged PostgreSQL"):
        release.build_package(
            snapshot, tmp_path / "bad-dump", VERSION, COMMIT, BACKEND, FRONTEND
        )
    (snapshot / "manifest.json").write_text("{}", encoding="utf-8")
    with pytest.raises(ValueError, match="Staged snapshot manifest"):
        release.build_package(
            snapshot, tmp_path / "bad-manifest", VERSION, COMMIT, BACKEND, FRONTEND
        )


def test_image_validation_requires_multiarch_index(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    def inspect(*args: object, **kwargs: object) -> subprocess.CompletedProcess[str]:
        del args, kwargs
        return subprocess.CompletedProcess(
            [],
            0,
            json.dumps(
                {
                    "manifests": [
                        {"platform": {"os": "linux", "architecture": "amd64"}},
                        {"platform": {"os": "linux", "architecture": "arm64"}},
                    ]
                }
            ),
        )

    monkeypatch.setattr(subprocess, "run", inspect)
    release.validate_image(BACKEND)
    with pytest.raises(ValueError, match="pinned"):
        release.validate_image("latest")
    monkeypatch.setattr(
        subprocess, "run", lambda *a, **k: subprocess.CompletedProcess([], 0, "{}")
    )
    with pytest.raises(ValueError, match="both Linux"):
        release.validate_image(BACKEND)


def test_snapshot_rejection_precedes_package_creation(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    def reject(_: Path) -> dict[str, str | int]:
        raise ValueError("incompatible manifest")

    monkeypatch.setattr(release, "snapshot_contract", reject)
    with pytest.raises(ValueError, match="incompatible manifest"):
        release.build_package(
            tmp_path, tmp_path / "out", VERSION, COMMIT, BACKEND, FRONTEND
        )
    assert not (tmp_path / "out").exists()


def test_corrupt_paired_mongo_is_rejected_by_snapshot_verifier(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    directory = tmp_path / "snapshot"
    directory.mkdir()
    expected = make_snapshot(directory)
    (directory / "mongo.archive.xz").write_bytes(b"wrong archive")

    def verify(path: Path) -> dict[str, str | int]:
        snapshot_tools.verify_payloads(path, expected)
        raise AssertionError("Expected verification to fail")

    monkeypatch.setattr(release, "snapshot_contract", verify)
    with pytest.raises(ValueError, match="Payload (size|checksum) mismatch"):
        release.build_package(
            directory, tmp_path / "out", VERSION, COMMIT, BACKEND, FRONTEND
        )
    assert not (tmp_path / "out").exists()


@pytest.mark.skipif(sys.platform != "win32", reason="Windows launcher regression")
def test_windows_launcher_with_accented_path_and_backend(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    stage = tmp_path / "Espaço de instalação"
    stage.mkdir()
    for name in ("run.ps1", "install-windows.bat", "update-windows.bat"):
        shutil.copyfile(release.ASSETS / name, stage / name)
    for name in (
        "postgres.dump",
        "verify.sql",
        "mongo-seed.json",
        "schema.txt",
        "compose.yaml",
    ):
        (stage / name).write_text("fixture", encoding="utf-8")
    (stage / "SHA256SUMS").write_text(
        "".join(f"{release.sha256(p)}  {p.name}\n" for p in stage.iterdir()),
        encoding="utf-8",
    )
    commands = tmp_path / "commands.txt"
    docker = tmp_path / "docker.cmd"
    docker.write_text(
        '@echo off\r\necho %*>>"%SMAUG_TEST_COMMANDS%"\r\n'
        'if "%1 %2"=="volume inspect" if defined MISSING exit /b 1\r\n'
        "exit /b 0\r\n",
        encoding="ascii",
    )
    monkeypatch.setenv("PATH", str(tmp_path) + os.pathsep + os.environ["PATH"])
    monkeypatch.setenv("SMAUG_TEST_COMMANDS", str(commands))
    result = subprocess.run(
        ["cmd", "/c", str(stage / "install-windows.bat"), "backend"],
        cwd=stage,
        capture_output=True,
        text=True,
    )
    assert result.returncode == 0, result.stdout + result.stderr
    calls = commands.read_text(encoding="utf-8")
    assert "run --rm --no-deps -T restore" in calls
    assert "run --rm --no-deps -T seed" in calls
    assert "frontend" not in calls
    commands.unlink()
    update = ["cmd", "/c", str(stage / "update-windows.bat"), "full"]
    subprocess.run(update, cwd=stage, check=True, capture_output=True)
    calls = commands.read_text()
    assert "check-schema" in calls
    assert "frontend" in calls
    assert "restore" not in calls
    commands.unlink()
    monkeypatch.setenv("MISSING", "1")
    assert subprocess.run(update, cwd=stage, capture_output=True).returncode != 0
    assert "up -d" not in commands.read_text()
    commands.unlink()
    (stage / "postgres.dump").write_bytes(b"modified")
    assert subprocess.run(update, cwd=stage, capture_output=True).returncode != 0
    assert not commands.exists()


@pytest.mark.skipif(sys.platform == "win32", reason="POSIX launcher regression")
def test_extracted_posix_launchers_install_update_and_reject_corruption(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    source = tmp_path / "snapshot"
    source.mkdir()
    metadata = {
        "payloads": [
            {"name": "mongo.archive.xz", "size_bytes": 1, "sha256": "d" * 64},
            {
                "name": "postgres.dump",
                "size_bytes": 4,
                "sha256": hashlib.sha256(b"dump").hexdigest(),
            },
        ],
        "coverage": dict.fromkeys(release.TABLES, 7),
        "compatibility": {"alembic_revision": "abcd"},
    }
    (source / "manifest.json").write_text(json.dumps(metadata))
    (source / "postgres.dump").write_bytes(b"dump")
    monkeypatch.setattr(
        release,
        "snapshot_contract",
        lambda _: {
            "mongo_image": "mongo@sha256:" + "1" * 64,
            "postgres_image": "postgres@sha256:" + "2" * 64,
            "mongo_major": 8,
            "manifest_sha256": release.sha256(source / "manifest.json"),
        },
    )
    monkeypatch.setattr(release, "validate_image", lambda _: None)
    archive = release.build_package(
        source, tmp_path / "output", VERSION, COMMIT, BACKEND, FRONTEND
    )
    stage = tmp_path / "Espaço de instalação"
    with zipfile.ZipFile(archive) as zipped:
        zipped.extractall(stage)
        for info in zipped.infolist():
            (stage / info.filename).chmod(info.external_attr >> 16 & 0o777)
    commands = tmp_path / "commands"
    docker = tmp_path / "docker"
    docker.write_text(
        '#!/bin/sh\necho "$*" >> "$SMAUG_TEST_COMMANDS"\n'
        '[ "$1 $2" != "volume inspect" ] || [ "${MISSING:-0}" != 1 ]\n'
    )
    docker.chmod(0o755)
    monkeypatch.setenv("PATH", str(tmp_path) + os.pathsep + os.environ["PATH"])
    monkeypatch.setenv("SMAUG_TEST_COMMANDS", str(commands))
    for script in ("install-linux.sh", "install-macos.command"):
        subprocess.run(
            [str(stage / script), "backend"], cwd=stage, check=True, capture_output=True
        )
    calls = commands.read_text()
    assert "run --rm --no-deps -T restore" in calls
    assert "run --rm --no-deps -T seed" in calls
    assert "frontend" not in calls
    commands.unlink()
    for script in ("update-linux.sh", "update-macos.command"):
        subprocess.run(
            [str(stage / script), "full"], cwd=stage, check=True, capture_output=True
        )
    assert "check-schema" in commands.read_text()
    commands.unlink()
    monkeypatch.setenv("MISSING", "1")
    failed = subprocess.run(
        [str(stage / "update-linux.sh")], cwd=stage, capture_output=True
    )
    assert failed.returncode != 0
    assert "up -d" not in commands.read_text()
    commands.unlink()
    (stage / "postgres.dump").write_bytes(b"corrupt")
    failed = subprocess.run(
        [str(stage / "install-linux.sh")], cwd=stage, capture_output=True
    )
    assert failed.returncode != 0
    assert not commands.exists()
