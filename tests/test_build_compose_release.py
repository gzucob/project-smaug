"""The Compose candidate binds its contents to a certified snapshot."""

import base64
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
from scripts.installer import release_snapshot

from smaug.shared.runtime_release import CalculationStep, Runtime
from tests.test_distribution_snapshot import make_snapshot
from tests.test_distribution_snapshot import snapshot as snapshot_tools

VERSION = "2026.12.24-aaaaaaaaaaaa"
COMMIT = "a" * 40
SNAPSHOT_TAG = "2026.12.20-dddddddddddd"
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
        "postgres_major": 17,
        "source_parser": "v1",
        "calculation_contract": "v2",
        "code_sha256": "e" * 64,
    }
    monkeypatch.setattr(release, "snapshot_contract", lambda _, **kwargs: contract)
    step = CalculationStep(previous="v1", target="v2", indicators=("all",))
    monkeypatch.setattr(release, "TRANSITIONS", (step,))
    assets = tmp_path / "assets"
    shutil.copytree(release.ASSETS, assets)
    (assets / "unexpected.txt").write_text("not part of the package")
    monkeypatch.setattr(release, "ASSETS", assets)
    inspected = []
    monkeypatch.setattr(release, "validate_image", inspected.append)
    archive = release.build_package(
        snapshot, tmp_path / "out", VERSION, COMMIT, BACKEND, FRONTEND, SNAPSHOT_TAG
    )
    assert len(inspected) == 4
    assert archive.with_name(archive.name + ".sha256").read_text().split()[
        0
    ] == release.sha256(archive)
    with zipfile.ZipFile(archive) as zipped:
        folder = f"smaug-compose-{VERSION}/"
        app = folder + "app/"
        launchers = {
            "install-windows.bat",
            "install-macos.command",
            "install-linux.sh",
            "update-windows.bat",
            "update-macos.command",
            "update-linux.sh",
        }
        assert {n for n in zipped.namelist() if not n.startswith(app)} == {
            folder + name for name in launchers | {"LICENSE"}
        }
        names = {n.removeprefix(app) for n in zipped.namelist() if n.startswith(app)}
        assert {
            "postgres.dump",
            "snapshot-manifest.json",
            "release-manifest.json",
            "compose.yaml",
            "SHA256SUMS",
        } <= names
        assert "mongo.archive.xz" not in names
        assert "schema.txt" not in names
        assert "unexpected.txt" not in names
        assert (
            json.loads(zipped.read(app + "mongo-seed.json"))["payload"]
            == metadata["payloads"][0]
        )
        assert (
            json.loads(zipped.read(app + "mongo-seed.json"))["release"] == SNAPSHOT_TAG
        )
        manifest = json.loads(zipped.read(app + "release-manifest.json"))
        runtime = json.loads((archive.parent / "smaug-runtime.json").read_bytes())
        assert runtime == {
            "manifest": zipped.read(app + "release-manifest.json").decode(),
            "compose": zipped.read(app + "compose.yaml").decode(),
        }
        assert manifest["snapshot"] == contract
        assert manifest["software"] == {
            **contract,
            "transitions": [{"previous": "v1", "target": "v2", "indicators": ["all"]}],
        }
        # An installation using the earlier contract accepts this ZIP release.
        installed = json.loads(json.dumps(manifest))
        del installed["software"]
        installed["snapshot"]["calculation_contract"] = "v1"
        current, candidate = (
            Runtime(manifest=json.dumps(data), compose=runtime["compose"])
            for data in (installed, manifest)
        )
        assert candidate.metadata.software.affected("v1") == ("all",)
        with pytest.raises(ValueError, match="identity"):
            current.check_successor(candidate)
        assert manifest["files"] == {
            name: hashlib.sha256(zipped.read(app + name)).hexdigest()
            for name in names - {"release-manifest.json", "SHA256SUMS"}
        }
        assert set(zipped.read(app + "SHA256SUMS").decode().splitlines()) == {
            f"{hashlib.sha256(zipped.read(app + name)).hexdigest()}  {name}"
            for name in names - {"SHA256SUMS"}
        }
        for name in (
            app + "run.sh",
            folder + "install-linux.sh",
            folder + "install-macos.command",
        ):
            assert zipped.getinfo(name).external_attr >> 16 & 0o111
            assert b"\r\n" not in zipped.read(name)
        for name in ("install-windows.bat", "update-windows.bat"):
            batch = zipped.read(folder + name)
            assert batch.count(b"\n") == batch.count(b"\r\n") > 0
        assert b"IS DISTINCT FROM 'abcd'" in zipped.read(app + "verify.sql")
        assert b"profiles: [full]" not in zipped.read(app + "compose.yaml")
        assert b"set -- api frontend" in zipped.read(app + "run.sh")
        assert b"--edition" not in zipped.read(app + "run.sh")
        assert b"--edition" not in zipped.read(app + "run.ps1")
        assert BACKEND.encode() in zipped.read(app + "compose.yaml")
        assert b"SMAUG_BACKEND_IMAGE" not in zipped.read(app + "compose.yaml")
    (snapshot / "postgres.dump").write_bytes(b"altered")
    with pytest.raises(ValueError, match="Staged PostgreSQL"):
        release.build_package(
            snapshot,
            tmp_path / "bad-dump",
            VERSION,
            COMMIT,
            BACKEND,
            FRONTEND,
            SNAPSHOT_TAG,
        )
    (snapshot / "manifest.json").write_text("{}", encoding="utf-8")
    with pytest.raises(ValueError, match="Staged snapshot manifest"):
        release.build_package(
            snapshot,
            tmp_path / "bad-manifest",
            VERSION,
            COMMIT,
            BACKEND,
            FRONTEND,
            SNAPSHOT_TAG,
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
    def reject(_: Path, **kwargs: object) -> dict[str, str | int]:
        raise ValueError("incompatible manifest")

    monkeypatch.setattr(release, "snapshot_contract", reject)
    with pytest.raises(ValueError, match="incompatible manifest"):
        release.build_package(
            tmp_path, tmp_path / "out", VERSION, COMMIT, BACKEND, FRONTEND, SNAPSHOT_TAG
        )
    assert not (tmp_path / "out").exists()


def test_corrupt_paired_mongo_is_rejected_by_snapshot_verifier(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    directory = tmp_path / "snapshot"
    directory.mkdir()
    expected = make_snapshot(directory)
    (directory / "mongo.archive.xz").write_bytes(b"wrong archive")

    def verify(path: Path, **kwargs: object) -> dict[str, str | int]:
        snapshot_tools.verify_payloads(path, expected)
        raise AssertionError("Expected verification to fail")

    monkeypatch.setattr(release, "snapshot_contract", verify)
    with pytest.raises(ValueError, match="Payload (size|checksum) mismatch"):
        release.build_package(
            directory,
            tmp_path / "out",
            VERSION,
            COMMIT,
            BACKEND,
            FRONTEND,
            SNAPSHOT_TAG,
        )
    assert not (tmp_path / "out").exists()


def _launcher_fixture(stage: Path) -> None:
    stage.mkdir(parents=True)
    targets = dict.fromkeys(("run.ps1", "run.sh"), stage)
    targets.update(dict.fromkeys(release.LAUNCHER_NAMES, stage.parent))
    for name, target in targets.items():
        # Match the ZIP builder even on a Windows checkout mounted into Linux.
        (target / name).write_bytes(
            (release.ASSETS / name).read_bytes().replace(b"\r\n", b"\n")
        )
    (stage / "postgres.dump").write_text("fixture", encoding="utf-8")
    (stage / "snapshot-manifest.json").write_text("fixture")
    (stage / "SHA256SUMS").write_text(
        "".join(f"{release.sha256(p)}  {p.name}\n" for p in stage.iterdir()),
        encoding="utf-8",
    )


@pytest.mark.skipif(sys.platform != "win32", reason="Windows launcher regression")
@pytest.mark.parametrize("mode", ["install", "update"])
def test_windows_launcher_explains_a_lone_extraction(tmp_path: Path, mode: str) -> None:
    launcher = tmp_path / f"{mode}-windows.bat"
    shutil.copyfile(release.ASSETS / launcher.name, launcher)
    result = subprocess.run(
        ["cmd", "/c", str(launcher)],
        stdin=subprocess.DEVNULL,
        capture_output=True,
        text=True,
    )
    assert result.returncode == 1
    assert "Extract the whole ZIP first" in result.stdout


@pytest.mark.skipif(sys.platform != "win32", reason="Windows launcher regression")
def test_windows_launcher_reserves_and_resumes_safely(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    stage = tmp_path / "Espa\u00e7o de instala\u00e7\u00e3o" / release.APP
    _launcher_fixture(stage)
    commands = tmp_path / "commands.txt"
    docker = tmp_path / "docker.cmd"
    docker.write_text(
        # A healthy daemon may still warn; stderr alone must not stop the launcher.
        '@echo off\r\necho %*>>"%SMAUG_TEST_COMMANDS%"\r\n'
        "echo WARNING: fixture daemon warning 1>&2\r\n"
        'echo %* | findstr /c:"runtime_upgrade update" '
        '/c:"runtime_upgrade install" >nul && goto upgrade\r\n'
        'if "%1 %2"=="volume ls" if defined EXISTING '
        "echo smaug-compose_installation\r\n"
        'if "%1 %2"=="volume ls" if defined EXISTING if not defined ONLY_STATE '
        "echo smaug-compose_mongo-data\r\n"
        'if "%1 %2"=="volume inspect" if defined UNKNOWN exit /b 1\r\n'
        'if "%1 %2"=="volume inspect" if defined ONLY_STATE '
        'echo {"com.docker.compose.project":"smaug-compose",'
        '"com.docker.compose.volume":"installation"}\r\n'
        'if "%1"=="info" if defined STOPPED exit /b 1\r\n'
        'echo %* | findstr /c:"config --images" >nul && echo backend-image\r\n'
        'if "%1"=="run" if defined ONLY_STATE echo %SMAUG_TEST_STATUS%\r\n'
        'if "%1"=="run" if not defined ONLY_STATE if defined EXISTING '
        "echo ready\r\n"
        'if "%1"=="run" if not defined ONLY_STATE if not defined EXISTING '
        "echo reserved\r\n"
        'echo %* | findstr /c:"-T prepare" >nul && echo ready\r\n'
        'echo %* | findstr /c:"up -d --wait api" >nul '
        "&& if defined PORTFAIL exit /b 1\r\n"
        'echo %* | findstr /c:"cli check-installation" >nul '
        "&& if defined PROBEFAIL exit /b 1\r\n"
        "exit /b 0\r\n"
        ":upgrade\r\n"
        "echo candidate validate\r\nset /p response=\r\n"
        'if not "%response%"=="ok" exit /b 1\r\n'
        "echo trial start\r\nset /p response=\r\n"
        'if not "%response%"=="ok" exit /b 1\r\n'
        "echo trial probe\r\nset /p response=\r\n"
        'if not "%response%"=="ok" exit /b 1\r\n'
        "echo done\r\nexit /b 0\r\n",
        encoding="ascii",
    )
    monkeypatch.setenv("PATH", str(tmp_path) + os.pathsep + os.environ["PATH"])
    monkeypatch.setenv("SMAUG_TEST_COMMANDS", str(commands))
    install = ["cmd", "/c", str(stage.parent / "install-windows.bat")]
    for retired in ("backend", "full"):
        assert (
            subprocess.run(
                [*install, retired],
                cwd=stage,
                stdin=subprocess.DEVNULL,
                capture_output=True,
            ).returncode
            != 0
        )
    assert not commands.exists()
    # Stub the browser in the test process without altering the packaged launcher.
    install = [
        "powershell.exe",
        "-NoProfile",
        "-ExecutionPolicy",
        "Bypass",
        "-Command",
        "function global:Start-Process { param($url) }; & ./run.ps1 install",
    ]
    result = subprocess.run(install, cwd=stage, capture_output=True, text=True)
    assert result.returncode == 0, result.stdout + result.stderr
    # cmd.exe echoes the accented path in the console code page.
    calls = commands.read_text(encoding="utf-8", errors="replace")
    assert "installation-status --reserve" in calls
    assert "-T prepare" in calls
    assert "-T cli check-installation" in calls
    assert "api frontend" in calls
    commands.unlink()
    monkeypatch.setenv("STOPPED", "1")
    stopped = subprocess.run(install, cwd=stage, capture_output=True, text=True)
    assert stopped.returncode != 0
    assert "Start Docker" in stopped.stderr
    assert "fixture daemon warning" in stopped.stderr
    assert "up -d" not in commands.read_text()
    monkeypatch.delenv("STOPPED")
    commands.unlink()
    missing_command = (
        "function global:Get-Command { param($Name) if ($Name -eq 'docker') "
        "{ return }; Microsoft.PowerShell.Core\\Get-Command $Name }; "
        "& (Join-Path (Get-Location) 'run.ps1') install"
    )
    encoded_missing = base64.b64encode(missing_command.encode("utf-16le")).decode()
    missing = subprocess.run(
        [
            "powershell.exe",
            "-NoProfile",
            "-ExecutionPolicy",
            "Bypass",
            "-EncodedCommand",
            encoded_missing,
        ],
        cwd=stage,
        capture_output=True,
        text=True,
    )
    assert missing.returncode != 0
    assert "Docker is missing" in missing.stderr
    assert not commands.exists()
    monkeypatch.setenv("EXISTING", "1")
    monkeypatch.setenv("ONLY_STATE", "1")
    monkeypatch.setenv("SMAUG_TEST_STATUS", "reserved")
    resumed = subprocess.run(install, cwd=stage, capture_output=True, text=True)
    assert resumed.returncode == 0, resumed.stdout + resumed.stderr
    assert "installation-status --reserve" in commands.read_text()
    commands.unlink()
    monkeypatch.setenv("SMAUG_TEST_STATUS", "ready")
    assert subprocess.run(install, cwd=stage, capture_output=True).returncode != 0
    assert "up -d" not in commands.read_text()
    commands.unlink()
    monkeypatch.delenv("ONLY_STATE")
    update = ["cmd", "/c", str(stage.parent / "update-windows.bat")]
    (stage / "snapshot-manifest.json").unlink()
    result = subprocess.run(
        update,
        cwd=stage,
        stdin=subprocess.DEVNULL,
        capture_output=True,
        text=True,
    )
    (stage / "snapshot-manifest.json").write_text("fixture")
    assert result.returncode == 0, result.stdout + result.stderr
    calls = commands.read_text()
    assert "runtime_upgrade update" in calls
    assert "pull --policy missing mongo postgres api" in calls
    assert "runtime_upgrade probe" in calls
    assert "api frontend" in calls
    commands.unlink()
    monkeypatch.setenv("PORTFAIL", "1")
    failed = subprocess.run(
        update,
        cwd=stage,
        stdin=subprocess.DEVNULL,
        capture_output=True,
        text=True,
    )
    assert failed.returncode != 0
    assert "Upgrade interrupted" in failed.stderr
    monkeypatch.delenv("PORTFAIL")
    commands.unlink()
    browser = tmp_path / "browser.txt"
    monkeypatch.setenv("SMAUG_TEST_BROWSER", str(browser))
    command = (
        "function global:Start-Process { param($url) "
        "Set-Content -LiteralPath $env:SMAUG_TEST_BROWSER -Value $url }; "
        "& (Join-Path (Get-Location) 'run.ps1') install"
    )
    encoded = base64.b64encode(command.encode("utf-16le")).decode("ascii")
    monkeypatch.setenv("PROBEFAIL", "1")
    failed = subprocess.run(
        [
            "powershell.exe",
            "-NoProfile",
            "-ExecutionPolicy",
            "Bypass",
            "-EncodedCommand",
            encoded,
        ],
        cwd=stage,
        capture_output=True,
        text=True,
    )
    assert failed.returncode != 0
    assert not browser.exists()
    monkeypatch.delenv("PROBEFAIL")
    succeeded = subprocess.run(
        [
            "powershell.exe",
            "-NoProfile",
            "-ExecutionPolicy",
            "Bypass",
            "-EncodedCommand",
            encoded,
        ],
        cwd=stage,
        capture_output=True,
        text=True,
    )
    assert succeeded.returncode == 0, succeeded.stdout + succeeded.stderr
    assert browser.read_text().strip() == "http://localhost:3000"
    commands.unlink()
    monkeypatch.setenv("UNKNOWN", "1")
    assert (
        subprocess.run(
            update, cwd=stage, stdin=subprocess.DEVNULL, capture_output=True
        ).returncode
        != 0
    )
    assert "up -d" not in commands.read_text()
    commands.unlink()
    (stage / "postgres.dump").write_bytes(b"modified")
    assert subprocess.run(install, cwd=stage, capture_output=True).returncode != 0
    assert not commands.exists()


@pytest.mark.skipif(sys.platform == "win32", reason="POSIX launcher regression")
def test_posix_launcher_reserves_and_resumes_safely(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    stage = tmp_path / "Espa\u00e7o de instala\u00e7\u00e3o" / release.APP
    _launcher_fixture(stage)
    commands = tmp_path / "commands"
    docker = tmp_path / "docker"
    docker.write_text(
        "#!/bin/sh\n"
        'echo "$*" >> "$SMAUG_TEST_COMMANDS"\n'
        'case "$*" in\n'
        '  "volume ls"*) if [ -n "${EXISTING:-}" ]; then '
        "echo smaug-compose_installation; "
        '[ -n "${ONLY_STATE:-}" ] || echo smaug-compose_mongo-data; fi;;\n'
        '  "volume inspect"*) [ -z "${UNKNOWN:-}" ] || exit 1;;\n'
        '  *"config --images"*) echo backend-image;;\n'
        '  *"runtime_upgrade update"*|*"runtime_upgrade install"*) '
        'echo "candidate validate"; '
        'read -r reply && [ "$reply" = ok ] || exit 1; '
        'echo "trial probe"; read -r reply && [ "$reply" = ok ] || exit 1; '
        "echo done;;\n"
        "  run*) echo ready;;\n"
        '  *"-T prepare"*) echo ready;;\n'
        "esac\n"
    )
    for name in ("open", "xdg-open"):
        opener = tmp_path / name
        opener.write_text("#!/bin/sh\nexit 0\n")
        opener.chmod(0o755)
    docker.chmod(0o755)
    monkeypatch.setenv("PATH", str(tmp_path) + os.pathsep + os.environ["PATH"])
    monkeypatch.setenv("SMAUG_TEST_COMMANDS", str(commands))
    install = ["sh", str(stage.parent / "install-linux.sh")]
    for retired in ("backend", "full"):
        assert (
            subprocess.run(
                [*install, retired],
                cwd=stage,
                stdin=subprocess.DEVNULL,
                capture_output=True,
            ).returncode
            != 0
        )
    assert not commands.exists()
    result = subprocess.run(install, cwd=stage, capture_output=True, text=True)
    assert result.returncode == 0, result.stdout + result.stderr
    calls = commands.read_text()
    assert "installation-status --reserve" in calls
    assert "-T prepare" in calls
    assert "-T cli check-installation" in calls
    assert "api frontend" in calls
    commands.unlink()
    monkeypatch.setenv("EXISTING", "1")
    update = ["sh", str(stage.parent / "update-linux.sh")]
    (stage / "snapshot-manifest.json").unlink()
    result = subprocess.run(
        update,
        cwd=stage,
        stdin=subprocess.DEVNULL,
        capture_output=True,
        text=True,
    )
    (stage / "snapshot-manifest.json").write_text("fixture")
    assert result.returncode == 0, result.stdout + result.stderr
    calls = commands.read_text()
    assert "runtime_upgrade update" in calls
    assert "pull --policy missing mongo postgres api" in calls
    assert "runtime_upgrade probe" in calls
    assert "api frontend" in calls
    commands.unlink()
    monkeypatch.setenv("UNKNOWN", "1")
    assert (
        subprocess.run(
            update, cwd=stage, stdin=subprocess.DEVNULL, capture_output=True
        ).returncode
        != 0
    )
    assert "up -d" not in commands.read_text()
    commands.unlink()
    (stage / "postgres.dump").write_bytes(b"modified")
    assert subprocess.run(install, cwd=stage, capture_output=True).returncode != 0
    assert not commands.exists()


def test_packaging_reuses_only_a_pinned_manifest(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    manifest = tmp_path / "manifest.json"
    manifest.write_text("{}")
    digest = release.sha256(manifest)
    calls: list[list[str]] = []

    def verify(cmd: list[str], *, cwd: Path, check: bool) -> None:
        assert check
        assert cwd == release.ROOT
        calls.append(cmd[2:])
        manifest.write_text("changed")

    monkeypatch.setattr(subprocess, "run", verify)
    for pin in (None, digest):
        manifest.write_text("{}")
        with pytest.raises(ValueError, match="manifest changed"):
            release_snapshot.snapshot_contract(tmp_path, verified_manifest_sha256=pin)
    assert calls == [
        ["verify", str(tmp_path)],
        ["verify-manifest", str(tmp_path), "--manifest-sha256", digest],
    ]
