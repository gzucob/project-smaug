"""Raw input admission, resumability and price/identity source parity."""

import hashlib
import io
import os
import zipfile
from collections.abc import Iterable, Mapping
from dataclasses import replace
from pathlib import Path
from unittest.mock import AsyncMock
from uuid import uuid4

import pytest
from beanie import init_beanie
from pymongo import AsyncMongoClient
from pymongo.errors import BulkWriteError, DuplicateKeyError

from smaug.analysis.infrastructure.b3_prices import _reduce
from smaug.analysis.infrastructure.mongo_incremental import MongoRefreshInputs
from smaug.entrypoints import cli
from smaug.ingestion.application.source_inputs import (
    MirrorSourceInputs,
    SyncCotahistUseCase,
)
from smaug.ingestion.domain.source_inputs import SourceInputArchive, SourceInputRow
from smaug.ingestion.infrastructure.models import (
    SourceInputArchiveDocument,
    SourceInputRowDocument,
)
from smaug.ingestion.infrastructure.source_inputs import (
    LocalSourceInputReader,
    MongoSourceInputRepository,
)
from smaug.shared.artifacts import SourceArtifact
from smaug.shared.source_inputs import SYNC_RUN_PREFIX, MongoSourceInputs


class MemoryInputs:
    def __init__(self) -> None:
        self.archives: dict[tuple[str, str], Mapping[str, int]] = {}
        self.latest_archive: SourceInputArchive | None = None
        self.rows: dict[tuple[str, str, str, int], SourceInputRow] = {}
        self.interrupt_after: int | None = None

    async def completed(self, archive: SourceInputArchive) -> bool:
        return (archive.artifact_id, archive.parser_version) in self.archives

    async def write_rows(
        self, archive: SourceInputArchive, rows: Iterable[SourceInputRow]
    ) -> None:
        for count, row in enumerate(rows, 1):
            self.rows.setdefault(
                (archive.artifact_id, archive.parser_version, row.member, row.ordinal),
                row,
            )
            if count == self.interrupt_after:
                raise RuntimeError("interrupted")

    async def complete(
        self, archive: SourceInputArchive, member_counts: Mapping[str, int]
    ) -> None:
        self.archives[(archive.artifact_id, archive.parser_version)] = member_counts
        self.latest_archive = archive


def make_archive(path: Path, members: Mapping[str, str]) -> Path:
    with zipfile.ZipFile(path, "w") as archive:
        for name, text in members.items():
            archive.writestr(name, text.encode("latin-1"))
    return path


def tape_archive(tmp_path: Path) -> Path:
    lines = Path("tests/fixtures/cotahist_sample.txt").read_text().splitlines()
    # The fixture samples an official file: update its trailer to the sample size.
    lines[-1] = lines[-1][:31] + f"{len(lines):011d}" + lines[-1][42:]
    return make_archive(
        tmp_path / "COTAHIST_A2015.ZIP",
        {
            "COTAHIST_A2015.TXT": "\n".join(lines) + "\n",
        },
    )


@pytest.mark.skipif(
    not os.environ.get("SMAUG_TEST_MONGO_URI"),
    reason="Set SMAUG_TEST_MONGO_URI to test COTAHIST bulk insert recovery",
)
async def test_cotahist_insert_resumes_full_batches_and_rejects_other_duplicates(
    tmp_path: Path,
) -> None:
    reader = LocalSourceInputReader(tape_archive(tmp_path))
    archive = await reader.inspect()
    reader.close()
    name = f"cotahist_insert_test_{uuid4().hex}"
    async with AsyncMongoClient(os.environ["SMAUG_TEST_MONGO_URI"]) as client:
        database = client[name]
        collection = database["source_input_rows"]
        repository = MongoSourceInputRepository(
            database["source_input_archives"], collection
        )
        template = SourceInputRow(
            "COTAHIST_A2015.TXT", 1, {"TIPREG": "01", "CODNEG": "PETR4"}
        )
        try:
            await collection.create_indexes(SourceInputRowDocument.Settings.indexes)
            await repository.write_rows(
                archive, (replace(template, ordinal=i) for i in range(1, 10_002))
            )
            first = await collection.find_one({"ordinal": 1})
            assert first is not None
            await repository.write_rows(
                archive, (replace(template, ordinal=i) for i in range(1, 10_004))
            )
            assert await collection.count_documents({}) == 10_003
            assert await collection.find_one({"ordinal": 1}) == first
            assert not await repository.completed(archive)

            await collection.create_index("ordinal", unique=True)
            unrelated_archive = replace(archive, artifact_id=f"sha256:{'f' * 64}")
            with pytest.raises(BulkWriteError):
                await repository.write_rows(unrelated_archive, [template])
        finally:
            await client.drop_database(name)


