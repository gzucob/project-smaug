"""Exercise the Compose distribution workflow and its Linux regression."""

import os
import subprocess
import sys
from pathlib import Path

import pytest
import yaml
from scripts.installer import installation_regression

WORKFLOWS = Path(__file__).resolve().parents[1] / ".github/workflows"


def test_manual_dispatch_builds_one_compose_package() -> None:
    manual = yaml.safe_load((WORKFLOWS / "test-installers.yml").read_text())
    job = manual["jobs"]["build"]
    assert job["with"]["test_only"] is True
    assert set(job["with"]) == {"snapshot_tag", "test_only"}
    assert job["uses"] == "./.github/workflows/release-candidate.yml"
    workflow = (WORKFLOWS / "release-candidate.yml").read_text()
    assert "linux/amd64,linux/arm64" in workflow
    assert "scripts.installer.build_compose_release" in workflow
    assert "setup-go" not in workflow
    assert "macos-latest" not in workflow
    assert "windows-latest" not in workflow
    assert "gh release create" not in workflow
    stage = (WORKFLOWS.parents[1] / "scripts/quality/stage_release.sh").read_text()
    assert "name: installer-compose" in workflow
    assert "--name installer-compose" in stage
    # GitHub wraps every other artifact in a second ZIP.
    assert "archive: false" in workflow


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
def test_ci_runs_compose_without_native_builds(tmp_path: Path) -> None:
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
python3() { echo "invocation $*"; }

"""
        + script.read_text(),
        env={
            **os.environ,
            "GITHUB_SHA": "a" * 40,
            "DOCKER_LOG": str(docker_log),
            "GITHUB_STEP_SUMMARY": str(summary),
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
    assert image["tags"] == "smaug-frontend:ci"
    assert len(commands) == 1
    assert commands[0].startswith("build ")
    assert "-t smaug-backend:ci" in commands[0]
    assert calls == ["invocation scripts/installer/installation_regression.py"]
    assert "Installation regression took" in summary.read_text()


def test_candidate_reuses_verification_and_installs_anonymously() -> None:
    jobs = yaml.safe_load((WORKFLOWS / "release-candidate.yml").read_text())["jobs"]
    steps = jobs["build"]["steps"]
    by_id = {s["id"]: s for s in steps if "id" in s}
    assert "snapshot/release.py fetch " in by_id["snapshot"]["run"]
    runtime = by_id["runtime"]
    assert (
        runtime["env"]["VERIFIED_MANIFEST"]
        == "${{ steps.snapshot.outputs.manifest_sha256 }}"
    )
    assert '--verified-manifest-sha256 "$VERIFIED_MANIFEST"' in runtime["run"]
    assert '--snapshot-tag "$SNAPSHOT_TAG"' in runtime["run"]
    assert steps.index(by_id["snapshot"]) < steps.index(by_id["backend"])

    verify = jobs["verify"]
    assert "packages" not in verify["permissions"]
    assert "login-action" not in str(verify)
    assert "github.token" not in str(verify)
    assert "secrets." not in str(verify)
    script = verify["steps"][-1]["run"]
    assert "cliPluginsExtraDirs" in script
    assert script.index("export DOCKER_CONFIG") < script.index("pull --policy always")
    assert script.index("pull --policy always") < script.index("sh install-linux.sh")
    assert "pull --policy always mongo postgres api frontend" in script
    assert "EDITION" not in script
    assert "curl -fsS http://localhost:3000/" in script


@pytest.mark.parametrize(
    ("workflow", "job", "builder"),
    [
        ("release-candidate.yml", "build", "scripts.installer.build_compose_release"),
        ("promotion.yml", "software", "scripts.installer.build_software"),
    ],
)
def test_registry_login_ends_before_packaging(
    workflow: str, job: str, builder: str
) -> None:
    steps = yaml.safe_load((WORKFLOWS / workflow).read_text())["jobs"][job]["steps"]
    (login,) = [
        i for i, step in enumerate(steps) if "login-action" in step.get("uses", "")
    ]
    (logout,) = [
        i for i, step in enumerate(steps) if step.get("run") == "docker logout ghcr.io"
    ]
    (package,) = [i for i, step in enumerate(steps) if builder in step.get("run", "")]
    pushes = [
        i
        for i, step in enumerate(steps)
        if step.get("with", {}).get("push") or "--push" in step.get("run", "")
    ]
    assert login < min(pushes)
    assert max(pushes) < logout < package


def test_a_test_run_offers_a_single_download() -> None:
    jobs = yaml.safe_load((WORKFLOWS / "release-candidate.yml").read_text())["jobs"]
    build = jobs["build"]
    uploads = [
        step
        for step in build["steps"]
        if step.get("uses", "").startswith("actions/upload-artifact@")
    ]
    (test_upload,) = [s for s in uploads if s["if"] == "inputs.test_only"]
    assert test_upload["with"]["archive"] is False
    assert test_upload["with"]["path"].endswith(".zip")
    others = [s for s in uploads if s is not test_upload]
    assert [s["if"] for s in others] == ["${{ !inputs.test_only }}"]
    assert build["env"]["DOCKER_BUILD_RECORD_UPLOAD"] == "false"
