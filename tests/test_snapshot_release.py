"""A published snapshot must match its certification before any release uses it."""

import json
import subprocess
from pathlib import Path
from typing import Any

import pytest
from scripts.snapshot import release

from smaug.ingestion.infrastructure.mongo_snapshot import ASSET_URL
from tests.test_distribution_snapshot import make_snapshot, mutate_manifest


class GitHub:
    """Store releases as the GitHub CLI would report them."""

    def __init__(self) -> None:
        self.release: dict[str, Any] | None = None
        self.files: dict[str, bytes] = {}
        self.variable: str | None = None
        self.uploads = 0

    def __call__(self, *args: str) -> str:
        if args[0] == "api":
            if self.release is None:
                raise LookupError("HTTP 404")
            return json.dumps(self.release)
        if args[0] == "variable":
            self.variable = args[-1]
        elif args[1] == "create":
            self.uploads += 1
            assert "--prerelease" in args
            assert "--latest=false" in args
            paths = [Path(arg) for arg in args if Path(arg).is_file()]
            self.files = {path.name: path.read_bytes() for path in paths}
            self.release = {
                "draft": False,
                "prerelease": True,
                "assets": [
                    {
                        "name": path.name,
                        "size": path.stat().st_size,
                        "digest": f"sha256:{release.digest_file(path)}",
                    }
                    for path in paths
                ],
            }
        else:
            directory = Path(args[args.index("--dir") + 1])
            for option, name in zip(args, args[1:], strict=False):
                if option == "--pattern":
                    (directory / name).write_bytes(self.files[name])
        return ""


@pytest.fixture
def published(tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> tuple[Path, GitHub]:
    directory = tmp_path / "certified"
    directory.mkdir()
    contract = make_snapshot(directory)
    mutate_manifest(directory, "format_version", 3)
    mutate_manifest(
        directory, "validation", {"restore_verified": True, "doctor_exit_status": 0}
    )
    monkeypatch.setattr(release, "compatibility", lambda: contract)
    github = GitHub()
    monkeypatch.setattr(release, "gh", github)
    return directory, github


def test_publish_selects_the_snapshot_and_can_be_repeated(
    published: tuple[Path, GitHub], tmp_path: Path
) -> None:
    directory, github = published
    tag = release.publish(directory)
    assert release.TAG.fullmatch(tag)
    assert github.variable == tag
    assert set(github.files) == {
        "manifest.json",
        "smaug-mongo.archive.xz",
        "postgres.dump",
    }
    assert release.publish(directory) == tag
    assert github.uploads == 1
    assert [path.name for path in tmp_path.iterdir()] == ["certified"]


def test_fetch_verifies_the_mongo_archive_without_downloading_it(
    published: tuple[Path, GitHub], tmp_path: Path
) -> None:
    directory, _ = published
    tag = release.publish(directory)
    digest = release.fetch(tag, tmp_path / "fetched")
    assert digest == release.digest_file(directory / "manifest.json")
    assert {path.name for path in (tmp_path / "fetched").iterdir()} == {
        "manifest.json",
        "postgres.dump",
    }


@pytest.mark.parametrize("problem", ["digest", "missing", "extra", "stable", "draft"])
def test_altered_release_is_never_selected_or_fetched(
    published: tuple[Path, GitHub], tmp_path: Path, problem: str
) -> None:
    directory, github = published
    tag = release.publish(directory)
    github.variable = None
    assert github.release is not None
    assets = github.release["assets"]
    if problem == "digest":
        mongo = next(a for a in assets if a["name"] == "smaug-mongo.archive.xz")
        mongo["digest"] = "sha256:" + "0" * 64
    elif problem == "missing":
        assets.pop()
    elif problem == "extra":
        assets.append({"name": "other", "size": 1, "digest": "sha256:0"})
    else:
        github.release |= {"prerelease": problem == "draft", "draft": True}
    with pytest.raises(ValueError, match="Published files|not a published"):
        release.publish(directory)
    assert github.variable is None
    with pytest.raises(ValueError, match="Published files|not a published"):
        release.fetch(tag, tmp_path / "fetched")


def test_unproven_snapshot_is_not_uploaded(published: tuple[Path, GitHub]) -> None:
    directory, github = published
    mutate_manifest(directory, "validation", {"restore_verified": False})
    with pytest.raises(ValueError, match="restore verification"):
        release.publish(directory)
    assert github.uploads == 0


def test_fetch_requires_the_tag_of_the_same_data(
    published: tuple[Path, GitHub], tmp_path: Path
) -> None:
    release.publish(published[0])
    with pytest.raises(ValueError, match="SMAUG_SNAPSHOT_TAG"):
        release.fetch("", tmp_path / "unset")
    with pytest.raises(ValueError, match="does not identify"):
        release.fetch("2026.01.01-aaaaaaaaaaaa", tmp_path / "other")


def test_github_errors_other_than_a_missing_release_stop_publication(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    def respond(message: str) -> None:
        monkeypatch.setattr(
            subprocess,
            "run",
            lambda command, **_: subprocess.CompletedProcess(command, 1, "", message),
        )

    respond("gh: Not Found (HTTP 404)")
    assert release.find_release("2026.01.01-aaaaaaaaaaaa") is None
    respond("gh: Bad credentials (HTTP 401)")
    with pytest.raises(subprocess.CalledProcessError):
        release.find_release("2026.01.01-aaaaaaaaaaaa")


def test_installer_downloads_from_the_published_location() -> None:
    assert f"https://github.com/{release.REPOSITORY}/releases/download" == ASSET_URL