@pytest.mark.skipif(
    not os.environ.get("SMAUG_TEST_MONGO_URI"),
    reason="Set SMAUG_TEST_MONGO_URI to test incremental FCA and filing checkpoints",
)
async def test_refresh_scope_reconciles_amended_fca_and_new_published_filings(
    tmp_path: Path,
) -> None:
    name = f"incremental_test_{uuid4().hex}"
    async with AsyncMongoClient(os.environ["SMAUG_TEST_MONGO_URI"]) as client:
        database = client[name]
        await init_beanie(
            database=database,
            document_models=[SourceInputArchiveDocument, SourceInputRowDocument],
        )
        mirror = MirrorSourceInputs(MongoSourceInputRepository())
        inputs = MongoRefreshInputs(database)
        path = tmp_path / "fca_cia_aberta_2026.zip"

        def fca(renamed_ticker: str, *, reverse: bool) -> LocalSourceInputReader:
            companies = [
                "000123;33.000.167/0001-01;Companhia A",
                "000456;55.000.111/0001-01;Companhia B",
            ]
            securities = [
                f"33.000.167/0001-01;{renamed_ticker}",
                "55.000.111/0001-01;OTRO3",
            ]
            if reverse:
                companies.reverse()
                securities.reverse()
            general_header = "Codigo_CVM;CNPJ_Companhia;Nome_Empresarial\n"
            security_header = "CNPJ_Companhia;Codigo_Negociacao\n"
            make_archive(
                path,
                {
                    "fca_cia_aberta_geral_2026.csv": general_header
                    + "\n".join(companies),
                    "fca_cia_aberta_valor_mobiliario_2026.csv": security_header
                    + "\n".join(securities),
                },
            )
            return LocalSourceInputReader(path)

        try:
            await mirror.execute(fca("OLDX3", reverse=False))
            await database.raw_ingestions.insert_one(
                {"run_id": SYNC_RUN_PREFIX + "first", "cvm_code": "111"}
            )
            before = await inputs.checkpoint()
            await mirror.execute(fca("NEWX3", reverse=True))
            await database.raw_ingestions.insert_many(
                [
                    {"run_id": "manual-import", "cvm_code": "999"},
                    {"run_id": SYNC_RUN_PREFIX + "next", "cvm_code": "222"},
                ]
            )
            current = await inputs.checkpoint()
            await database.raw_ingestions.insert_one(
                {"run_id": SYNC_RUN_PREFIX + "future", "cvm_code": "333"}
            )

            scope = await inputs.changes(before, current)
            assert scope.issuers == frozenset({"123", "222"})
            assert not scope.compare_prices
            assert not (await inputs.changes(current, current)).issuers
        finally:
            await client.drop_database(name)


