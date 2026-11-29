"""Promotion metadata must match the merged tree and approved intent."""

import json
import os
import shutil
import subprocess
import sys
from pathlib import Path

import pytest
import yaml

SCRIPT = Path(__file__).resolve().parents[1] / "scripts/quality/select_promotion.sh"
ROLLBACK = SCRIPT.with_name("restore_release.sh")
INTENT = SCRIPT.with_name("promotion_intent.jq")
MANUAL = SCRIPT.with_name("select_manual_release.sh")
STAGE = SCRIPT.with_name("stage_release.sh")
WORKFLOWS = SCRIPT.parents[2] / ".github/workflows"


@pytest.mark.skipif(
    sys.platform == "win32" or not shutil.which("jq"),
    reason="The release workflow runs in Linux with Bash and jq",
)
@pytest.mark.parametrize(
    ("case", "eligible"),
    [
        ("no-release", True),
        ("branch", False),
        ("side-branch", False),
        ("published-automatically", False),
        ("newer-release", False),
        ("already-published", False),
    ],
)
def test_manual_release_requires_an_unpublished_no_release_merge(
    tmp_path: Path, case: str, eligible: bool
) -> None:
    def git(*args: str) -> str:
        return subprocess.check_output(
            [
                "git",
                "-c",
                "user.name=Test",
                "-c",
                "user.email=test@example.test",
                *args,
            ],
            cwd=tmp_path,
            text=True,
        ).strip()

    git("init", "--initial-branch=main")
    git("commit", "--allow-empty", "-m", "public release")
    previous = git("rev-parse", "HEAD")
    git("switch", "-c", "develop")
    git("commit", "--allow-empty", "-m", "candidate")
    head = git("rev-parse", "HEAD")
    git("switch", "main")
    git("merge", "--no-ff", "-m", "promote", "develop")
    merge = git("rev-parse", "HEAD")
    git("commit", "--allow-empty", "-m", "later main commit")
    main = git("rev-parse", "HEAD")
    repo = "test/project"
    runs_path = "/actions/workflows/release.yml/runs?event=push&branch=main"
    responses = {
        f"/commits/{merge}/pulls": [
            {
                "merged_at": "2026-11-28",
                "merge_commit_sha": merge,
                "base": {"ref": "main"},
                "head": {
                    "ref": "develop",
                    "sha": head,
                    "repo": {"full_name": repo},
                },
            }
        ],
        f"{runs_path}&head_sha={merge}": {
            "workflow_runs": [
                {
                    "head_repository": {"full_name": repo},
                    "head_sha": merge,
                    "head_branch": "main",
                    "event": "push",
                    "path": ".github/workflows/release.yml",
                    "conclusion": "success",
                    "id": 12,
                    "run_attempt": 1,
                }
            ]
        },
        "/actions/runs/12/attempts/1/jobs": {
            "jobs": [
                {
                    "name": "stage",
                    "conclusion": "success",
                    "steps": [
                        {
                            "name": "Match the merge to its approved candidate",
                            "conclusion": "success",
                        },
                        {
                            "name": "Verify and stage approved assets",
                            "conclusion": (
                                "success"
                                if case == "published-automatically"
                                else "skipped"
                            ),
                        },
                    ],
                },
                {"name": "activate", "conclusion": "skipped"},
            ]
        },
        "/releases/latest": {
            "newer-release": main,
            "already-published": merge,
        }.get(case, previous),
    }
    fake = tmp_path / "gh"
    fake.write_text(
        f"#!{sys.executable}\n"
        "import json, os, sys\n"
        "path = sys.argv[2].removeprefix('repos/' + os.environ['GITHUB_REPOSITORY'])\n"
        "value = json.loads(os.environ['RESPONSES'])[path]\n"
        "print(value if isinstance(value, str) else json.dumps(value))\n",
        encoding="utf-8",
    )
    fake.chmod(0o700)
    output = tmp_path / "out"
    result = subprocess.run(
        ["bash", str(MANUAL)],
        cwd=tmp_path,
        check=False,
        env={
            **os.environ,
            "PATH": f"{tmp_path}{os.pathsep}{os.environ['PATH']}",
            "GITHUB_REPOSITORY": repo,
            "GITHUB_REF": f"refs/heads/{'develop' if case == 'branch' else 'main'}",
            "GITHUB_SHA": main,
            "RELEASE_COMMIT": head if case == "side-branch" else merge,
            "GITHUB_OUTPUT": str(output),
            "RESPONSES": json.dumps(responses),
        },
        capture_output=True,
        text=True,
    )
    assert (result.returncode == 0) == eligible, result.stderr
    if eligible:
        assert output.read_text(encoding="utf-8") == f"commit={merge}\n"
    else:
        assert not output.exists()


