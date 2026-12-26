"""Verify a Compose release before importing its prepared data."""

from __future__ import annotations

import json
import re
from dataclasses import dataclass
from pathlib import Path
from typing import Any

from alembic.config import Config
from alembic.script import ScriptDirectory

from smaug.analysis.domain.indicators import CALCULATION_CONTRACT_VERSION
from smaug.shared.snapshot_contract import (
    Compatibility,
    check_payload,
    digest_file,
    read_manifest,
    require_validated,
)


@dataclass(frozen=True)
class ValidatedRelease:
    """Release identity and seed selected by the certification checks."""

    version: str
    manifest_digest: str
    snapshot_digest: str
    postgres_major: int
    mongo_major: int
    schema: str
    data_revision: str
    seed: dict[str, Any]


def validate_release(
    package_dir: Path, code_digest_path: Path = Path("/app/code_digest")
) -> ValidatedRelease:
    """Reject inconsistent packages before any database import."""
    try:
        return _validate_release(package_dir, code_digest_path)
    except (KeyError, TypeError) as exc:
        raise ValueError("Invalid release or paired snapshot metadata") from exc


def _validate_release(package_dir: Path, code_digest_path: Path) -> ValidatedRelease:
    manifest_path = package_dir / "release-manifest.json"
    release = json.loads(manifest_path.read_bytes())
    version, commit = release["version"], release["commit"]
    if not re.fullmatch(r"\d{4}\.\d{2}\.\d{2}-[a-f0-9]{12}", version):
        raise ValueError("Invalid release version")
    if not re.fullmatch(r"[a-f0-9]{40}", commit) or not version.endswith(commit[:12]):
        raise ValueError("Version does not identify the release commit")
    files = release["files"]
    required = {
        "snapshot-manifest.json",
        "postgres.dump",
        "mongo-seed.json",
        "verify.sql",
        "compose.yaml",
        "schema.txt",
    }
    if not isinstance(files, dict) or not required <= files.keys():
        raise ValueError("Missing release files")
    for name, expected in files.items():
        if (
            not isinstance(name, str)
            or Path(name).name != name
            or name in {".", ".."}
            or "\\" in name
        ):
            raise ValueError("Invalid release file name")
        path = package_dir / name
        if (
            path.is_symlink()
            or not path.is_file()
            or (name != "postgres.dump" and digest_file(path) != expected)
        ):
            raise ValueError(f"Release file checksum mismatch: {name}")
    manifest_digest = digest_file(manifest_path)
    sums = (package_dir / "SHA256SUMS").read_text(encoding="utf-8").splitlines()
    if set(sums) != {f"{digest}  {name}" for name, digest in files.items()} | {
        f"{manifest_digest}  release-manifest.json"
    }:
        raise ValueError("Release checksums do not match manifest")
    contract = release["snapshot"]
    snapshot_digest = contract["manifest_sha256"]
    code_digest = code_digest_path.read_text(encoding="utf-8").strip()
    if not re.fullmatch(r"[a-f0-9]{64}", code_digest):
        raise ValueError("Invalid runtime code digest")
    if contract["code_sha256"] != code_digest:
        raise ValueError("Release is incompatible with the backend image")
    revision = ScriptDirectory.from_config(
        Config("/app/alembic.ini")
    ).get_current_head()
    expected = Compatibility(
        code_commit=commit,
        code_sha256=code_digest,
        alembic_revision=str(revision),
        calculation_contract=CALCULATION_CONTRACT_VERSION,
    )
    snapshot = read_manifest(
        package_dir, expected, snapshot_digest, name="snapshot-manifest.json"
    )
    require_validated(snapshot)
    if files["postgres.dump"] != snapshot.payloads[1].sha256:
        raise ValueError("Release PostgreSQL checksum differs from snapshot")
    check_payload(package_dir, snapshot.payloads[1])
    if release["schema"] != snapshot.compatibility.alembic_revision:
        raise ValueError("Release schema does not match snapshot")
    images = snapshot.validation["database_images"]
    expected_contract = {
        "manifest_sha256": snapshot_digest,
        "data_revision": snapshot.data_revision,
        "mongo_image": f"mongo@{images['mongo']}",
        "postgres_image": f"postgres@{images['postgres']}",
        "code_sha256": expected.code_sha256,
        "calculation_contract": expected.calculation_contract,
        "source_parser": expected.source_parser,
        "mongo_major": expected.mongo_major,
        "postgres_major": expected.postgres_major,
    }
    if contract != expected_contract or any(
        not re.fullmatch(r"sha256:[a-f0-9]{64}", images[key])
        for key in ("mongo", "postgres")
    ):
        raise ValueError("Release snapshot contract mismatch")
    if any(
        release["images"][db] != contract[f"{db}_image"] for db in ("mongo", "postgres")
    ):
        raise ValueError("Release database image mismatch")
    seed = json.loads((package_dir / "mongo-seed.json").read_bytes())
    if (
        not re.fullmatch(r"\d{4}\.\d{2}\.\d{2}-[a-f0-9]{12}", seed["release"])
        or seed["payload"] != snapshot.payloads[0].model_dump()
        or seed["mongo_major"] != expected.mongo_major
        or seed["counts"] != snapshot.coverage
    ):
        raise ValueError("Paired Mongo seed mismatch")
    return ValidatedRelease(
        version=version,
        manifest_digest=manifest_digest,
        snapshot_digest=snapshot_digest,
        postgres_major=expected.postgres_major,
        mongo_major=expected.mongo_major,
        schema=release["schema"],
        data_revision=snapshot.data_revision,
        seed=seed,
    )
