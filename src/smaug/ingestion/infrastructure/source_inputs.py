"""Stream immutable CVM CSV and B3 COTAHIST inputs into MongoDB."""

from __future__ import annotations

import asyncio
import csv
import hashlib
import io
import re
import shutil
import tempfile
import zipfile
from collections.abc import Iterable, Iterator, Mapping
from datetime import UTC, date, datetime
from pathlib import Path
from typing import Any, BinaryIO

from pymongo import UpdateOne
from pymongo.asynchronous.collection import AsyncCollection
from pymongo.errors import BulkWriteError

from smaug.ingestion.domain.source_inputs import SourceInputArchive, SourceInputRow
from smaug.ingestion.infrastructure.models import (
    SOURCE_INPUT_ROW_IDENTITY,
    SourceInputArchiveDocument,
    SourceInputRowDocument,
)
from smaug.shared.artifacts import SourceArtifact

# CVM publishes text fields longer than the csv default of 128 KiB: the 2022 FRE has
# one of 211 thousand characters. The largest value a C long holds on Windows.
csv.field_size_limit(2**31 - 1)

_CVM = re.compile(r"(fca|fre|dfp|itr)_cia_aberta(?:_.*)?_(\d{4})\.csv", re.I)
_B3 = re.compile(r"COTAHIST[._]A(\d{4})(?:\.TXT)?", re.I)
_QUOTE_CODE = re.compile(r"[A-Z0-9]{4,12}")
_NON_SPOT_MARKETS = frozenset(
    {"012", "013", "017", "020", "030", "050", "060", "070", "080"}
)
_TAPE_FIELDS = {
    "TIPREG": (0, 2),
    "DATA": (2, 10),
    "CODBDI": (10, 12),
    "CODNEG": (12, 24),
    "TPMERC": (24, 27),
    "NOMRES": (27, 39),
    "ESPECI": (39, 49),
    "PREULT": (108, 121),
    "FATCOT": (210, 217),
    "CODISI": (230, 242),
    "DISMES": (242, 245),
}