@pytest.mark.skipif(
    sys.platform == "win32" or not shutil.which("jq"),
    reason="The release workflow runs in Linux with Bash and jq",
)
@pytest.mark.parametrize(
    ("reviewer", "environment", "attempt", "approved"),
    [
        ("gzucob", "main-manual-release", "1", True),
        ("someone-else", "main-manual-release", "1", False),
        ("gzucob", "main-no-release", "1", False),
        ("gzucob", "main-manual-release", "2", False),
        ("", "main-manual-release", "1", False),
    ],
)
def test_manual_release_approval_is_bound_to_owner_environment_and_attempt(
    reviewer: str, environment: str, attempt: str, approved: bool
) -> None:
    workflow = yaml.safe_load((WORKFLOWS / "release.yml").read_text(encoding="utf-8"))
    step = workflow["jobs"]["manual-approval"]["steps"][0]["run"]
    reviews = (
        [
            {
                "state": "approved",
                "user": {"login": reviewer},
                "environments": [{"name": environment}],
            }
        ]
        if reviewer
        else []
    )
    result = subprocess.run(
        ["bash", "-e", "-o", "pipefail", "-c", 'gh() { echo "$REVIEWS"; };\n' + step],
        check=False,
        capture_output=True,
        text=True,
        env={
            **os.environ,
            "REVIEWS": json.dumps(reviews),
            "GITHUB_REPOSITORY": "test/project",
            "GITHUB_RUN_ID": "22",
            "GITHUB_RUN_ATTEMPT": attempt,
        },
    )
    assert (result.returncode == 0) == approved, result.stderr


@pytest.mark.skipif(
    sys.platform == "win32" or not shutil.which("jq"),
    reason="The release workflow runs in Linux with Bash and jq",
)
def test_manual_release_rejects_a_different_snapshot_before_creating_release(
    tmp_path: Path,
) -> None:
    commit = "a" * 40
    candidate = {
        "tested": commit,
        "version": f"2026.11.28-{commit[:12]}",
        "backend": "backend",
        "frontend": "frontend",
        "snapshot_manifest": "b" * 64,
        "data_revision": "c" * 64,
    }
    metadata = tmp_path / "candidate.json"
    metadata.write_text(json.dumps(candidate), encoding="utf-8")
    fake = tmp_path / "gh"
    fake.write_text(
        f"#!{sys.executable}\n"
        "import json, os, sys\n"
        "from pathlib import Path\n"
        "if sys.argv[1] == 'api' and sys.argv[2].endswith('/releases/latest'):\n"
        "    release = {'tag_name': 'previous', 'target_commitish': 'd' * 40}\n"
        "    print(json.dumps(release))\n"
        "elif sys.argv[1] == 'api' and sys.argv[2].endswith('/pages'):\n"
        "    print('https://example.test/site')\n"
        "elif sys.argv[1:3] == ['run', 'download']:\n"
        "    candidate = json.loads(Path(os.environ['CANDIDATE']).read_text())\n"
        "    backend = Path(sys.argv[-1]) / 'backend'\n"
        "    backend.mkdir(parents=True)\n"
        "    manifest = {'commit': candidate['tested'],\n"
        "                'version': candidate['version'],\n"
        "                'images': {'backend': 'backend', 'frontend': 'frontend'},\n"
        "                'snapshot': {'manifest_sha256': 'e' * 64,\n"
        "                             'data_revision': candidate['data_revision']}}\n"
        "    (backend / 'manifest.json').write_text(json.dumps(manifest))\n"
        "    Path('downloaded').touch()\n"
        "else:\n"
        "    Path('unexpected-request').touch()\n"
        "    sys.exit(9)\n",
        encoding="utf-8",
    )
    fake.chmod(0o700)
    fake_git = tmp_path / "git"
    fake_git.write_text(
        '#!/bin/bash\n[[ "$*" == "merge-base --is-ancestor '
        + "d" * 40
        + f' {commit}" ]]\n',
        encoding="utf-8",
    )
    fake_git.chmod(0o700)
    result = subprocess.run(
        ["bash", str(STAGE)],
        cwd=tmp_path,
        check=False,
        env={
            **os.environ,
            "PATH": f"{tmp_path}{os.pathsep}{os.environ['PATH']}",
            "GITHUB_REPOSITORY": "test/project",
            "GITHUB_SHA": "f" * 40,
            "GITHUB_OUTPUT": str(tmp_path / "output"),
            "RUNNER_TEMP": str(tmp_path),
            "RELEASE_COMMIT": commit,
            "VERSION": candidate["version"],
            "CANDIDATE": str(metadata),
            "CANDIDATE_RUN": "12",
        },
        capture_output=True,
        text=True,
    )
    assert result.returncode == 1, result.stderr
    assert (tmp_path / "downloaded").exists()
    assert not (tmp_path / "unexpected-request").exists()


