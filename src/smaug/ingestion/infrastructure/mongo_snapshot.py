"""Install a certified raw mirror without replacing local ingestion data."""

import asyncio
import hashlib
import logging
import lzma
from collections.abc import Awaitable, Callable
from pathlib import Path
from typing import Annotated, Any, BinaryIO

import httpx
from pydantic import BaseModel, Field
from pymongo.asynchronous.database import AsyncDatabase

from smaug.shared.errors import SourceError
from smaug.shared.price_worker import SEED_FILE

Progress = Callable[[str, int | None, int | None, str | None], Awaitable[None]]

logger = logging.getLogger(__name__)
REBUILD_FILE = "initial-mirror-rebuild"
COLLECTIONS = (
    "raw_ingestions",
    "ingestion_validations",
    "source_input_rows",
    "source_input_archives",
)
STAGING_PREFIX = "__smaug_initial_"
ASSET_URL = "https://github.com/gzucob/project-smaug/releases/download"
CHUNK_BYTES = 1024 * 1024


class MongoSnapshotPayload(BaseModel):
    name: str = Field(pattern=r"^mongo\.archive\.xz$")
    size_bytes: int = Field(gt=0, lt=2**31)
    sha256: str = Field(pattern=r"^[a-f0-9]{64}$")


class MongoSnapshot(BaseModel):
    release: str = Field(pattern=r"^\d{4}\.\d{2}\.\d{2}-[a-f0-9]{12}$")
    payload: MongoSnapshotPayload
    mongo_major: int = Field(gt=0)
    counts: dict[str, Annotated[int, Field(gt=0)]]


def save_snapshot(workspace: Path, data: bytes) -> None:
    """Persist the installer-selected release rather than following latest."""
    snapshot = MongoSnapshot.model_validate_json(data)
    if not set(COLLECTIONS) <= snapshot.counts.keys():
        raise SourceError("MongoDB snapshot is missing collection counts")
    workspace.mkdir(parents=True, exist_ok=True)
    destination = workspace / SEED_FILE
    temporary = destination.with_suffix(".tmp")
    temporary.write_text(snapshot.model_dump_json(), encoding="utf-8")
    temporary.replace(destination)


def _file_digest(path: Path) -> str:
    with path.open("rb") as stream:
        return hashlib.file_digest(stream, "sha256").hexdigest()


async def _download(
    snapshot: MongoSnapshot, archive: Path, progress: Progress | None = None
) -> None:
    payload = snapshot.payload
    if (
        archive.is_file()
        and archive.stat().st_size == payload.size_bytes
        and await asyncio.to_thread(_file_digest, archive) == payload.sha256
    ):
        return
    if progress:
        await progress("downloading_mongo", 0, payload.size_bytes, "bytes")
    archive.unlink(missing_ok=True)
    temporary = archive.with_suffix(".partial")
    digest = hashlib.sha256()
    size = 0
    logger.info("Downloading the MongoDB snapshot for %s", snapshot.release)
    try:
        async with (
            httpx.AsyncClient(timeout=60, follow_redirects=True) as http,
            http.stream(
                "GET", f"{ASSET_URL}/{snapshot.release}/smaug-mongo.archive.xz"
            ) as response,
        ):
            response.raise_for_status()
            with temporary.open("wb") as output:
                async for data in response.aiter_bytes(CHUNK_BYTES):
                    size += len(data)
                    if size > payload.size_bytes:
                        raise SourceError("MongoDB snapshot exceeds its certified size")
                    output.write(data)
                    digest.update(data)
                    if progress:
                        await progress(
                            "downloading_mongo", size, payload.size_bytes, "bytes"
                        )
        if size != payload.size_bytes or digest.hexdigest() != payload.sha256:
            raise SourceError("MongoDB snapshot checksum or size mismatch")
        temporary.replace(archive)
    finally:
        temporary.unlink(missing_ok=True)


async def _import(
    archive: Path, uri: str, database: str, workspace_lock: BinaryIO | None
) -> None:
    """Restore each compressed archive in the file; older files hold only one."""
    logger.info("Restoring MongoDB snapshot documents and indexes")
    with archive.open("rb") as source:
        pending = await asyncio.to_thread(source.read, CHUNK_BYTES)
        while pending:
            pending = await _import_archive(
                source, pending, uri, database, workspace_lock
            )