class LocalSourceInputReader:
    """Read source facts losslessly; never read a derived JSON price cache."""

    def __init__(self, path: Path, *, artifact: SourceArtifact | None = None) -> None:
        self._path = path
        self._artifact = artifact
        self._counts: dict[str, int] = {}
        self._identity: SourceInputArchive | None = None
        self._snapshot: BinaryIO | None = None

    @property
    def archive(self) -> SourceInputArchive:
        """Identity from the last inspection, also available after closing."""
        if self._identity is None:
            raise ValueError("inspect the source before reading its identity")
        return self._identity

    async def inspect(self) -> SourceInputArchive:
        try:
            self._identity = await asyncio.to_thread(self._inspect)
            return self._identity
        except BaseException:
            self.close()
            raise

    def _inspect(self) -> SourceInputArchive:
        self.close()
        # Hash and parse one private disk snapshot. A mutable development ZIP
        # must never leave rows from changed bytes under an earlier artifact id.
        snapshot = tempfile.TemporaryFile(mode="w+b")
        self._snapshot = snapshot
        with self._path.open("rb") as raw:
            shutil.copyfileobj(raw, snapshot, length=1024 * 1024)
        byte_size = snapshot.tell()
        snapshot.seek(0)
        digest = hashlib.file_digest(snapshot, "sha256").hexdigest()
        if self._artifact is not None and digest != self._artifact.sha256:
            raise ValueError("source bytes do not match the acquisition identity")
        snapshot.seek(0)
        with zipfile.ZipFile(snapshot) as archive:
            names = archive.namelist()
            if len(names) != len(set(names)):
                raise ValueError("duplicate source archive members")
            identities = {
                (match[1].upper(), int(match[2]))
                for name in names
                if (match := _CVM.fullmatch(name))
            }
            tape = [(name, _B3.fullmatch(name)) for name in names]
            identities.update(("COTAHIST", int(match[1])) for _, match in tape if match)
            if len(identities) != 1:
                raise ValueError(f"unsupported or mixed source archive: {self._path}")
            dataset, year = identities.pop()
            if dataset == "COTAHIST" and sum(bool(m) for _, m in tape) != 1:
                raise ValueError("ambiguous COTAHIST members")
            if corrupt := archive.testzip():
                raise ValueError(f"corrupt source member: {corrupt}")
        source_url = (
            f"https://bvmf.bmfbovespa.com.br/InstDados/SerHist/COTAHIST_A{year}.ZIP"
            if dataset == "COTAHIST"
            else f"https://dados.cvm.gov.br/dados/CIA_ABERTA/DOC/{dataset}/DADOS/"
            f"{dataset.lower()}_cia_aberta_{year}.zip"
        )
        return SourceInputArchive(
            artifact_id=f"sha256:{digest}",
            sha256=digest,
            byte_size=byte_size,
            source_url=(self._artifact.source_url or source_url)
            if self._artifact
            else source_url,
            dataset=dataset,
            year=year,
            observed_at=datetime.now(UTC),
            acquisition="artifact_store" if self._artifact else "local_import",
            downloaded_at=self._artifact.downloaded_at if self._artifact else None,
            etag=self._artifact.etag if self._artifact else None,
            last_modified=self._artifact.last_modified if self._artifact else None,
        )

    def rows(self) -> Iterator[SourceInputRow]:
        if self._identity is None or self._snapshot is None:
            raise ValueError("inspect the source before reading rows")
        self._counts.clear()
        self._snapshot.seek(0)
        with self._snapshot as snapshot, zipfile.ZipFile(snapshot) as archive:
            for member in archive.namelist():
                if not (_CVM.fullmatch(member) or _B3.fullmatch(member)):
                    continue
                self._counts[member] = 0
                with archive.open(member) as raw:
                    stream = io.TextIOWrapper(raw, encoding="latin-1", newline="")
                    if _CVM.fullmatch(member):
                        values = self._csv_rows(stream)
                    else:
                        values = (
                            (fields, (), ())
                            for fields in self._tape_rows(stream, self._identity.year)
                        )
                    for ordinal, (fields, columns, cells) in enumerate(values, 1):
                        self._counts[member] = ordinal
                        yield SourceInputRow(member, ordinal, fields, columns, cells)

    def close(self) -> None:
        if self._snapshot is not None:
            self._snapshot.close()
            self._snapshot = None

    @staticmethod
    def _csv_rows(
        stream: io.TextIOBase,
    ) -> Iterator[tuple[dict[str, str], tuple[str, ...], tuple[str, ...]]]:
        reader = csv.reader(stream, delimiter=";")
        headers = next(reader, [])
        if not headers or len(headers) != len(set(headers)):
            raise ValueError("missing or duplicate CVM columns")
        for row in reader:
            # CVM publishes ragged rows too. Keep their exact cells, distinguishing
            # absent columns from declared empty strings and retaining extra cells.
            yield dict(zip(headers, row, strict=False)), tuple(headers), tuple(row)

    @staticmethod
    def _tape_rows(stream: io.TextIOBase, year: int) -> Iterator[dict[str, str]]:
        header_seen = False
        trailer_seen = False
        for count, line in enumerate(stream, 1):
            raw = line.rstrip("\r\n")
            record = _tape_layout(raw)
            kind = raw[:2]
            if record is None and (not header_seen or kind in {"00", "99"}):
                raise ValueError("invalid COTAHIST record")
            if trailer_seen or (not header_seen and kind != "00"):
                raise ValueError("invalid COTAHIST record order")
            if record is None:
                yield _rejected_tape_row(raw, "invalid_layout", year)
                continue
            if kind == "00":
                if header_seen or not record.startswith(f"00COTAHIST.{year}"):
                    raise ValueError("invalid COTAHIST header")
                header_seen = True
            if kind == "99":
                if not record.startswith(f"99COTAHIST.{year}"):
                    raise ValueError("invalid COTAHIST trailer")
                # Published 2025/2026 archives count quote records only; older
                # archives include header/trailer. Retain the declared bytes and
                # reconcile either exact convention against every physical row.
                if not record[31:42].isdigit() or int(record[31:42]) not in {
                    count,
                    count - 2,
                }:
                    raise ValueError("invalid COTAHIST record count")
                trailer_seen = True
            fields = {
                key: record[start:end] for key, (start, end) in _TAPE_FIELDS.items()
            }
            if fields["TIPREG"] == "01":
                reason = _quote_error(fields, year)
                if reason is not None:
                    yield _rejected_tape_row(raw, reason, year)
                    continue
            # Latin-1 maps each raw byte to a code point, even for UTF-8 inputs.
            if record != raw:
                fields["record_encoding"] = "utf-8"
            yield {**fields, "record": raw}
        if not header_seen or not trailer_seen:
            raise ValueError("incomplete COTAHIST archive")

    def member_counts(self) -> Mapping[str, int]:
        return dict(self._counts)


