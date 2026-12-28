"""Validate certified snapshot manifests and payloads."""

from __future__ import annotations

import hashlib
import json
import lzma
import shutil
from datetime import datetime
from pathlib import Path
from typing import IO, Annotated, Any, Literal

from pydantic import BaseModel, ConfigDict, Field, model_validator

# 1: restored and recomputed; 2: human approval; 3: computed, restored and compared.
SNAPSHOT_FORMATS = (1, 2, 3)
PAYLOAD_NAMES = ("mongo.archive.xz", "postgres.dump")
RELEASE_ASSET_LIMIT = 2 * 1024**3
PACKAGE_OVERHEAD_BYTES = 128 * 1024**2


class StrictModel(BaseModel):
    model_config = ConfigDict(extra="forbid", strict=True)


class Payload(StrictModel):
    name: str
    size_bytes: int = Field(gt=0)
    sha256: str = Field(pattern=r"^[a-f0-9]{64}$")


class Compatibility(StrictModel):
    code_commit: str = Field(pattern=r"^[a-f0-9]{40}$")
    code_sha256: str = Field(pattern=r"^[a-f0-9]{64}$")
    alembic_revision: str
    calculation_contract: str
    source_parser: str = "source-inputs-v1"
    mongo_major: int = 8
    postgres_major: int = 17


class Approval(StrictModel):
    """Upstream approval pinned independently of the exported files."""

    status: Literal["approved"]
    data_revision: str = Field(pattern=r"^[a-f0-9]{64}$")
    compatibility: Compatibility
    approved_at: str = Field(min_length=1)
    database_images: dict[str, Annotated[str, Field(pattern=r"^sha256:[a-f0-9]{64}$")]]

    @model_validator(mode="after")
    def validate_approval(self) -> Approval:
        """Require both pinned database images and an unambiguous approval time."""
        if set(self.database_images) != {"mongo", "postgres"}:
            raise ValueError("Missing approved database images")
        if datetime.fromisoformat(self.approved_at).tzinfo is None:
            raise ValueError("Approval timestamp requires a timezone")
        return self


def check_compatibility(actual: Compatibility, expected: Compatibility) -> None:
    """Application identity belongs to the release, not the data contract."""
    provenance = {"code_commit", "code_sha256"}
    if actual.model_dump(exclude=provenance) != expected.model_dump(exclude=provenance):
        raise ValueError("Snapshot is incompatible with this runtime/schema/contract")


class Manifest(StrictModel):
    format_version: int
    created_at: str
    compatibility: Compatibility
    data_revision: str = Field(pattern=r"^[a-f0-9]{64}$")
    # Source metadata and validation evidence are versioned external documents.
    source_archives: list[dict[str, Any]]
    source_dates: dict[str, str | None]
    coverage: dict[str, int]
    mongo_hashes: dict[str, str]
    sql_hashes: dict[str, str]
    # Analysis reports contain heterogeneous timing and coverage metadata.
    validation: dict[str, Any]
    payloads: list[Payload]
    # Preserve the serialized key in existing certified manifests.
    native_size_budget_bytes: int


def digest_file(path: Path) -> str:
    with path.open("rb") as stream:
        return hashlib.file_digest(stream, "sha256").hexdigest()


def compress_archive(source: IO[bytes], destination: Path) -> None:
    """Compress a logical archive with bounded buffers and a 1 MiB dictionary."""
    with lzma.open(destination, "wb", preset=1, check=lzma.CHECK_CRC64) as output:
        shutil.copyfileobj(source, output, length=1024 * 1024)


def extract_archive(source: Path, destination: IO[bytes]) -> None:
    """Decode XZ as a stream; no extracted archive is retained on disk."""
    with lzma.open(source, "rb") as archive:
        shutil.copyfileobj(archive, destination, length=1024 * 1024)


def verify_payloads(directory: Path, expected: Compatibility) -> Manifest:
    """Reject incompatibility and corruption before opening a restore target."""
    if {path.name for path in directory.iterdir()} != {"manifest.json", *PAYLOAD_NAMES}:
        raise ValueError("Unexpected files in snapshot directory")
    manifest = read_manifest(directory, expected)
    for payload in manifest.payloads:
        check_payload(directory, payload)
    return manifest


