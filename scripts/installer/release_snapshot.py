"""Bind Compose packages to a validated snapshot pair."""

import hashlib
import json
import re
import subprocess
import sys
from pathlib import Path

from scripts.code_digest import code_digest

ROOT = Path(__file__).resolve().parents[2]


def sha256(path: Path) -> str:
    with path.open("rb") as stream:
        return hashlib.file_digest(stream, "sha256").hexdigest()


def snapshot_contract(directory: Path) -> dict[str, str | int]:
    """Verify both payloads before including PostgreSQL in the ZIP."""
    subprocess.run(
        [
            sys.executable,
            str(ROOT / "scripts/distribution_snapshot.py"),
            "verify",
            str(directory),
        ],
        cwd=ROOT,
        check=True,
    )
    return _manifest_contract(directory / "manifest.json")


def _manifest_contract(manifest: Path) -> dict[str, str | int]:
    digest = sha256(manifest)
    metadata = json.loads(manifest.read_text())
    images = metadata["validation"]["database_images"]
    for database in ("mongo", "postgres"):
        if not re.fullmatch(r"sha256:[a-f0-9]{64}", images[database]):
            raise ValueError(f"Missing certified database image digest: {database}")
    return {
        "manifest_sha256": digest,
        "data_revision": metadata["data_revision"],
        # The release describes its own image. The pinned snapshot manifest
        # retains the original producer's commit and digest.
        "code_sha256": code_digest(ROOT),
        "mongo_image": f"mongo@{images['mongo']}",
        "postgres_image": f"postgres@{images['postgres']}",
        **{
            field: metadata["compatibility"][field]
            for field in (
                "calculation_contract",
                "source_parser",
                "mongo_major",
                "postgres_major",
            )
        },
    }