def _tape_layout(raw: str) -> str | None:
    if raw[:2] not in {"00", "01", "99"}:
        return None
    if len(raw) == 245:
        return raw
    if raw[:2] != "01" or len(raw) < 245 or raw.isascii():
        return None
    try:
        decoded = raw.encode("latin-1").decode("utf-8")
    except UnicodeDecodeError:
        return None
    # The issuer name and security description are the free-text fields. Keep
    # the other fields single-byte to avoid treating shifted bytes as a price.
    if len(decoded) == 245 and decoded[:27].isascii() and decoded[49:].isascii():
        return decoded
    return None


def _quote_error(fields: Mapping[str, str], year: int) -> str | None:
    try:
        if date.fromisoformat(fields["DATA"]).year != year:
            return "invalid_session"
    except ValueError:
        return "invalid_session"
    for field in ("PREULT", "FATCOT"):
        if not fields[field].isascii() or not fields[field].isdigit():
            return "invalid_price_or_quote_factor"
    if fields["TPMERC"] == "010" and int(fields["FATCOT"]) == 0:
        return "zero_quote_factor"
    return None


def _rejected_tape_row(raw: str, reason: str, year: int) -> dict[str, str]:
    fields = {"TIPREG": "rejected", "record": raw, "parse_error": reason}
    if not raw.startswith("01") or len(raw) < 27:
        return fields
    code, market = raw[12:24].rstrip(" "), raw[24:27]
    if not _QUOTE_CODE.fullmatch(code) or not market.isascii() or not market.isdigit():
        return fields
    fields.update(CODNEG=code, TPMERC=market)
    if market in _NON_SPOT_MARKETS:
        fields["price_relevance"] = "non_spot"
    try:
        if date.fromisoformat(raw[2:10]).year == year:
            fields["DATA"] = raw[2:10]
    except ValueError:
        pass
    return fields


