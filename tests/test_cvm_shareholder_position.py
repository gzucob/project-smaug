"""The CVM source mirrors related holders and class positions with filing identity."""

from pathlib import Path
from zipfile import ZipFile

import httpx
import pytest

from smaug.ingestion.domain.validation import (
    BatchValidationStatus,
    SourceBatchValidation,
)
from smaug.ingestion.infrastructure.cvm_capital import CvmCapitalSource
from smaug.ingestion.infrastructure.cvm_shareholder_position import (
    CvmShareholderPositionSource,
)
from smaug.shared.errors import SourceNotFoundError
from tests.test_cvm_free_float import _csv

MODULE = "SHAREHOLDER_POSITION"
CNPJ = "33.000.167/0001-01"
OTHER = "12.000.003/0001-02"
IDENTITY = {
    "CNPJ_Companhia": CNPJ,
    "Data_Referencia": "2025-12-31",
    "Versao": "1",
    "ID_Documento": "10",
    "ID_Acionista": "001",
}
POSITION = {
    **IDENTITY,
    "Nome_Companhia": "Companhia Teste",
    "Acionista": "Fundação Exemplo",
    "Tipo_Pessoa_Acionista": "PJ",
    "ID_Acionista_Relacionado": "",
    "Acionista_Relacionado": "",
    "Tipo_Pessoa_Acionista_Relacionado": "",
    "Quantidade_Acao_Ordinaria_Circulacao": "10000",
    "Percentual_Acao_Ordinaria_Circulacao": "12,50",
    "Quantidade_Acao_Preferencial_Circulacao": "200",
    "Percentual_Acao_Preferencial_Circulacao": "5,00",
    "Quantidade_Total_Acoes_Circulacao": "10200",
    "Percentual_Total_Acoes_Circulacao": "10,00",
    "Acionista_Controlador": "S",
    "Data_Ultima_Alteracao": "2025-05-16",
}
CLASS = {
    **IDENTITY,
    "Tipo_Classe_Acao_Preferencial": "A",
    "Quantidade_Acoes": "200",
    "Percentual_Acoes": "5,00",
}


class Recorder:
    def __init__(self) -> None:
        self.batches: list[SourceBatchValidation] = []

    async def record(self, validation: SourceBatchValidation) -> None:
        self.batches.append(validation)


async def test_shareholder_source_preserves_rows_and_matches_classes_by_filing(
    tmp_path: Path,
) -> None:
    related = {
        **POSITION,
        "ID_Acionista_Relacionado": "002",
        "Acionista_Relacionado": "Custodiante",
    }
    amended = {**POSITION, "Versao": "2", "Percentual_Total_Acoes_Circulacao": "11,20"}
    unrelated = {**POSITION, "CNPJ_Companhia": OTHER}
    with ZipFile(tmp_path / "fre_cia_aberta_2025.zip", "w") as archive:
        archive.writestr(
            "fre_cia_aberta_posicao_acionaria_2025.csv",
            _csv([POSITION, unrelated, related, amended]),
        )
        archive.writestr(
            "fre_cia_aberta_posicao_acionaria_classe_acao_2025.csv",
            _csv([CLASS, {**CLASS, "CNPJ_Companhia": OTHER}]),
        )
    mapping = {"PETR4": CNPJ, "EMPTY3": "99.000.000/0001-99"}
    recorder = Recorder()
    async with httpx.AsyncClient() as http:
        archive = CvmCapitalSource(http, mapping, year=2025, cache_dir=str(tmp_path))
        source = CvmShareholderPositionSource(
            archive, mapping, {"PETR4": "9512"}, year=2025, validation_reporter=recorder
        )
        rows = await source.fetch("PETR4", MODULE)
        with pytest.raises(SourceNotFoundError, match="no CNPJ mapped"):
            await source.fetch("UNKNOWN3", MODULE)
        with pytest.raises(SourceNotFoundError, match="no CVM 2025 FRE"):
            await source.fetch("EMPTY3", MODULE)

    assert [row.request["source_row"] for row in rows] == [1, 3, 4]
    assert [row.request["related_shareholder_id"] for row in rows] == [
        None,
        "002",
        None,
    ]
    assert [row.payload["share_class_positions"] for row in rows] == [
        [CLASS],
        [CLASS],
        [],
    ]
    assert [row.payload["filed_fields"] for row in rows] == [POSITION, related, amended]
    assert all(row.cvm_code == "9512" and row.source == "cvm" for row in rows)
    (validation,) = recorder.batches
    assert validation.status is BatchValidationStatus.ACCEPTED
    assert validation.module == MODULE


async def test_shareholder_source_requires_positions_even_when_classes_exist(
    tmp_path: Path,
) -> None:
    with ZipFile(tmp_path / "fre_cia_aberta_2025.zip", "w") as archive:
        archive.writestr(
            "fre_cia_aberta_posicao_acionaria_classe_acao_2025.csv", _csv([CLASS])
        )
    mapping = {"PETR4": CNPJ}
    async with httpx.AsyncClient() as http:
        archive = CvmCapitalSource(http, mapping, year=2025, cache_dir=str(tmp_path))
        reader = CvmShareholderPositionSource(archive, mapping, {}, year=2025)

        with pytest.raises(SourceNotFoundError, match="no CVM 2025 FRE"):
            await reader.fetch("PETR4", MODULE)