@pytest.mark.skipif(not shutil.which("jq"), reason="The promotion workflow uses jq")
@pytest.mark.parametrize(
    ("no_release", "body", "reason"),
    [
        (False, None, ""),
        (True, "Summary\r\nNo-release reason: update tooling\r\n", "update tooling"),
        (True, None, None),
        (True, "No-release reason:    ", None),
        (True, "No-release reason: \nNo-release reason: valid", None),
        (True, "No-release reason: first\nNo-release reason: second", None),
    ],
)
def test_promotion_requires_one_nonblank_reason(
    no_release: bool, body: str | None, reason: str | None
) -> None:
    result = subprocess.run(
        ["jq", "-ce", "-f", str(INTENT)],
        input=json.dumps(
            {"labels": [{"name": "no-release"}] if no_release else [], "body": body}
        ),
        capture_output=True,
        check=False,
        text=True,
    )
    if reason is None:
        assert result.returncode != 0
        assert "Specify one No-release reason" in result.stderr
        return
    assert result.returncode == 0, result.stderr
    assert json.loads(result.stdout) == {
        "mode": "no-release" if no_release else "release",
        "reason": f"No-release reason: {reason}" if reason else "",
    }


@pytest.mark.skipif(
    sys.platform == "win32" or not shutil.which("jq"),
    reason="The promotion workflow runs in Linux with Bash and jq",
)
@pytest.mark.parametrize(
    ("mode", "mismatch"),
    [
        ("release", None),
        ("no-release", None),
        ("release", "tree"),
        ("release", "attempt"),
        ("no-release", "reason"),
        ("no-release", "superseded"),
    ],
)
def test_publisher_matches_the_approved_candidate(
    tmp_path: Path, mode: str, mismatch: str | None
) -> None:
    def git(*args: str) -> str:
        return subprocess.check_output(
            [
                "git",
                "-C",
                str(tmp_path),
                "-c",
                "user.name=Test",
                "-c",
                "user.email=test@example.test",
                *args,
            ],
            text=True,
        ).strip()

    git("init", "--initial-branch=main")
    git("commit", "--allow-empty", "-m", "base")
    base = git("rev-parse", "HEAD")
    git("switch", "-c", "develop")
    git("commit", "--allow-empty", "-m", "candidate")
    head = git("rev-parse", "HEAD")
    git("switch", "main")
    git("merge", "--no-ff", "-m", "promote", "develop")
    merge = git("rev-parse", "HEAD")
    repo = "test/project"
    reason = (
        "No-release reason: update repository tooling" if mode == "no-release" else ""
    )
    pr = {
        "number": 5,
        "merged_at": "2026-11-26",
        "merge_commit_sha": merge,
        "base": {"ref": "main"},
        "head": {"ref": "develop", "sha": head, "repo": {"full_name": repo}},
        "labels": [{"name": "no-release"}] if reason else [],
        "body": f"Summary\r\n{reason}\r\n",
    }
    candidate = {
        "mode": mode,
        "base": base,
        "head": head,
        "tree": git("rev-parse", "HEAD^{tree}"),
        "tested": merge,
        "version": f"2026.11.26-{merge[:12]}",
        "reason": reason,
        "run": 12,
        "attempt": 1,
        "pr": 5,
    }
    run = {
        "head_repository": {"full_name": repo},
        "head_sha": head,
        "head_branch": "develop",
        "run_number": 3,
        "conclusion": "success",
        "id": 12,
        "run_attempt": 1,
    }
    runs = [run]
    if mismatch == "superseded":
        runs.append({**run, "id": 13, "run_number": 4, "conclusion": "failure"})
    elif mismatch is not None:
        candidate[mismatch] = "bad"
    fake = tmp_path / "gh"
    fake.write_text(
        f"#!{sys.executable}\n"
        "import json, os, sys\n"
        "from pathlib import Path\n"
        "if sys.argv[1] == 'run':\n"
        "    out = Path(sys.argv[sys.argv.index('--dir') + 1]) / 'promotion.json'\n"
        "    out.write_text(os.environ['CANDIDATE'])\n"
        "elif '/commits/' in sys.argv[-1]:\n"
        "    print(os.environ['PR'])\n"
        "else:\n"
        "    print(os.environ['RUN'])\n",
        encoding="utf-8",
    )
    fake.chmod(0o700)
    output = tmp_path / "output"
    result = subprocess.run(
        ["bash", str(SCRIPT)],
        cwd=tmp_path,
        check=False,
        env={
            **os.environ,
            "PATH": f"{tmp_path}{os.pathsep}{os.environ['PATH']}",
            "GITHUB_REPOSITORY": repo,
            "GITHUB_SHA": merge,
            "GITHUB_OUTPUT": str(output),
            "RUNNER_TEMP": str(tmp_path),
            "CANDIDATE": json.dumps(candidate),
            "PR": json.dumps([pr]),
            "RUN": json.dumps({"workflow_runs": runs}),
        },
        capture_output=True,
        text=True,
    )
    if mismatch is not None:
        assert result.returncode != 0
        assert not output.exists()
        return
    assert result.returncode == 0, result.stderr
    fields = dict(
        line.split("=", 1) for line in output.read_text(encoding="utf-8").splitlines()
    )
    assert fields["mode"] == mode
    assert fields["run"] == "12"
    assert fields["attempt"] == "1"
    assert (
        json.loads(Path(fields["candidate"]).read_text(encoding="utf-8")) == candidate
    )
    if mode == "release":
        assert fields["version"] == candidate["version"]
    else:
        assert "version" not in fields