async def _import_archive(
    source: BinaryIO,
    pending: bytes,
    uri: str,
    database: str,
    workspace_lock: BinaryIO | None,
) -> bytes:
    """Restore one archive and return the first bytes of the next one."""
    process = await asyncio.create_subprocess_exec(
        "mongorestore",
        "--uri",
        uri,
        "--archive",
        "--stopOnError",
        # Most documents belong to source_input_rows, so parallelize within it.
        "--numInsertionWorkersPerCollection=4",
        *(f"--nsInclude=smaug.{collection}" for collection in COLLECTIONS),
        "--nsFrom=smaug.*",
        f"--nsTo={database}.{STAGING_PREFIX}*",
        stdin=asyncio.subprocess.PIPE,
        # A killed worker cannot release the writer lock while mongorestore is
        # still finishing work on its temporary collections.
        pass_fds=(workspace_lock.fileno(),) if workspace_lock is not None else (),
    )
    assert process.stdin is not None
    try:
        decoder = lzma.LZMADecompressor()
        while not decoder.eof:
            if decoder.needs_input and not pending:
                pending = await asyncio.to_thread(source.read, CHUNK_BYTES)
                if not pending:
                    raise SourceError("MongoDB snapshot is truncated")
            data = await asyncio.to_thread(decoder.decompress, pending, CHUNK_BYTES)
            pending = b""
            if data:
                process.stdin.write(data)
                await process.stdin.drain()
        process.stdin.close()
        if await process.wait():
            raise SourceError("MongoDB snapshot restore failed")
    finally:
        if process.returncode is None:
            try:
                process.kill()
            except ProcessLookupError:
                pass
            await process.wait()
    return decoder.unused_data or await asyncio.to_thread(source.read, CHUNK_BYTES)


async def restore_snapshot(
    workspace: Path,
    database: AsyncDatabase[dict[str, Any]],
    uri: str,
    *,
    workspace_lock: BinaryIO | None = None,
    progress: Progress | None = None,
) -> None:
    """Run under the installation source lock, resuming interrupted promotion."""
    snapshot = MongoSnapshot.model_validate_json((workspace / SEED_FILE).read_bytes())
    payload = snapshot.payload
    archive = workspace / f"mongo-{payload.sha256}.archive.xz"
    staged = workspace / f"mongo-{payload.sha256}.staged"
    version = await database.command("buildInfo")
    if version["versionArray"][0] != snapshot.mongo_major:
        raise SourceError("MongoDB version does not match the paired snapshot")

    if not staged.exists():
        for name in COLLECTIONS:
            if await database[name].find_one({}, {"_id": 1}) is not None:
                raise SourceError("MongoDB snapshot requires an empty local mirror")
        await _download(snapshot, archive, progress)
    if progress:
        await progress("restoring_mongo", None, None, None)
    if not staged.exists():
        for name in COLLECTIONS:
            await database.drop_collection(STAGING_PREFIX + name)
        await _import(archive, uri, database.name, workspace_lock)
        for name in COLLECTIONS:
            count = await database[STAGING_PREFIX + name].estimated_document_count()
            if count != snapshot.counts[name]:
                raise SourceError(f"MongoDB snapshot coverage mismatch: {name}")
        staged.touch()

    # Same-database renames do not copy data or rebuild indexes. Promote
    # completion metadata after its rows so fallback can keep promoted data.
    existing = set(await database.list_collection_names())
    for name in COLLECTIONS:
        staging_name = STAGING_PREFIX + name
        if staging_name not in existing:
            if await database[name].estimated_document_count() != snapshot.counts[name]:
                raise SourceError(f"MongoDB snapshot promotion is incomplete: {name}")
            continue
        if await database[name].find_one({}, {"_id": 1}) is not None:
            raise SourceError(f"MongoDB snapshot would replace local data: {name}")
        await database.client.admin.command(
            "renameCollection",
            f"{database.name}.{staging_name}",
            to=f"{database.name}.{name}",
            dropTarget=True,
        )
    archive.unlink(missing_ok=True)
    logger.info("Paired MongoDB snapshot restored for %s", snapshot.release)


async def select_rebuild(
    workspace: Path, database: AsyncDatabase[dict[str, Any]]
) -> None:
    """Persist explicit fallback selection before rebuilding from sources."""
    if (workspace / SEED_FILE).exists():
        snapshot = MongoSnapshot.model_validate_json(
            (workspace / SEED_FILE).read_bytes()
        )
        digest = snapshot.payload.sha256
        for name in COLLECTIONS:
            await database.drop_collection(STAGING_PREFIX + name)
        archive = workspace / f"mongo-{digest}.archive.xz"
        archive.unlink(missing_ok=True)
        archive.with_suffix(".partial").unlink(missing_ok=True)
    workspace.mkdir(parents=True, exist_ok=True)
    (workspace / REBUILD_FILE).touch()
