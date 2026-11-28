"""Inspect CVM's bounded catalog reads and bind materialization to that revision."""

import hashlib
import io
import zipfile
from datetime import date
from pathlib import Path
from unittest.mock import AsyncMock

import httpx
import pytest

from smaug.ingestion.domain.disclosures import (
    ArchiveRevision,
    DisclosureArchive,
    DisclosureEdition,
    DisclosureIssuer,
    DisclosurePeriod,
)
from smaug.ingestion.domain.ports import RawFetchResult
from smaug.ingestion.infrastructure.cvm_disclosures import (
    CvmDisclosureSource,
    CvmIdentitySource,
)
from smaug.shared.artifacts import SourceArtifact
from smaug.shared.errors import SourceMalformedError
from tests.test_cvm_source import _row, _statement_zip
from tests.test_mongo_source_readers import FrozenSources

ISSUER = DisclosureIssuer("123", "TEST3", "33.000.167/0001-01")
ARCHIVE = DisclosureArchive("ITR", 2026)
REFERENCE = DisclosurePeriod("123", "ITR", date(2026, 6, 30))
CATALOG = "CD_CVM;DT_REFER;VERSAO\n000123;2026-06-30;2\n"
MODIFIED = "Sat, 28 Nov 2026 11:00:00 GMT"


def _catalog_zip(csv: str) -> bytes:
    stream = io.BytesIO()
    with zipfile.ZipFile(stream, "w") as archive:
        archive.writestr(f"{ARCHIVE.name}.csv", csv.encode("latin-1"))
        archive.writestr("unused-statements.csv", b" " * 550_000)
    return stream.getvalue()


@pytest.mark.parametrize("weak_etag", [False, True])
async def test_catalog_reads_bounded_ranges_and_filters_to_target_cvm_codes(
    tmp_path: Path, weak_etag: bool
) -> None:
    data = _catalog_zip(
        CATALOG + "123;2026-06-30;1\n123;2026-06-30;2\n999;2026-06-30;5\n"
    )
    etag = 'W/"new"' if weak_etag else '"new"'
    revision = ArchiveRevision(etag, MODIFIED)
    ranges: list[tuple[int, int]] = []

    def respond(request: httpx.Request) -> httpx.Response:
        assert request.url.path.endswith(f"/ITR/DADOS/{ARCHIVE.name}.zip")
        assert request.headers["accept-encoding"] == "identity"
        if request.method == "HEAD":
            if weak_etag:
                assert request.headers["if-modified-since"] == MODIFIED
            else:
                assert request.headers["if-none-match"] == '"prior"'
            return httpx.Response(
                200,
                headers={
                    "content-length": str(len(data)),
                    "etag": etag,
                    "last-modified": MODIFIED,
                },
            )
        first, last = map(
            int, request.headers["range"].removeprefix("bytes=").split("-")
        )
        assert last - first < 128 * 1024
        if weak_etag:
            assert request.headers["if-unmodified-since"] == MODIFIED
        else:
            assert request.headers["if-match"] == etag
        ranges.append((first, last))
        return httpx.Response(
            206,
            headers={"content-range": f"bytes {first}-{last}/{len(data)}"},
            content=data[first : last + 1],
        )

    store = AsyncMock()
    prior = (
        ArchiveRevision(last_modified=MODIFIED)
        if weak_etag
        else ArchiveRevision('"prior"')
    )
    with httpx.Client(transport=httpx.MockTransport(respond)) as catalog:
        async with httpx.AsyncClient() as http:
            source = CvmDisclosureSource(
                catalog, http, store, (ISSUER,), cache_dir=str(tmp_path)
            )
            edition = await source.inspect(ARCHIVE, prior)

    assert edition == DisclosureEdition(revision, {REFERENCE: (1, 2)})
    assert 1 < len(ranges) < 5
    assert sum(last - first + 1 for first, last in ranges) < len(data)
    store.acquire.assert_not_awaited()