class MongoSourceInputRepository:
    """Version rows by source bytes, parser, member and physical ordinal."""

    def __init__(
        self,
        archives: AsyncCollection[dict[str, Any]] | None = None,
        rows: AsyncCollection[dict[str, Any]] | None = None,
    ) -> None:
        # Driver documents are untyped public source payloads at this boundary.
        self._archives = archives
        self._rows = rows

    def _archive_collection(self) -> AsyncCollection[dict[str, Any]]:
        return (
            self._archives
            if self._archives is not None
            else SourceInputArchiveDocument.get_pymongo_collection()
        )

    def _row_collection(self) -> AsyncCollection[dict[str, Any]]:
        return (
            self._rows
            if self._rows is not None
            else SourceInputRowDocument.get_pymongo_collection()
        )

    @staticmethod
    def _key(archive: SourceInputArchive) -> dict[str, str]:
        return {
            "artifact_id": archive.artifact_id,
            "parser_version": archive.parser_version,
        }

    async def completed(self, archive: SourceInputArchive) -> bool:
        return await self._archive_collection().find_one(self._key(archive)) is not None

    async def cotahist_sessions(
        self, artifact_id: str, parser_version: str
    ) -> set[str]:
        sessions = await self._row_collection().distinct(
            "session",
            {
                "artifact_id": artifact_id,
                "parser_version": parser_version,
                "fields.TIPREG": {"$in": ["01", "rejected"]},
                "session": {"$type": "string"},
            },
        )
        return {str(session) for session in sessions}

    async def write_rows(
        self, archive: SourceInputArchive, rows: Iterable[SourceInputRow]
    ) -> None:
        collection = self._row_collection()
        insert_only = archive.dataset == "COTAHIST"
        batch_size = 10_000 if insert_only else 1_000
        archive_key = self._key(archive)
        pending: list[dict[str, object]] = []
        for row in rows:
            pending.append(
                {
                    **archive_key,
                    "member": row.member,
                    "ordinal": row.ordinal,
                    "dataset": archive.dataset,
                    "year": archive.year,
                    "fields": dict(row.fields),
                    "columns": list(row.columns),
                    "cells": list(row.cells),
                    "column_count_mismatch": len(row.columns) != len(row.cells),
                    "code": row.fields.get(
                        "CODNEG", row.fields.get("Codigo_Negociacao", "")
                    ).strip(),
                    "session": row.fields.get("DATA"),
                    "cnpj": row.fields.get(
                        "CNPJ_Companhia", row.fields.get("CNPJ_CIA")
                    ),
                }
            )
            if len(pending) == batch_size:
                await self._write_row_batch(
                    collection, pending, insert_only=insert_only
                )
                pending = []
        if pending:
            await self._write_row_batch(collection, pending, insert_only=insert_only)

    @staticmethod
    async def _write_row_batch(
        collection: AsyncCollection[dict[str, Any]],
        pending: list[dict[str, object]],
        *,
        insert_only: bool,
    ) -> None:
        if not insert_only:
            await collection.bulk_write(
                [
                    UpdateOne(
                        {key: row[key] for key in SOURCE_INPUT_ROW_IDENTITY},
                        {"$setOnInsert": row},
                        upsert=True,
                    )
                    for row in pending
                ],
                ordered=False,
            )
            return
        try:
            await collection.insert_many(pending, ordered=False)
        except BulkWriteError as exc:
            # A partial import can already hold rows with this immutable identity.
            details = exc.details or {}
            failures = details.get("writeErrors")
            identity = dict.fromkeys(SOURCE_INPUT_ROW_IDENTITY, 1)
            if (
                details.get("writeConcernErrors")
                or not failures
                or any(
                    failure.get("code") != 11000
                    or failure.get("keyPattern") != identity
                    for failure in failures
                )
            ):
                raise

    async def complete(
        self, archive: SourceInputArchive, member_counts: Mapping[str, int]
    ) -> None:
        rejections = (
            {
                "rejected_rows": archive.rejected_rows,
                "rejected_price_codes": list(archive.rejected_price_codes),
                "unscoped_price_rejection": archive.unscoped_price_rejection,
            }
            if archive.rejected_rows
            else {}
        )
        await self._archive_collection().update_one(
            self._key(archive),
            {
                "$setOnInsert": {
                    **self._key(archive),
                    "sha256": archive.sha256,
                    "byte_size": archive.byte_size,
                    "source_url": archive.source_url,
                    "dataset": archive.dataset,
                    "year": archive.year,
                    "observed_at": archive.observed_at,
                    "acquisition": archive.acquisition,
                    "downloaded_at": archive.downloaded_at,
                    "etag": archive.etag,
                    "last_modified": archive.last_modified,
                    "member_counts": dict(member_counts),
                    **rejections,
                    "validation": "zip-crc-and-lossless-row-layout-v1",
                    "price_basis": "as_traded"
                    if archive.dataset == "COTAHIST"
                    else None,
                }
            },
            upsert=True,
        )
