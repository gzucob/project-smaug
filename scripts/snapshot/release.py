"""Publish a certified snapshot as a GitHub pre-release, or fetch it by tag.

Requires an authenticated GitHub CLI. Installed copies download the MongoDB
archive from this release, so a published snapshot must never be deleted.
"""

from __future__ import annotations

import argparse
import json
import os
import re
import subprocess
import sys
import tempfile
from pathlib import Path
from typing import Any

if not __package__ and __name__ == "__main__":
    sys.path.insert(0, str(Path(__file__).resolve().parents[2]))

from scripts.distribution_snapshot import compatibility

from smaug.shared.snapshot_contract import (
    Manifest,
    digest_file,
    require_validated,
    verify_payloads,
    verify_postgres_payload,
)

REPOSITORY = "gzucob/project-smaug"
VARIABLE = "SMAUG_SNAPSHOT_TAG"
TAG = re.compile(r"\d{4}\.\d{2}\.\d{2}-[a-f0-9]{12}")
# The installer requests the MongoDB archive by this published name.
ASSETS = {
    "manifest.json": "manifest.json",
    "mongo.archive.xz": "smaug-mongo.archive.xz",
    "postgres.dump": "postgres.dump",
}


def gh(*args: str) -> str:
    result = subprocess.run(
        ["gh", *args], capture_output=True, text=True, encoding="utf-8"
    )
    if result.returncode:
        if "HTTP 404" in result.stderr:
            raise LookupError(result.stderr.strip())
        sys.stderr.write(result.stderr)
        result.check_returncode()
    return result.stdout


def snapshot_tag(manifest: Manifest) -> str:
    """Name the data, independently of the software that will ship it."""
    return f"{manifest.created_at[:10].replace('-', '.')}-{manifest.data_revision[:12]}"


# GitHub's release document is external JSON.
def find_release(tag: str) -> dict[str, Any] | None:
    try:
        return dict(json.loads(gh("api", f"repos/{REPOSITORY}/releases/tags/{tag}")))
    except LookupError:
        return None


def check_release(
    release: dict[str, Any] | None, manifest: Manifest, manifest_path: Path
) -> None:
    """Compare GitHub's own digests with the certified files."""
    if release is None or release["draft"] or not release["prerelease"]:
        raise ValueError("The snapshot is not a published pre-release")
    expected = {
        ASSETS["manifest.json"]: (
            manifest_path.stat().st_size,
            f"sha256:{digest_file(manifest_path)}",
        )
    } | {
        ASSETS[payload.name]: (payload.size_bytes, f"sha256:{payload.sha256}")
        for payload in manifest.payloads
    }
    published = {a["name"]: (a["size"], a["digest"]) for a in release["assets"]}
    if published != expected:
        raise ValueError("Published files differ from the certified snapshot")


def publish(directory: Path) -> str:
    """Upload once, confirm what GitHub stored and select it for releases."""
    manifest = verify_payloads(directory, compatibility())
    require_validated(manifest)
    tag = snapshot_tag(manifest)
    if find_release(tag) is None:
        with tempfile.TemporaryDirectory(dir=directory.parent) as scratch:
            files = []
            for name, asset in ASSETS.items():
                os.link(directory / name, Path(scratch) / asset)
                files.append(str(Path(scratch) / asset))
            print(f"Uploading {tag}", file=sys.stderr, flush=True)
            gh(
                "release",
                "create",
                tag,
                *files,
                "--repo",
                REPOSITORY,
                "--target",
                "develop",
                "--prerelease",
                "--latest=false",
                "--title",
                f"Data snapshot {tag}",
                "--notes",
                "Certified CVM/B3 data used by the Smaug installer. "
                "To install Smaug, use the latest release instead.",
            )
    check_release(find_release(tag), manifest, directory / "manifest.json")
    gh("variable", "set", VARIABLE, "--repo", REPOSITORY, "--body", tag)
    return tag


def fetch(tag: str, directory: Path) -> str:
    """Download what a package embeds; GitHub's digest covers the MongoDB archive."""
    if not TAG.fullmatch(tag):
        raise ValueError(f"Publish a snapshot and set {VARIABLE} to its tag")
    directory.mkdir(parents=True)
    gh(
        "release",
        "download",
        tag,
        "--repo",
        REPOSITORY,
        "--dir",
        str(directory),
        "--pattern",
        "manifest.json",
        "--pattern",
        "postgres.dump",
    )
    path = directory / "manifest.json"
    digest = digest_file(path)
    manifest = verify_postgres_payload(directory, compatibility(), digest)
    if snapshot_tag(manifest) != tag:
        raise ValueError("The tag does not identify this snapshot")
    check_release(find_release(tag), manifest, path)
    return digest


def main() -> None:
    parser = argparse.ArgumentParser(description=__doc__)
    commands = parser.add_subparsers(dest="command", required=True)
    upload = commands.add_parser("publish", help="Publish a certified directory")
    upload.add_argument("directory", type=Path)
    download = commands.add_parser(
        "fetch", help="Download and verify; prints the manifest digest"
    )
    download.add_argument("tag")
    download.add_argument("directory", type=Path)
    args = parser.parse_args()
    if args.command == "publish":
        print(publish(args.directory.resolve()))
    else:
        print(fetch(args.tag, args.directory))


if __name__ == "__main__":
    main()