@pytest.mark.parametrize("status", [304, 404])
async def test_catalog_returns_no_work_when_absent_or_unchanged(
    tmp_path: Path, status: int
) -> None:
    prior = ArchiveRevision('"prior"')

    def respond(request: httpx.Request) -> httpx.Response:
        assert request.method == "HEAD"
        return httpx.Response(status)

    with httpx.Client(transport=httpx.MockTransport(respond)) as catalog:
        async with httpx.AsyncClient() as http:
            source = CvmDisclosureSource(
                catalog, http, AsyncMock(), (ISSUER,), cache_dir=str(tmp_path)
            )
            edition = await source.inspect(ARCHIVE, prior)
    assert edition == DisclosureEdition(prior if status == 304 else None, {})


@pytest.mark.parametrize(
    ("csv", "mode", "expected"),
    [
        (CATALOG, "no-validator", "lacks a length or revision validator"),
        (CATALOG, "moved", "changed or range was not honored"),
        (CATALOG, "truncated", "range was truncated"),
        ("outro;campo\n1;2\n", "normal", "lacks filing keys"),
        (
            "CD_CVM;DT_REFER;VERSAO\n123;2025-06-30;2\n",
            "normal",
            "invalid CVM disclosure key",
        ),
    ],
)
async def test_catalog_rejects_invalid_source_evidence(
    tmp_path: Path, csv: str, mode: str, expected: str
) -> None:
    data = _catalog_zip(csv)

    def respond(request: httpx.Request) -> httpx.Response:
        if request.method == "HEAD":
            headers = {"content-length": str(len(data))}
            if mode != "no-validator":
                headers["etag"] = '"new"'
            return httpx.Response(200, headers=headers)
        if mode == "moved":
            return httpx.Response(412)
        first, last = map(
            int, request.headers["range"].removeprefix("bytes=").split("-")
        )
        return httpx.Response(
            206,
            headers={"content-range": f"bytes {first}-{last}/{len(data)}"},
            content=data[first : last + (mode != "truncated")],
        )

    with httpx.Client(transport=httpx.MockTransport(respond)) as catalog:
        async with httpx.AsyncClient() as http:
            source = CvmDisclosureSource(
                catalog, http, AsyncMock(), (ISSUER,), cache_dir=str(tmp_path)
            )
            with pytest.raises(SourceMalformedError, match=expected):
                await source.inspect(ARCHIVE, None)


@pytest.mark.parametrize("missing_member", [False, True])
async def test_changed_fca_materializes_the_exact_catalog_revision(
    tmp_path: Path, missing_member: bool
) -> None:
    archive = DisclosureArchive("FCA", 2026)
    period = DisclosurePeriod("123", "FCA", date(2026, 6, 30))
    path = tmp_path / f"{archive.name}.zip"
    with zipfile.ZipFile(path, "w") as bundle:
        bundle.writestr(f"{archive.name}.csv", CATALOG)
        bundle.writestr(
            "fca_cia_aberta_geral_2026.csv", "Codigo_CVM;Nome_Empresarial\n123;ACME\n"
        )
        if not missing_member:
            bundle.writestr(
                "fca_cia_aberta_valor_mobiliario_2026.csv", "Codigo_Negociacao\nTEST3\n"
            )

    pinned = FrozenSources()
    revision = ArchiveRevision('"approved"')
    catalog = AsyncMock(spec=CvmDisclosureSource)
    catalog.inspect.return_value = DisclosureEdition(revision, {period: (2,)})
    store = AsyncMock()
    digest = hashlib.sha256(path.read_bytes()).hexdigest()
    store.acquire.return_value = SourceArtifact(
        f"sha256:{digest}", digest, path.stat().st_size, path, etag='"other"'
    )
    admit = AsyncMock(return_value=True)
    begin = AsyncMock()
    reader = CvmIdentitySource(
        catalog, pinned.reader(), store, admit, begin_materialization=begin
    )

    with pytest.raises(SourceMalformedError, match="changed after reading its catalog"):
        await reader.refresh_identity(archive, None)

    store.acquire.return_value = SourceArtifact(
        f"sha256:{digest}", digest, path.stat().st_size, path, etag=revision.etag
    )
    if missing_member:
        with pytest.raises(SourceMalformedError, match="identity members missing"):
            await reader.refresh_identity(archive, None)
        begin.assert_not_awaited()
        admit.assert_not_awaited()
    else:
        assert await reader.refresh_identity(archive, None) == revision
        begin.assert_awaited_once_with(archive)
        admit.assert_awaited_once()
        admitted = admit.await_args.args[0]
        await admitted.inspect()
        try:
            assert any(
                row.fields.get("Codigo_Negociacao") == "TEST3"
                for row in admitted.rows()
            )
        finally:
            admitted.close()
        await pinned.add(path)
        reader = CvmIdentitySource(catalog, pinned.reader(), store, admit)
        assert await reader.refresh_identity(archive, revision) == revision
        assert store.acquire.await_count == 2


