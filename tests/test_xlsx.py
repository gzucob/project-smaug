"""Read B3 spreadsheet cell layouts without treating blanks as values."""

from pathlib import Path
from zipfile import ZipFile

from smaug.portfolio.infrastructure.xlsx import read_rows

NAMESPACE = "http://schemas.openxmlformats.org/spreadsheetml/2006/main"


def test_xlsx_reads_shared_and_inline_runs_and_preserves_sparse_columns(
    tmp_path: Path,
) -> None:
    workbook = tmp_path / "classification.xlsx"
    with ZipFile(workbook, "w") as archive:
        archive.writestr(
            "xl/sharedStrings.xml",
            f'<sst xmlns="{NAMESPACE}"><si>'
            "<r><t>Energia </t></r><r><t>Elétrica</t></r>"
            "</si></sst>",
        )
        archive.writestr(
            "xl/worksheets/sheet1.xml",
            f'<worksheet xmlns="{NAMESPACE}"><sheetData><row>'
            '<c r="A1" t="s"><v>0</v></c>'
            '<c r="C1" t="inlineStr"><is>'
            "<r><t>Sanea</t></r><r><t>mento</t></r></is></c>"
            '<c r="D1" t="s"><v>broken</v></c><c r="E1" t="s"><v>4</v></c>'
            '<c r="F1"/><c r="G1"><v>2025</v></c>'
            "</row></sheetData></worksheet>",
        )

    assert read_rows(workbook) == [
        ["Energia Elétrica", "", "Saneamento", "", "", "", "2025"]
    ]


def test_xlsx_reads_a_sheet_without_shared_strings_or_cell_reference(
    tmp_path: Path,
) -> None:
    workbook = tmp_path / "inline.xlsx"
    sheet = "xl/worksheets/sheet2.xml"
    with ZipFile(workbook, "w") as archive:
        archive.writestr(
            sheet,
            f'<worksheet xmlns="{NAMESPACE}"><sheetData>'
            '<row><c t="inlineStr"><is><t>Bancos</t></is></c></row>'
            '<row><c r="AA2"><v>1</v></c></row>'
            "</sheetData></worksheet>",
        )

    assert read_rows(workbook, sheet=sheet) == [["Bancos"], [""] * 26 + ["1"]]