async def test_raw_tape_preserves_all_price_and_succession_evidence(
    tmp_path: Path,
) -> None:
    path = tape_archive(tmp_path)
    reader = LocalSourceInputReader(path)
    archive = await reader.inspect()
    rows = list(reader.rows())
    assert archive.dataset == "COTAHIST"
    assert archive.artifact_id == f"sha256:{archive.sha256}"
    assert archive.byte_size == path.stat().st_size
    with zipfile.ZipFile(path) as source:
        source_lines = source.read("COTAHIST_A2015.TXT").decode("latin-1").splitlines()
    assert [row.fields["record"] for row in rows] == source_lines
    spot = [row for row in rows if row.fields["TPMERC"] == "010"]
    assert {row.fields["CODNEG"].strip() for row in spot} == set(_reduce(path))
    cegr = [row.fields for row in spot if row.fields["CODNEG"].strip() == "CEGR3"]
    # A quote factor of 1000 remains 1000; no restatement or dividend adjustment.
    assert cegr[0]["FATCOT"] == "0001000"
    assert cegr[0]["DISMES"] != cegr[1]["DISMES"]
    assert cegr[0]["PREULT"] == source_lines[-3][108:121]
    assert cegr[0]["CODISI"] == source_lines[-3][230:242]
    assert rows[0].fields["TIPREG"] == "00"
    assert rows[-1].fields["TIPREG"] == "99"
    restored = tmp_path / "restored" / "COTAHIST_A2015.ZIP"
    restored.parent.mkdir()
    make_archive(
        restored,
        {
            rows[0].member: "\n".join(row.fields["record"] for row in rows) + "\n",
        },
    )
    # Reconcile every price, session, rights and identity transition the existing
    # analysis derives, using only the persisted representation's source facts.
    assert _reduce(restored) == _reduce(path)


async def test_idempotent_replay_resume_and_republication(tmp_path: Path) -> None:
    path = tape_archive(tmp_path)
    original = path.read_bytes()
    repository = MemoryInputs()
    use_case = MirrorSourceInputs(repository)
    repository.interrupt_after = 3
    with pytest.raises(RuntimeError, match="interrupted"):
        await use_case.execute(LocalSourceInputReader(path))
    assert not repository.archives
    repository.interrupt_after = None
    assert await use_case.execute(LocalSourceInputReader(path))
    count = len(repository.rows)
    assert not await use_case.execute(LocalSourceInputReader(path))
    assert len(repository.rows) == count
    assert path.read_bytes() == original
    # A republication under the same filename is a new immutable version.
    with zipfile.ZipFile(path) as archive:
        text = archive.read("COTAHIST_A2015.TXT").decode("latin-1")
    make_archive(path, {"COTAHIST_A2015.TXT": text.replace("PETROBRAS", "PETROBRAX")})
    assert await use_case.execute(LocalSourceInputReader(path))
    assert len(repository.archives) == 2
    assert len(repository.rows) == 2 * count


async def test_price_sync_rechecks_snapshot_year_and_recovers_offline_years(
    tmp_path: Path,
) -> None:
    base = tape_archive(tmp_path)
    with zipfile.ZipFile(base) as source:
        original = source.read("COTAHIST_A2015.TXT").decode("latin-1")

    class PublishedTapes:
        def __init__(self) -> None:
            self.requests: list[tuple[str, int]] = []

        async def acquire(self, dataset: str, year: int) -> LocalSourceInputReader:
            self.requests.append((dataset, year))
            path = tmp_path / f"publication-{year}.zip"
            lines = original.splitlines()
            for index, line in enumerate(lines):
                year_start = 2 if line.startswith("01") else 11
                lines[index] = line[:year_start] + str(year) + line[year_start + 4 :]
            if not path.exists():
                make_archive(path, {f"COTAHIST_A{year}.TXT": "\n".join(lines)})
            return LocalSourceInputReader(path)

    source = PublishedTapes()
    repository = MemoryInputs()
    sync = SyncCotahistUseCase(source, MirrorSourceInputs(repository))
    previous = AsyncMock(return_value={original.splitlines()[1][2:10]})
    mirrored = dict.fromkeys(range(1986, 2016), previous)
    await sync.execute(mirrored, through=2017)
    assert source.requests == [("COTAHIST", year) for year in range(2015, 2018)]
    assert len(repository.archives) == 3
    previous.assert_awaited_once()

    source.requests.clear()
    previous.reset_mock()
    await sync.execute(dict.fromkeys(range(1986, 2018), previous), through=2017)
    assert source.requests == [("COTAHIST", 2017)]
    assert len(repository.archives) == 3
    previous.assert_not_awaited()


