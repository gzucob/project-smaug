"""Installer checks recognize real payload digests and isolate cleanup by project."""

import hashlib
import io
import json
import os
import shutil
import subprocess
import sys
from pathlib import Path
from unittest.mock import patch
from zipfile import ZipFile

import pytest
import yaml
from scripts.installer import installation_regression, verify_desktop, verify_prepared

WORKFLOWS = Path(__file__).resolve().parents[1] / ".github/workflows"


@pytest.mark.skipif(
    sys.platform == "win32" or not shutil.which("jq"),
    reason="The workflow selects the matrix with Bash and jq",
)
@pytest.mark.parametrize(
    ("target", "count"),
    [
        (f"{system}-{arch}", 1)
        for system in ("linux", "macos", "windows")
        for arch in ("amd64", "arm64")
    ]
    + [("all", 6), ("other", 0)],
)
def test_manual_installer_dispatch_uses_only_the_selected_targets(
    tmp_path: Path, target: str, count: int
) -> None:
    dispatch = yaml.load(
        (WORKFLOWS / "test-installers.yml").read_text(encoding="utf-8"),
        Loader=yaml.BaseLoader,
    )
    assert list(dispatch["on"]) == ["workflow_dispatch"]
    assert dispatch["on"]["workflow_dispatch"]["inputs"]["target"]["default"] == (
        "windows-amd64"
    )
    build = dispatch["jobs"]["build"]
    assert build["if"] == "github.ref == 'refs/heads/develop'"
    assert build["uses"] == "./.github/workflows/release-candidate.yml"
    assert build["with"] == {
        "snapshot_run_id": "${{ inputs.snapshot_run_id }}",
        "target": "${{ inputs.target }}",
        "test_only": "true",
    }
    assert "contents: write" not in (WORKFLOWS / "test-installers.yml").read_text(
        encoding="utf-8"
    )
    workflow = yaml.safe_load(
        (WORKFLOWS / "release-candidate.yml").read_text(encoding="utf-8")
    )
    step = workflow["jobs"]["targets"]["steps"][0]["run"]
    output = tmp_path / "output"
    result = subprocess.run(
        ["bash", "-e", "-o", "pipefail", "-c", step],
        env={
            **os.environ,
            "TARGET": target,
            "TEST_ONLY": "true",
            "GITHUB_OUTPUT": str(output),
        },
        capture_output=True,
        text=True,
        check=False,
    )
    if count == 0:
        assert result.returncode != 0
        assert not output.exists()
        return
    assert result.returncode == 0, result.stderr
    outputs = dict(line.split("=", 1) for line in output.read_text().splitlines())
    matrix = json.loads(outputs["matrix"])
    assert outputs["platforms"] == (
        "linux/amd64,linux/arm64"
        if target == "all"
        else f"linux/{target.split('-')[1]}"
    )
    assert len(matrix["include"]) == count
    if count == 1:
        entry = matrix["include"][0]
        system, arch = target.split("-")
        assert entry["target"] == target
        assert entry["system"] == ("darwin" if system == "macos" else system)
        assert entry["arch"] == arch
    else:
        choices = dispatch["on"]["workflow_dispatch"]["inputs"]["target"]["options"]
        assert {entry["target"] for entry in matrix["include"]} == set(choices) - {
            "all"
        }


def test_preview_artifacts_are_disjoint_and_release_names_remain_stable() -> None:
    jobs = yaml.safe_load((WORKFLOWS / "release-candidate.yml").read_text())["jobs"]
    build = jobs["build"]["steps"]
    images = [step for step in build if "platforms" in step.get("with", {})]
    assert {step["id"] for step in images} == {"frontend", "backend"}
    for step in images:
        assert step["with"]["platforms"] == "${{ needs.targets.outputs.platforms }}"
    uploads = {
        step["with"]["name"]: step
        for step in build + jobs["native"]["steps"]
        if step.get("uses") == "actions/upload-artifact@v4"
    }
    for name in (
        "installer-mongo-snapshot",
        "native-${{ matrix.system }}-${{ matrix.arch }}",
    ):
        assert uploads[name]["if"] == "${{ !inputs.test_only }}"
    for edition, prefix in [
        ("backend", "smaug-backend-installer"),
        ("full", "smaug-installer"),
    ]:
        upload = uploads["native-${{ matrix.target }}-" + edition]
        assert upload["if"] == "inputs.test_only"
        assert upload["with"]["path"] == f"dist/installers/{prefix}*"


