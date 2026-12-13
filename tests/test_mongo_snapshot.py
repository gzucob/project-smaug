"""Verify download integrity and resumable promotion of the paired MongoDB seed."""

import hashlib
import lzma
from pathlib import Path
from unittest.mock import AsyncMock, MagicMock

import httpx
import pytest

from smaug.ingestion.infrastructure import mongo_snapshot as seed
from smaug.shared.errors import SourceError

PAYLOAD = b"certified snapshot bytes"


def snapshot() -> seed.MongoSnapshot:
    return seed.MongoSnapshot(
        release="2026.12.12-123456789abc",
        payload=seed.MongoSnapshotPayload(
            name="mongo.archive.xz",
            size_bytes=len(PAYLOAD),
            sha256=hashlib.sha256(PAYLOAD).hexdigest(),
        ),
        mongo_major=8,
        counts=dict.fromkeys(seed.COLLECTIONS, 1),
    )


async def test_snapshot_download_checks_release_hash_and_reuses_complete_file(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    specification = snapshot()
    destination = tmp_path / "mongo.archive.xz"
    bodies = iter((b"x" * len(PAYLOAD), PAYLOAD))
    requested = []
    async_client = httpx.AsyncClient

    def respond(request: httpx.Request) -> httpx.Response:
        requested.append(str(request.url))
        return httpx.Response(200, content=next(bodies))

    monkeypatch.setattr(
        seed.httpx,
        "AsyncClient",
        lambda **options: async_client(
            transport=httpx.MockTransport(respond), **options
        ),
    )
    with pytest.raises(SourceError, match="checksum"):
        await seed._download(specification, destination)
    assert not list(tmp_path.iterdir())
    await seed._download(specification, destination)
    await seed._download(specification, destination)
    assert destination.read_bytes() == PAYLOAD
    assert (
        requested
        == [f"{seed.ASSET_URL}/{specification.release}/smaug-mongo.archive.xz"] * 2
    )


async def test_snapshot_import_streams_xz_to_parallel_restore(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    archive = tmp_path / "mongo.archive.xz"
    archive.write_bytes(lzma.compress(PAYLOAD))
    process = MagicMock(returncode=0, wait=AsyncMock(return_value=0))
    process.stdin.drain = AsyncMock()
    spawn = AsyncMock(return_value=process)
    monkeypatch.setattr(seed.asyncio, "create_subprocess_exec", spawn)

    await seed._import(archive, "mongodb://mongo", "smaug", None)

    spawn.assert_awaited_once()
    assert "--numInsertionWorkersPerCollection=4" in spawn.call_args.args
    process.stdin.write.assert_called_once_with(PAYLOAD)
    process.stdin.drain.assert_awaited_once()
    process.stdin.close.assert_called_once()


@pytest.mark.parametrize("rebuild", [False, True])
async def test_snapshot_interruption_can_resume_or_rebuild(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch, rebuild: bool
) -> None:
    specification = snapshot()
    seed.save_snapshot(tmp_path, specification.model_dump_json().encode())
    database = MagicMock(name="database")
    database.name = "smaug"
    database.command = AsyncMock(return_value={"versionArray": [8]})
    collections: set[str] = set()
    database.drop_collection = AsyncMock(side_effect=collections.discard)
    database.list_collection_names = AsyncMock(side_effect=lambda: sorted(collections))

    def collection(name: str) -> MagicMock:
        return MagicMock(
            find_one=AsyncMock(
                side_effect=lambda *_: {"_id": 1} if name in collections else None
            ),
            estimated_document_count=AsyncMock(
                side_effect=lambda: int(name in collections)
            ),
        )

    database.__getitem__.side_effect = collection

    async def restore(*_args: object) -> None:
        collections.update(seed.STAGING_PREFIX + name for name in seed.COLLECTIONS)

    interrupted = False

    async def rename(_command: str, source: str, *, to: str, **options: bool) -> None:
        nonlocal interrupted
        assert options["dropTarget"]
        if to.endswith(".source_input_rows") and not interrupted:
            interrupted = True
            raise RuntimeError("interrupted")
        collections.remove(source.split(".", 1)[1])
        collections.add(to.split(".", 1)[1])

    database.client.admin.command = AsyncMock(side_effect=rename)
    download = AsyncMock()
    import_archive = AsyncMock(side_effect=restore)
    monkeypatch.setattr(seed, "_download", download)
    monkeypatch.setattr(seed, "_import", import_archive)
    with pytest.raises(RuntimeError, match="interrupted"):
        await seed.restore_snapshot(tmp_path, database, "mongodb://mongo")
    assert "ingestion_validations" in collections
    if rebuild:
        await seed.select_rebuild(tmp_path, database)
        assert collections == {"raw_ingestions", "ingestion_validations"}
        assert (tmp_path / seed.REBUILD_FILE).is_file()
    else:
        await seed.restore_snapshot(tmp_path, database, "mongodb://mongo")
        assert collections == set(seed.COLLECTIONS)
    download.assert_awaited_once()
    import_archive.assert_awaited_once()
