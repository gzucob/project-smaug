"""Prepare the packaged databases before the application or worker starts."""

from __future__ import annotations

import json
import os
from collections.abc import Awaitable, Callable
from pathlib import Path
from typing import BinaryIO

from pydantic import BaseModel, Field
from pymongo import AsyncMongoClient, WriteConcern

from smaug.ingestion.infrastructure.mongo_snapshot import (
    MongoSnapshot,
    save_snapshot,
)
from smaug.ingestion.infrastructure.source_retention import installation_source_lock
from smaug.shared.compose_contract import ValidatedRelease
from smaug.shared.config import Settings
from smaug.shared.infrastructure.installation_postgres import (
    PostgresInstallation,
    postgres_receipt,
)
from smaug.shared.installation_state import (
    InstallationError,
    InstallationState,
    ReleaseBinding,
    fsync_directory,
    save_state,
)
from smaug.shared.price_worker import SEED_FILE
from smaug.shared.runtime_release import RuntimeSettings

_MONGO_MARKER = "__smaug_installation"


class _MongoBuildInfo(BaseModel):
    version: list[int] = Field(alias="versionArray", min_length=1)


async def prepare_databases(
    settings: Settings,
    package: Path,
    root: Path,
    state: InstallationState,
    release: ValidatedRelease,
    lock: BinaryIO,
    initialize_mirror: Callable[[Settings], Awaitable[None]],
    *,
    check_existing: bool = False,
) -> None:
    """Bind fresh stores, verify or commit the SQL import, then register the seed."""
    if check_existing and state.phase != "ready":
        raise InstallationError("Finish the installation before running an update.")
    if state.pending or state.active:
        raise InstallationError("Use the runtime launcher for this installation.")
    if state.release != ReleaseBinding(
        release=release.version, manifest_digest=release.manifest_digest
    ):
        raise InstallationError(
            "Use the release that originally reserved this installation."
        )
    postgres = PostgresInstallation(settings.postgres_uri)
    target = postgres.inspect(release.postgres_major)
    receipt = postgres_receipt(state.installation_id)
    committed = target.receipt == receipt
    if state.phase == "ready" and not committed:
        raise InstallationError("The installed PostgreSQL target has lost its receipt.")
    if (
        state.postgres_identity is not None
        and state.postgres_identity != target.identity
    ):
        raise InstallationError("The installation owns a different PostgreSQL target.")
    if not committed or state.phase == "reserved":
        target.require_installable()

    workspace = Path(settings.source_artifact_dir)
    seed = MongoSnapshot.model_validate(release.seed)
    if committed:
        postgres.require_schema(release.schema)
        _check_seed(workspace, seed, require=state.phase == "ready")
    elif any(workspace.iterdir()):
        raise InstallationError(
            "The installation source workspace contains unowned files."
        )

    # Checking Mongo directly avoids creating Beanie's collections on an unknown
    # target. The marker survives initialization and raw-mirror promotion.
    async with AsyncMongoClient[dict[str, object]](
        settings.mongo_uri, serverSelectionTimeoutMS=10000
    ) as mongo:
        database = mongo.get_database(
            settings.mongo_db, write_concern=WriteConcern(w="majority", j=True)
        )
        version = _MongoBuildInfo.model_validate(await database.command("buildInfo"))
        if version.version[0] != release.mongo_major:
            raise InstallationError("MongoDB version differs from the certified seed.")
        names = set(await database.list_collection_names())
        marker = database[_MONGO_MARKER]
        identity = str(state.installation_id)
        if state.phase == "reserved":
            if names:
                raise InstallationError(
                    "The MongoDB target must be empty for installation."
                )
            state = state.model_copy(
                update={"phase": "preparing", "postgres_identity": target.identity}
            )
            save_state(root, state)
        if committed:
            if await marker.find_one({"_id": identity}) != {"_id": identity}:
                raise InstallationError(
                    "The installation owns a different MongoDB target."
                )
        else:
            if names - {_MONGO_MARKER}:
                raise InstallationError("The MongoDB target contains unowned data.")
            owner = await marker.find_one()
            if owner is None:
                await marker.insert_one({"_id": identity})
            elif owner != {"_id": identity}:
                raise InstallationError(
                    "The installation owns a different MongoDB target."
                )

    if state.phase == "ready":
        return
    if not committed:
        postgres.restore(package, target, receipt, lock)
        if postgres.inspect(release.postgres_major).receipt != receipt:
            raise InstallationError(
                "PostgreSQL did not commit the installation receipt."
            )
        postgres.require_schema(release.schema)
    with installation_source_lock(workspace):
        _check_seed(workspace, seed, require=False)
        save_snapshot(workspace, json.dumps(release.seed).encode())
        with (workspace / SEED_FILE).open("rb") as persisted:
            os.fsync(persisted.fileno())
        fsync_directory(workspace)
        await initialize_mirror(settings)
        save_state(
            root,
            state.model_copy(
                update={
                    "phase": "ready",
                    "settings": RuntimeSettings.from_environment(),
                }
            ),
        )


def _check_seed(workspace: Path, seed: MongoSnapshot, *, require: bool) -> None:
    path = workspace / SEED_FILE
    if path.is_file():
        if MongoSnapshot.model_validate_json(path.read_bytes()) != seed:
            raise InstallationError(
                "The registered seed differs from the paired snapshot."
            )
    elif require or any(
        item.name not in {".source-retention.lock", path.with_suffix(".tmp").name}
        for item in workspace.iterdir()
    ):
        raise InstallationError(
            "The installation source workspace is missing its seed."
        )