def test_native_runtimes_and_published_upgrades_have_separate_consumers() -> None:
    jobs = yaml.safe_load((WORKFLOWS / "release-candidate.yml").read_text())["jobs"]
    uploads = {
        step["with"]["name"]: step
        for step in jobs["build"]["steps"]
        if step.get("uses") == "actions/upload-artifact@v4"
    }
    runtime = uploads["native-runtime"]
    assert "if" not in runtime
    assert set(runtime["with"]["path"].splitlines()) == {
        "dist/installers/backend/",
        "dist/installers/full/",
    }
    downloads = {
        step["with"]["name"]
        for step in jobs["native"]["steps"]
        if step.get("uses") == "actions/download-artifact@v4"
    }
    assert downloads == {"native-runtime", "native-snapshot"}
    publication = uploads["installer-runtime"]
    assert publication["if"] == "${{ !inputs.test_only }}"
    paths = publication["with"]["path"].splitlines()
    for edition in ("backend", "full"):
        assert f"dist/installers/{edition}/manifest.json" in paths
        for extension in ("zip", "tar.gz"):
            assert f"dist/installers/smaug-{edition}-*.{extension}*" in paths


def test_native_jobs_receive_only_the_pinned_snapshot_subset() -> None:
    jobs = yaml.safe_load((WORKFLOWS / "release-candidate.yml").read_text())["jobs"]
    build = jobs["build"]
    native = jobs["native"]
    upload = next(
        step
        for step in build["steps"]
        if step.get("with", {}).get("name") == "native-snapshot"
    )
    assert upload["with"]["path"].splitlines() == [
        "${{ runner.temp }}/prepared/manifest.json",
        "${{ runner.temp }}/prepared/postgres.dump",
    ]
    assert (
        native["env"]["MANIFEST_SHA256"] == "${{ needs.build.outputs.manifest_sha256 }}"
    )
    assert any(
        step.get("with", {}).get("name") == "native-snapshot"
        for step in native["steps"]
    )
    for job in (build, native):
        commands = "\n".join(step.get("run", "") for step in job["steps"])
        assert commands.count("gh run download") == int(job is build)
        assert '--manifest-sha256 "$MANIFEST_SHA256"' in commands


@pytest.mark.parametrize(
    ("error", "retry"),
    [
        ("", False),
        ("invalid checksum", False),
        ("Resource temporarily unavailable", True),
    ],
)
def test_disk_image_verification_retries_only_temporary_contention(
    error: str, retry: bool
) -> None:
    image = Path("installer.dmg")
    command = ["hdiutil", "verify", str(image)]
    first = subprocess.CompletedProcess(command, int(bool(error)), stderr=error)
    with (
        patch.object(subprocess, "run", return_value=first) as run,
        patch.object(verify_desktop.time, "sleep") as sleep,
    ):
        if error and not retry:
            with pytest.raises(subprocess.CalledProcessError):
                verify_desktop.verify_disk_image(image)
        else:
            verify_desktop.verify_disk_image(image)
        assert run.call_count == 1 + int(retry)
        if retry:
            sleep.assert_called_once_with(3)
            run.assert_called_with(command, check=True)
        else:
            sleep.assert_not_called()


