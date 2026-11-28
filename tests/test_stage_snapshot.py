"""Stage only the certified snapshot payload and enforce its size ceilings."""

import sys
from pathlib import Path
from runpy import run_path
from zipfile import ZIP_DEFLATED, ZipFile, ZipInfo

import pytest
from scripts.installer import stage_snapshot

PAYLOAD = {"manifest.json": b"{}", "mongo.archive.xz": b"mongo", "postgres.dump": b"pg"}


def _write_archive(path: Path, entries: dict[str, bytes]) -> None:
    with ZipFile(path, "w", compression=ZIP_DEFLATED) as archive:
        for name, content in entries.items():
            archive.writestr(name, content)


def test_staging_command_writes_only_the_expected_snapshot_files(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    archive = tmp_path / "certified.zip"
    destination = tmp_path / "staged"
    _write_archive(archive, PAYLOAD)
    monkeypatch.setattr(
        sys, "argv", ["stage_snapshot.py", str(archive), str(destination)]
    )
    run_path(stage_snapshot.__file__, run_name="__main__")

    assert {path.name: path.read_bytes() for path in destination.iterdir()} == PAYLOAD
    with pytest.raises(FileExistsError):
        stage_snapshot.unpack(archive, destination)


@pytest.mark.parametrize(
    ("entries", "message"),
    [
        ({**PAYLOAD, "extra": b""}, "exactly the three"),
        ({**PAYLOAD, "manifest.json": b"0" * (2**20)}, "manifest exceeds"),
    ],
)
def test_staging_validates_inventory_and_manifest_before_writing(
    tmp_path: Path, entries: dict[str, bytes], message: str
) -> None:
    archive = tmp_path / "certified.zip"
    destination = tmp_path / "staged"
    _write_archive(archive, entries)

    with pytest.raises(ValueError, match=message):
        stage_snapshot.unpack(archive, destination)

    assert not destination.exists()


def test_staging_checks_total_uncompressed_budget_before_extracting(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    archive = tmp_path / "certified.zip"
    destination = tmp_path / "staged"
    _write_archive(archive, PAYLOAD)
    entries = [ZipInfo(name) for name in PAYLOAD]
    next(entry for entry in entries if entry.filename == "postgres.dump").file_size = (
        2**31
    )
    monkeypatch.setattr(ZipFile, "infolist", lambda _: entries)

    with pytest.raises(ValueError, match="exceeds the native asset budget"):
        stage_snapshot.unpack(archive, destination)

    assert not destination.exists()