async def test_price_sync_rejects_an_annual_publication_that_loses_a_session(
    tmp_path: Path,
) -> None:
    repository = MemoryInputs()
    mirror = MirrorSourceInputs(repository)
    path = tape_archive(tmp_path)
    with pytest.raises(ValueError, match="omits mirrored sessions"):
        await mirror.execute(
            LocalSourceInputReader(path),
            expected=("COTAHIST", 2015),
            previous_sessions=AsyncMock(return_value={"20151231"}),
        )
    assert not repository.archives


async def test_fca_retains_versions_names_security_classes_and_empty_values(
    tmp_path: Path,
) -> None:
    path = make_archive(
        tmp_path / "hash.zip",
        {
            "fca_cia_aberta_geral_2026.csv": (
                "CNPJ_Companhia;Codigo_CVM;Nome_Empresarial;Versao\n"
                "00.000.000/0001-00;123;Companhia Antiga;1\n"
                "00.000.000/0001-00;123;Companhia Nova;2\n"
            ),
            "fca_cia_aberta_valor_mobiliario_2026.csv": (
                "CNPJ_Companhia;Codigo_Negociacao;Valor_Mobiliario;Mercado\n"
                "00.000.000/0001-00;AAAA3;Ações Ordinárias;Bolsa\n"
                "00.000.000/0001-00;BBBB4;Ações Preferenciais;\n"
            ),
        },
    )
    reader = LocalSourceInputReader(path)
    metadata = await reader.inspect()
    rows = list(reader.rows())
    assert metadata.year == 2026
    assert [row.fields.get("Nome_Empresarial") for row in rows[:2]] == [
        "Companhia Antiga",
        "Companhia Nova",
    ]
    assert rows[-1].fields["Mercado"] == ""
    assert rows[-1].fields["Valor_Mobiliario"] == "Ações Preferenciais"
    assert sum(reader.member_counts().values()) == 4


@pytest.mark.parametrize(
    "text",
    [
        "short\n",
        "01" + " " * 243 + "\n",
    ],
)
async def test_invalid_tape_never_gets_admitted(tmp_path: Path, text: str) -> None:
    path = make_archive(tmp_path / "bad.zip", {"COTAHIST_A2026.TXT": text})
    repository = MemoryInputs()
    with pytest.raises(ValueError, match="[Ii]nvalid"):
        await MirrorSourceInputs(repository).execute(LocalSourceInputReader(path))
    assert not repository.archives


async def test_cotahist_recovers_utf8_name_and_preserves_the_original_bytes(
    tmp_path: Path,
) -> None:
    path = tape_archive(tmp_path)
    with zipfile.ZipFile(path) as source:
        lines = source.read("COTAHIST_A2015.TXT").splitlines()
    original = lines[1]
    lines[1] = original[:27] + "FROTA OCEÂNI".encode() + original[39:]
    with zipfile.ZipFile(path, "w") as source:
        source.writestr("COTAHIST_A2015.TXT", b"\n".join(lines) + b"\n")
    repository = MemoryInputs()

    assert await MirrorSourceInputs(repository).execute(LocalSourceInputReader(path))
    stored = list(repository.rows.values())[1].fields
    assert len(lines[1]) == 246
    assert stored["record"].encode("latin-1") == lines[1]
    assert stored["record_encoding"] == "utf-8"
    assert stored["NOMRES"] == "FROTA OCEÂNI"
    assert stored["PREULT"].encode() == original[108:121]
    assert stored["DISMES"].encode() == original[242:245]


async def test_cotahist_records_an_unreadable_quote_and_continues(
    tmp_path: Path,
) -> None:
    path = tape_archive(tmp_path)
    with zipfile.ZipFile(path) as source:
        lines = source.read("COTAHIST_A2015.TXT").decode("latin-1").splitlines()
    lines[1] = lines[1][:27] + "é" + lines[1][27:]
    lines[2] = lines[2][:108] + "X" + lines[2][109:]
    make_archive(path, {"COTAHIST_A2015.TXT": "\n".join(lines) + "\n"})
    repository = MemoryInputs()

    assert await MirrorSourceInputs(repository).execute(LocalSourceInputReader(path))
    rows = list(repository.rows.values())
    assert [row.fields["record"] for row in rows] == lines
    assert [rows[i].fields["parse_error"] for i in (1, 2)] == [
        "invalid_layout",
        "invalid_price_or_quote_factor",
    ]
    assert rows[3].fields["TIPREG"] == "01"
    archive = repository.latest_archive
    assert archive is not None
    assert archive.rejected_rows == 2
    assert archive.rejected_price_codes == tuple(
        sorted({s[12:24].strip() for s in lines[1:3]})
    )
    assert not archive.unscoped_price_rejection