async def test_dfp_read_uses_only_the_versions_requested_from_the_certified_archive(
    tmp_path: Path,
) -> None:
    archive = DisclosureArchive("DFP", 2025)
    period = DisclosurePeriod(ISSUER.code, "DFP", date(2025, 12, 31))
    path = tmp_path / f"{archive.name}.zip"
    _statement_zip(
        path,
        {
            "dfp_cia_aberta_BPA_con_2025.csv": [
                _row("000123", "2025-12-31", "1", "1", "100"),
                _row("000123", "2025-12-31", "2", "1", "150"),
            ],
        },
    )
    revision = ArchiveRevision('"approved"')
    store = AsyncMock()
    store.acquire.return_value = SourceArtifact(
        "fixture", "checksum", path.stat().st_size, path, etag=revision.etag
    )
    edition = DisclosureEdition(revision, {period: (1, 2)})
    with httpx.Client() as catalog:
        async with httpx.AsyncClient() as http:
            source = CvmDisclosureSource(
                catalog, http, store, (ISSUER,), cache_dir=str(tmp_path)
            )
            batch = await source.read(archive, edition, {period: (2,)})
            assert not batch.issuer_errors
            (selected,) = batch.rows[period]
            assert selected.cvm_code == ISSUER.code
            assert selected.module == "BPA"
            assert selected.request["version"] == 2

            fre = DisclosureArchive("FRE", 2025)
            readers = await source._readers(fre, edition, [ISSUER])
            assert set(readers) == {
                "CAPITAL",
                "CAPITAL_EVENT",
                "FREE_FLOAT",
                "SHAREHOLDER_POSITION",
                "TAG_ALONG",
            }
            with pytest.raises(ValueError, match="lossless registry mirror"):
                await source._readers(DisclosureArchive("FCA", 2025), edition, [ISSUER])


async def test_malformed_statement_isolated_to_its_own_issuer(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    other = DisclosureIssuer("456", "BADX3", "55.000.111/0001-01")
    other_period = DisclosurePeriod(other.code, "ITR", REFERENCE.reference)
    valid = RawFetchResult(
        module="BPA",
        source="cvm",
        http_status=200,
        cvm_code=ISSUER.code,
        payload={},
        request={"Data_Referencia": "2026-06-30", "Versao": "2"},
    )
    malformed = RawFetchResult(
        module="BPA",
        source="cvm",
        http_status=200,
        cvm_code=other.code,
        payload={},
        request={"reference_date": "invalid", "version": 2},
    )
    reader = AsyncMock()
    reader.fetch.side_effect = [[valid], [malformed]]
    with httpx.Client() as catalog:
        async with httpx.AsyncClient() as http:
            source = CvmDisclosureSource(
                catalog, http, AsyncMock(), (ISSUER, other), cache_dir=str(tmp_path)
            )
            monkeypatch.setattr(
                source, "_readers", AsyncMock(return_value={"BPA": reader})
            )
            batch = await source.read(
                ARCHIVE,
                DisclosureEdition(None, {}),
                {REFERENCE: (2,), other_period: (2,)},
            )

    assert batch.rows == {REFERENCE: [valid], other_period: []}
    assert set(batch.issuer_errors) == {other.code}
    assert "ValueError" in batch.issuer_errors[other.code]