def test_persistent_disk_image_contention_still_fails() -> None:
    image = Path("installer.dmg")
    command = ["hdiutil", "verify", str(image)]
    busy = subprocess.CompletedProcess(
        command, 1, stderr="Resource temporarily unavailable"
    )
    with (
        patch.object(
            subprocess,
            "run",
            side_effect=[busy, subprocess.CalledProcessError(1, command)],
        ) as run,
        patch.object(verify_desktop.time, "sleep"),
        pytest.raises(subprocess.CalledProcessError),
    ):
        verify_desktop.verify_disk_image(image)
    assert run.call_count == 2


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


def test_linux_verifier_checks_both_launchers_and_rejects_foreign_architecture(
    tmp_path: Path,
) -> None:
    def write_launcher(prefix: str, machine: int) -> None:
        launcher = tmp_path / f"{prefix}-linux-arm64"
        elf = b"\x7fELF\x02\x01" + bytes(12) + machine.to_bytes(2, "little")
        launcher.write_bytes(elf)
        checksum = hashlib.sha256(elf).hexdigest()
        launcher.with_suffix(".sha256").write_text(f"{checksum}  {launcher.name}\n")

    for prefix in ("smaug-installer", "smaug-backend-installer"):
        write_launcher(prefix, 183)
    verify_desktop.verify_linux(tmp_path, ("arm64",), prepared=False)
    write_launcher("smaug-backend-installer", 62)
    with pytest.raises(ValueError, match="Wrong Linux architecture"):
        verify_desktop.verify_linux(tmp_path, ("arm64",), prepared=False)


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


@pytest.mark.skipif(sys.platform == "win32", reason="CI regressions run on Linux")
@pytest.mark.parametrize(
    ("machine", "packages", "arch", "desktop"),
    [
        ("x86_64", "true", "amd64", True),
        ("aarch64", "true", "arm64", False),
        ("x86_64", "false", "amd64", False),
    ],
)
def test_ci_packages_only_the_runners_consumers(
    tmp_path: Path, machine: str, packages: str, arch: str, desktop: bool
) -> None:
    script = WORKFLOWS.parents[1] / "scripts/installer/ci-regression.sh"
    summary = tmp_path / "summary"
    docker_log = tmp_path / "docker"
    result = subprocess.run(
        ["bash"],
        input="""
docker() {
    echo "$*" >> "$DOCKER_LOG"
    [[ "$1 $2" != 'container inspect' ]]
}
uv() { echo "invocation $*"; }
uname() { echo "$MACHINE"; }
"""
        + script.read_text(),
        env={
            **os.environ,
            "GITHUB_SHA": "a" * 40,
            "MACHINE": machine,
            "DOCKER_LOG": str(docker_log),
            "GITHUB_STEP_SUMMARY": str(summary),
            "SMAUG_TEST_PACKAGES": packages,
        },
        capture_output=True,
        text=True,
        check=True,
    )
    calls = [
        line for line in result.stdout.splitlines() if line.startswith("invocation")
    ]
    steps = yaml.safe_load((WORKFLOWS / "ci.yml").read_text())["jobs"]["installer"][
        "steps"
    ]
    image = next(
        step["with"]
        for step in steps
        if step.get("with", {}).get("context") == "frontend"
    )
    assert image["load"]
    assert not image.get("push")
    assert "runner.arch" in image["cache-from"]
    assert image["cache-from"] in image["cache-to"]
    commands = docker_log.read_text().splitlines()
    assert f"push {image['tags']}" in commands
    assert not any(
        cmd.startswith("build ") and image["tags"] in cmd for cmd in commands
    )
    assert all(call.startswith("invocation run --no-sync ") for call in calls)
    assert calls[0].endswith(
        f"--test-runtime --runtime-only --system linux --arch {arch}"
    )
    assert "installation_regression.py" in calls[-1]
    targets = [line.split("--native-only ")[1] for line in calls[1:-1]]
    expected = [f"--system linux --arch {arch}"] if packages == "true" else []
    if desktop:
        expected.extend(
            f"--system {system} --arch {target}"
            for system in ("windows", "darwin")
            for target in ("amd64", "arm64")
        )
    assert targets == expected
    assert "Installation regression took" in summary.read_text()