@pytest.mark.parametrize("market", ["010", "070"])
async def test_zero_quote_factor_is_preserved_only_outside_spot_market(
    tmp_path: Path, market: str
) -> None:
    path = tape_archive(tmp_path)
    with zipfile.ZipFile(path) as source:
        lines = source.read("COTAHIST_A2015.TXT").decode("latin-1").splitlines()
    lines[1] = lines[1][:24] + market + lines[1][27:210] + "0000000" + lines[1][217:]
    make_archive(path, {"COTAHIST_A2015.TXT": "\n".join(lines) + "\n"})
    repository = MemoryInputs()
    reader = LocalSourceInputReader(path)
    assert await MirrorSourceInputs(repository).execute(reader)
    rows = list(repository.rows.values())
    if market == "010":
        assert rows[1].fields["parse_error"] == "zero_quote_factor"
        assert rows[1].fields["TIPREG"] == "rejected"
    else:
        assert rows[1].fields["FATCOT"] == "0000000"
    assert rows[1].fields["record"] == lines[1]
    assert sum(reader.member_counts().values()) == len(lines)


@pytest.mark.parametrize("problem", ["missing_trailer", "record_count"])
async def test_incomplete_or_inconsistent_tape_is_not_admitted(
    tmp_path: Path,
    problem: str,
) -> None:
    path = tape_archive(tmp_path)
    with zipfile.ZipFile(path) as source:
        lines = source.read("COTAHIST_A2015.TXT").decode("latin-1").splitlines()
    if problem == "missing_trailer":
        lines.pop()
    else:
        lines[-1] = lines[-1][:31] + "00000000001" + lines[-1][42:]
    make_archive(path, {"COTAHIST_A2015.TXT": "\n".join(lines) + "\n"})
    repository = MemoryInputs()
    with pytest.raises(ValueError, match="incomplete|invalid"):
        await MirrorSourceInputs(repository).execute(LocalSourceInputReader(path))
    assert not repository.archives


@pytest.mark.parametrize("delta", [0, -2, -1, 1, 2, -3])
async def test_trailer_reconciles_exact_inclusive_or_quote_only_count(
    tmp_path: Path, delta: int
) -> None:
    path = tape_archive(tmp_path)
    with zipfile.ZipFile(path) as source:
        lines = source.read("COTAHIST_A2015.TXT").decode("latin-1").splitlines()
    declared = len(lines) + delta
    lines[-1] = lines[-1][:31] + f"{declared:011d}" + lines[-1][42:]
    make_archive(path, {"COTAHIST_A2015.TXT": "\n".join(lines) + "\n"})
    repository = MemoryInputs()
    reader = LocalSourceInputReader(path)
    if delta in {0, -2}:
        assert await MirrorSourceInputs(repository).execute(reader)
        assert sum(reader.member_counts().values()) == len(lines)
        assert list(repository.rows.values())[-1].fields["record"] == lines[-1]
    else:
        with pytest.raises(ValueError, match="invalid COTAHIST record count"):
            await MirrorSourceInputs(repository).execute(reader)
        assert not repository.archives


async def test_ragged_cvm_rows_preserve_missing_columns_and_extra_cells(
    tmp_path: Path,
) -> None:
    path = make_archive(
        tmp_path / "bad.zip",
        {
            "fca_cia_aberta_geral_2026.csv": "CNPJ;Nome\n123;Nome;extra\n456\n789;\n",
        },
    )
    repository = MemoryInputs()
    assert await MirrorSourceInputs(repository).execute(LocalSourceInputReader(path))
    rows = list(repository.rows.values())
    assert rows[0].columns == ("CNPJ", "Nome")
    assert rows[0].cells == ("123", "Nome", "extra")
    assert "Nome" not in rows[1].fields
    assert rows[1].cells == ("456",)
    assert rows[2].fields["Nome"] == ""


