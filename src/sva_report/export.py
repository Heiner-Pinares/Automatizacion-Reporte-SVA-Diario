from __future__ import annotations

from datetime import date, datetime
from decimal import Decimal
from hashlib import sha256
from io import TextIOWrapper
from pathlib import Path
from typing import Iterable, Sequence, Any
from zipfile import ZIP_DEFLATED, ZipFile
import csv

from .errors import ConfigurationError


IDENTIFIER_COLUMNS = {"LINEA", "PERIODO", "CICLO", "TARRIF"}
AMOUNT_COLUMNS = {"IMPORTE_SIN_IGV", "IMPORTE_IGV"}
MAX_DATA_ROWS_PER_SHEET = 1_000_000


def _safe_text(value: str) -> str:
    return "'" + value if value.startswith(("=", "+", "-", "@")) else value


def _excel_value(column: str, value: Any) -> Any:
    if value is None:
        return None
    if column in IDENTIFIER_COLUMNS:
        return _safe_text(str(value))
    if isinstance(value, str):
        return _safe_text(value)
    if isinstance(value, datetime):
        return value.replace(tzinfo=None) if value.tzinfo is not None else value
    if isinstance(value, (Decimal, int, float, date)):
        return value
    return _safe_text(str(value))


def _csv_value(value: Any) -> str:
    if value is None:
        return ""
    if isinstance(value, datetime):
        value = value.replace(tzinfo=None) if value.tzinfo is not None else value
        return value.isoformat(sep=" ")
    if isinstance(value, date):
        return value.isoformat()
    if isinstance(value, Decimal):
        return format(value, "f")
    return _safe_text(str(value))


def create_report_zip_csv(
    path: Path,
    columns: Sequence[str],
    rows: Iterable[Sequence[Any]],
    *,
    row_count: int,
) -> dict[str, Any]:
    path.parent.mkdir(parents=True, exist_ok=True)
    temporary = path.with_suffix(path.suffix + ".tmp")
    inner_name = path.with_suffix(".csv").name
    written = 0
    with ZipFile(temporary, "w", compression=ZIP_DEFLATED, compresslevel=9, allowZip64=True) as archive:
        with archive.open(inner_name, "w", force_zip64=True) as binary:
            with TextIOWrapper(binary, encoding="utf-8-sig", newline="") as text:
                writer = csv.writer(text, lineterminator="\r\n")
                writer.writerow(columns)
                for source_row in rows:
                    if len(source_row) != len(columns):
                        raise ConfigurationError("FILA_CON_NUMERO_DE_COLUMNAS_INVALIDO")
                    writer.writerow([_csv_value(value) for value in source_row])
                    written += 1
    if written != row_count:
        temporary.unlink(missing_ok=True)
        raise ConfigurationError("VALIDACION_CSV_FALLIDA: recuento inconsistente")
    temporary.replace(path)

    with ZipFile(path, "r") as archive:
        if archive.namelist() != [inner_name]:
            raise ConfigurationError("VALIDACION_ZIP_FALLIDA: contenido inesperado")
        with archive.open(inner_name) as binary:
            header = TextIOWrapper(binary, encoding="utf-8-sig", newline="").readline().rstrip("\r\n")
        expected_header = next(csv.reader([header]))
        if expected_header != list(columns):
            raise ConfigurationError("VALIDACION_CSV_FALLIDA: columnas inconsistentes")

    return {
        "file": path.name,
        "inner_file": inner_name,
        "sha256": sha256(path.read_bytes()).hexdigest(),
        "bytes": path.stat().st_size,
        "rows": row_count,
        "format": "zip-csv",
    }