def verify_postgres_payload(
    directory: Path, expected: Compatibility, manifest_sha256: str
) -> Manifest:
    """Check the PostgreSQL subset against the full verifier's independent digest."""
    if {path.name for path in directory.iterdir()} != {
        "manifest.json",
        "postgres.dump",
    }:
        raise ValueError("Unexpected files in PostgreSQL snapshot directory")
    manifest = verify_manifest(directory, expected, manifest_sha256)
    check_payload(directory, manifest.payloads[1])
    return manifest


def verify_manifest(
    directory: Path, expected: Compatibility, manifest_sha256: str
) -> Manifest:
    """Recheck the pinned certification without reading the database dumps."""
    manifest = read_manifest(directory, expected, manifest_sha256)
    require_validated(manifest)
    return manifest


def read_manifest(
    directory: Path,
    expected: Compatibility,
    manifest_sha256: str | None = None,
    *,
    name: str = "manifest.json",
) -> Manifest:
    """Validate a manifest against the selected runtime and pinned digest."""
    data = (directory / name).read_bytes()
    if (
        manifest_sha256 is not None
        and hashlib.sha256(data).hexdigest() != manifest_sha256
    ):
        raise ValueError("Manifest differs from the certified snapshot")
    manifest = Manifest.model_validate_json(data)
    if manifest.format_version not in SNAPSHOT_FORMATS:
        raise ValueError("Unsupported snapshot format")
    check_compatibility(manifest.compatibility, expected)
    if [payload.name for payload in manifest.payloads] != list(PAYLOAD_NAMES):
        raise ValueError("Unexpected snapshot payload names")
    budget = manifest.payloads[1].size_bytes + PACKAGE_OVERHEAD_BYTES
    if manifest.native_size_budget_bytes != budget or budget >= RELEASE_ASSET_LIMIT:
        raise ValueError("Compose package exceeds the GitHub Releases asset budget")
    revision = hashlib.sha256(
        json.dumps(
            [manifest.mongo_hashes, manifest.sql_hashes], sort_keys=True
        ).encode()
    ).hexdigest()
    if manifest.data_revision != revision:
        raise ValueError("Data revision mismatch")
    return manifest


def check_payload(directory: Path, payload: Payload) -> Path:
    path = directory / payload.name
    if path.is_symlink() or not path.is_file():
        raise ValueError(f"Invalid payload: {payload.name}")
    if path.stat().st_size != payload.size_bytes:
        raise ValueError(f"Payload size mismatch: {payload.name}")
    if digest_file(path) != payload.sha256:
        raise ValueError(f"Payload checksum mismatch: {payload.name}")
    return path


def require_validated(manifest: Manifest) -> None:
    if manifest.format_version == 2:
        evidence = manifest.validation
        approved = Approval.model_validate(evidence.get("approval"))
        digest = hashlib.sha256(approved.model_dump_json().encode()).hexdigest()
        if (
            set(evidence) != {"approval", "approval_sha256", "database_images"}
            or digest != evidence["approval_sha256"]
            or approved.data_revision != manifest.data_revision
            or approved.compatibility != manifest.compatibility
            or approved.database_images != evidence["database_images"]
            or not manifest.source_dates
            or not manifest.source_archives
            or not manifest.sql_hashes
            or not manifest.mongo_hashes
            or set(manifest.coverage)
            != manifest.sql_hashes.keys() | manifest.mongo_hashes.keys()
            or min(manifest.coverage.values()) <= 0
        ):
            raise ValueError("Snapshot approval mismatch")
        return
    if manifest.format_version not in SNAPSHOT_FORMATS:
        raise ValueError("Unsupported snapshot format")
    required = ["restore_verified"]
    if manifest.format_version == 1:
        required.append("restored_offline_recomputation_equivalent")
    for key in required:
        if manifest.validation.get(key) is not True:
            raise ValueError("Snapshot has not completed restore verification")
    for key in ("doctor_exit_status", "restored_offline_doctor_exit_status"):
        if manifest.validation.get(key) != 0:
            raise ValueError("Snapshot has not passed the offline diagnostic")