async def test_rejects_unknown_and_mixed_archives(tmp_path: Path) -> None:
    for members in (
        {"cached.json": "{}"},
        {"fca_cia_aberta_geral_2026.csv": "A\n", "dfp_cia_aberta_2025.csv": "A\n"},
    ):
        path = make_archive(tmp_path / "bad.zip", members)
        with pytest.raises(ValueError, match="unsupported or mixed"):
            await LocalSourceInputReader(path).inspect()


async def test_source_changes_do_not_mix_captured_archive_versions(
    tmp_path: Path,
) -> None:
    path = tape_archive(tmp_path)
    reader = LocalSourceInputReader(path)
    metadata = await reader.inspect()
    with path.open("ab") as stream:
        stream.write(b"changed")
    rows = list(reader.rows())
    reader.close()
    assert rows[-1].fields["TIPREG"] == "99"
    new_reader = LocalSourceInputReader(path)
    changed = await new_reader.inspect()
    new_reader.close()
    assert metadata.artifact_id != changed.artifact_id


async def test_parser_version_is_part_of_admission_identity(tmp_path: Path) -> None:
    reader = LocalSourceInputReader(tape_archive(tmp_path))
    archive = await reader.inspect()
    repository = MemoryInputs()
    await repository.complete(archive, {})
    assert await repository.completed(archive)
    assert not await repository.completed(replace(archive, parser_version="v2"))
    reader.close()


def test_invalid_csv_column_names_are_rejected() -> None:
    with pytest.raises(ValueError, match="duplicate"):
        list(LocalSourceInputReader._csv_rows(io.StringIO("A;A\n1;2\n")))