@pytest.mark.skipif(sys.platform == "win32", reason="The release job runs in Bash")
@pytest.mark.parametrize(
    ("latest", "draft", "channel", "edits"),
    [
        ("candidate", "false", "previous", ["previous", "candidate"]),
        ("previous", "true", "previous", []),
        ("newer", "false", "newer", []),
    ],
)
def test_rollback_preserves_the_previous_channel(
    tmp_path: Path, latest: str, draft: str, channel: str, edits: list[str]
) -> None:
    state = tmp_path / "latest"
    state.write_text(latest, encoding="utf-8")
    fake = tmp_path / "gh"
    fake.write_text(
        f"#!{sys.executable}\n"
        "import os, sys\n"
        "from pathlib import Path\n"
        "state = Path(os.environ['CHANNEL'])\n"
        "if sys.argv[1] == 'api':\n"
        "    print(state.read_text())\n"
        "elif sys.argv[2] == 'view':\n"
        "    print(os.environ['DRAFT'])\n"
        "else:\n"
        "    with state.with_suffix('.edits').open('a') as log:\n"
        "        log.write(sys.argv[3] + '\\n')\n"
        "    if '--latest' in sys.argv[4:]:\n"
        "        state.write_text(sys.argv[3])\n",
        encoding="utf-8",
    )
    fake.chmod(0o700)
    result = subprocess.run(
        ["bash", str(ROLLBACK)],
        cwd=tmp_path,
        check=False,
        env={
            **os.environ,
            "PATH": f"{tmp_path}{os.pathsep}{os.environ['PATH']}",
            "GITHUB_REPOSITORY": "test/project",
            "VERSION": "candidate",
            "PREVIOUS": "previous",
            "CHANNEL": str(state),
            "DRAFT": draft,
        },
        capture_output=True,
        text=True,
    )
    assert result.returncode == (latest == "newer"), result.stderr
    assert state.read_text(encoding="utf-8") == channel
    log = state.with_suffix(".edits")
    assert (
        log.read_text(encoding="utf-8").splitlines() if log.exists() else []
    ) == edits