def create_report_xlsx(
    path: Path,
    columns: Sequence[str],
    rows: Iterable[Sequence[Any]],
    *,
    period_start: str,
    period_end: str,
    generated_at: datetime,
    row_count: int,
    query_sha256: str,
) -> dict[str, Any]:
    try:
        from openpyxl import Workbook, load_workbook
        from openpyxl.cell import WriteOnlyCell
        from openpyxl.styles import Font, PatternFill, Alignment, Border, Side
        from openpyxl.utils import get_column_letter
    except ImportError as exc:
        raise ConfigurationError("DEPENDENCIA_PENDIENTE: instale openpyxl") from exc

    path.parent.mkdir(parents=True, exist_ok=True)
    temporary = path.with_suffix(path.suffix + ".tmp")
    workbook = Workbook(write_only=True)
    summary = workbook.create_sheet("Resumen")
    summary.sheet_view.showGridLines = False
    summary.column_dimensions["A"].width = 28
    summary.column_dimensions["B"].width = 76

    title_fill = PatternFill("solid", fgColor="1F4E78")
    header_fill = PatternFill("solid", fgColor="2F75B5")
    white_bold = Font(name="Arial", size=10, bold=True, color="FFFFFF")
    title_font = Font(name="Arial", size=14, bold=True, color="1F1F1F")
    body_font = Font(name="Arial", size=10, color="1F1F1F")
    thin_gray = Side(style="thin", color="D9E2F3")

    title = WriteOnlyCell(summary, "Tráfico depurado de BSCS IX de SVA")
    title.font = title_font
    summary.append([title])
    summary.append([])
    metadata = [
        ("Periodo inicial", period_start),
        ("Periodo final", period_end),
        ("Registros", row_count),
        ("Generado", generated_at),
        ("Fuente", "ODSCBIO / USRVALCBIO.KPI_TRAFICO_DEPURADO_SVA"),
        ("SHA-256 de la consulta", query_sha256),
    ]
    for label, value in metadata:
        left = WriteOnlyCell(summary, label)
        left.font = Font(name="Arial", size=10, bold=True, color="1F1F1F")
        left.fill = PatternFill("solid", fgColor="D9EAF7")
        left.alignment = Alignment(vertical="center")
        left.border = Border(bottom=thin_gray)
        right = WriteOnlyCell(summary, _excel_value(label.upper().replace(" ", "_"), value))
        right.font = body_font
        right.alignment = Alignment(vertical="center")
        right.border = Border(bottom=thin_gray)
        if isinstance(value, datetime):
            right.number_format = "yyyy-mm-dd hh:mm:ss"
        elif isinstance(value, int):
            right.number_format = "#,##0"
        summary.append([left, right])
    sheets: list[tuple[Any, int]] = []
    current_sheet = None
    rows_in_sheet = 0
    page = 0

    def new_result_sheet():
        nonlocal page, rows_in_sheet
        page += 1
        rows_in_sheet = 0
        name = "Resultado" if page == 1 else f"Resultado_{page}"
        sheet = workbook.create_sheet(name)
        sheet.sheet_view.showGridLines = False
        sheet.freeze_panes = "A2"
        header_cells = []
        for index, column in enumerate(columns, start=1):
            cell = WriteOnlyCell(sheet, column)
            cell.fill = header_fill
            cell.font = white_bold
            cell.alignment = Alignment(horizontal="center", vertical="center")
            cell.border = Border(left=Side(style="thin", color="FFFFFF"))
            if column in {"DESC_PROD_USAGE_LONG_DESC"}:
                width = 48
            elif column in {"PROVEEDOR"}:
                width = 28
            elif column in AMOUNT_COLUMNS:
                width = 18
            else:
                width = 16
            sheet.column_dimensions[get_column_letter(index)].width = width
            header_cells.append(cell)
        sheet.append(header_cells)
        sheets.append((sheet, 0))
        return sheet

    current_sheet = new_result_sheet()
    for source_row in rows:
        if len(source_row) != len(columns):
            raise ConfigurationError("FILA_CON_NUMERO_DE_COLUMNAS_INVALIDO")
        if rows_in_sheet >= MAX_DATA_ROWS_PER_SHEET:
            sheets[-1] = (sheets[-1][0], rows_in_sheet)
            current_sheet = new_result_sheet()
        output_row = []
        for column, raw in zip(columns, source_row):
            cell = WriteOnlyCell(current_sheet, _excel_value(column, raw))
            cell.font = body_font
            cell.alignment = Alignment(vertical="center")
            if column in IDENTIFIER_COLUMNS:
                cell.number_format = "@"
                cell.quotePrefix = True
            elif column in AMOUNT_COLUMNS:
                cell.number_format = "#,##0.00"
            elif isinstance(raw, datetime):
                cell.number_format = "yyyy-mm-dd hh:mm:ss"
            elif isinstance(raw, date):
                cell.number_format = "yyyy-mm-dd"
            output_row.append(cell)
        current_sheet.append(output_row)
        rows_in_sheet += 1
    sheets[-1] = (sheets[-1][0], rows_in_sheet)
    last_column = get_column_letter(len(columns))
    for sheet, count in sheets:
        sheet.auto_filter.ref = f"A1:{last_column}{count + 1}"

    workbook.save(temporary)
    temporary.replace(path)

    # Reabrir comprueba que el archivo serializado es legible y conserva las hojas esperadas.
    check = load_workbook(path, read_only=True, data_only=False)
    try:
        expected = ["Resumen"] + [sheet.title for sheet, _ in sheets]
        if check.sheetnames != expected:
            raise ConfigurationError("VALIDACION_XLSX_FALLIDA: hojas inesperadas")
        if check["Resumen"]["B5"].value != row_count:
            raise ConfigurationError("VALIDACION_XLSX_FALLIDA: recuento inconsistente")
        serialized_header = next(check[expected[1]].iter_rows(min_row=1, max_row=1, values_only=True))
        if list(serialized_header) != list(columns):
            raise ConfigurationError("VALIDACION_XLSX_FALLIDA: columnas inconsistentes")
    finally:
        check.close()

    return {
        "file": path.name,
        "sha256": sha256(path.read_bytes()).hexdigest(),
        "bytes": path.stat().st_size,
        "sheets": [{"name": sheet.title, "rows": count} for sheet, count in sheets],
    }