@pytest.mark.skipif(
    not os.environ.get("SMAUG_TEST_MONGO_URI"),
    reason="Set SMAUG_TEST_MONGO_URI to test source inputs in an isolated database",
)
async def test_mongo_admission_bulk_resume_indexes_and_source_versions(
    tmp_path: Path,
) -> None:
    client = AsyncMongoClient(os.environ["SMAUG_TEST_MONGO_URI"])
    database = client["source_inputs_test_" + uuid4().hex]
    try:
        await init_beanie(
            database=database,
            document_models=[
                SourceInputArchiveDocument,
                SourceInputRowDocument,
            ],
        )
        repository = MongoSourceInputRepository()
        use_case = MirrorSourceInputs(repository)
        path = tape_archive(tmp_path)
        original = path.read_bytes()
        reader = LocalSourceInputReader(path)
        metadata = await reader.inspect()
        assert await use_case.execute(reader)
        count = await database.source_input_rows.count_documents({})
        assert not await use_case.execute(LocalSourceInputReader(path))
        assert await database.source_input_rows.count_documents({}) == count
        assert path.read_bytes() == original
        saved = await database.source_input_rows.find_one({"code": "CEGR3"})
        assert saved is not None
        assert saved["fields"]["FATCOT"] == "0001000"
        admitted = await database.source_input_archives.find_one({})
        assert admitted is not None
        assert admitted["price_basis"] == "as_traded"
        assert admitted["sha256"] == metadata.sha256
        with pytest.raises(DuplicateKeyError):
            await database.source_input_rows.insert_one(
                {key: value for key, value in saved.items() if key != "_id"}
            )

        # Simulate an interruption after the first committed bulk of 1000 rows.
        csv_path = make_archive(
            tmp_path / "fca.zip",
            {
                "fca_cia_aberta_geral_2026.csv": "Codigo_CVM;Nome_Empresarial\n"
                + "123;Companhia\n" * 1005,
            },
        )
        csv_reader = LocalSourceInputReader(csv_path)
        csv_metadata = await csv_reader.inspect()
        rows = list(csv_reader.rows())
        await repository.write_rows(csv_metadata, rows[:1000])
        assert not await repository.completed(csv_metadata)
        assert await use_case.execute(LocalSourceInputReader(csv_path))
        assert (
            await database.source_input_rows.count_documents(
                {
                    "artifact_id": csv_metadata.artifact_id,
                }
            )
            == 1005
        )
        assert not await use_case.execute(LocalSourceInputReader(csv_path))

        # Same filename, amended public bytes; both source versions survive.
        make_archive(
            csv_path,
            {
                "fca_cia_aberta_geral_2026.csv": (
                    "Codigo_CVM;Nome_Empresarial\n123;Nova\n"
                ),
            },
        )
        assert await use_case.execute(LocalSourceInputReader(csv_path))
        assert await database.source_input_archives.count_documents({}) == 3
        assert await database.source_input_rows.count_documents({}) == count + 1006

        # A rejected record stays in the tracked revision and contributes to
        # physical coverage without reaching the price reducer.
        changes = MongoRefreshInputs(database)
        before = await changes.checkpoint()
        with zipfile.ZipFile(path) as source:
            lines = source.read("COTAHIST_A2015.TXT").decode("latin-1").splitlines()
        code = lines[1][12:24].strip()
        lines[1] = lines[1][:108] + "X" + lines[1][109:]
        make_archive(path, {"COTAHIST_A2015.TXT": "\n".join(lines) + "\n"})
        assert await use_case.execute(LocalSourceInputReader(path))
        current = await changes.checkpoint()
        scope = await changes.changes(before, current)
        assert scope.compare_prices
        assert scope.rejected_price_codes == frozenset({code})
        assert not scope.unscoped_price_rejection
        inputs = MongoSourceInputs(
            database.source_input_archives, database.source_input_rows
        )
        revision = await inputs.revision("COTAHIST", 2015)
        member = "COTAHIST_A2015.TXT"
        mirrored = [row async for row in inputs.rows(revision, member)]
        assert mirrored[1]["record"] == lines[1]
        assert mirrored[1]["parse_error"] == "invalid_price_or_quote_factor"
        prices = [row async for row in inputs.cotahist_rows(revision, member)]
        assert prices
        assert all(row["PREULT"].isdigit() for row in prices)

        lines[1] = lines[1][:108] + "1" + lines[1][109:]
        make_archive(path, {member: "\n".join(lines) + "\n"})
        assert await use_case.execute(LocalSourceInputReader(path))
        repaired = await changes.changes(current, await changes.checkpoint())
        assert repaired.previously_rejected_codes == frozenset({code})
        assert not repaired.rejected_price_codes
    finally:
        await client.drop_database(database.name)
        await client.close()


async def test_a_cvm_field_beyond_the_csv_default_limit_is_preserved(
    tmp_path: Path,
) -> None:
    path = tmp_path / "fre_cia_aberta_2022.zip"
    text = "x" * 210_988
    make_archive(
        path,
        {"fre_cia_aberta_relacao_familiar_2022.csv": f"CNPJ;Cargo\n1;{text}\n"},
    )
    reader = LocalSourceInputReader(path)
    await reader.inspect()

    assert [row.fields["Cargo"] for row in reader.rows()] == [text]


@pytest.mark.parametrize(
    ("dataset", "copied"), [("FCA", 1), ("FRE", 0), ("DFP", 0), ("ITR", 0)]
)
async def test_ingestion_copies_only_the_identity_archive(
    tmp_path: Path, dataset: str, copied: int
) -> None:
    name = f"{dataset.lower()}_cia_aberta_2022"
    path = tmp_path / f"{name}.zip"
    make_archive(path, {f"{name}.csv": "CNPJ_Companhia\n1\n"})
    sha256 = hashlib.sha256(path.read_bytes()).hexdigest()
    repository = MemoryInputs()

    await cli._mirror_identity_archive(
        MirrorSourceInputs(repository),
        SourceArtifact(
            f"sha256:{sha256}",
            sha256,
            path.stat().st_size,
            path,
            f"https://dados.cvm.gov.br/dados/CIA_ABERTA/DOC/{dataset}/DADOS/{name}.zip",
        ),
    )

    assert len(repository.archives) == copied
