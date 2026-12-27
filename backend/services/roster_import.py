"""Read student rosters only; submission and teaching-material readers are separate."""
from __future__ import annotations

import csv
import io
from pathlib import PurePath

from backend.domain.errors import ValidationError


_ID_HEADERS = {"student_id", "stu_id", "学号"}
_NAME_HEADERS = {"student_name", "stu_name", "name", "姓名"}


def _columns(header: list[str]) -> tuple[int, int | None] | None:
    normalized = [cell.strip().casefold() for cell in header]
    ids = [index for index, value in enumerate(normalized) if value in _ID_HEADERS]
    names = [index for index, value in enumerate(normalized) if value in _NAME_HEADERS]
    # Ambiguous identity columns must not silently overwrite one another.
    return (ids[0], names[0] if names else None) if len(ids) == 1 and len(names) <= 1 else None


def _reader(text: str, delimiter: str):
    reader = csv.reader(io.StringIO(text, newline=""), delimiter=delimiter, strict=True)
    header = next((row for row in reader if any(cell.strip() for cell in row)), [])
    return reader, header


def parse_roster(body: bytes, *, filename: str = "roster.csv") -> list[dict[str, str]]:
    """CSV uses commas, TSV uses tabs, and TXT accepts either headed table.

    Delimiter detection is restricted to the header, so commas/tabs inside
    quoted names or notes cannot change the interpretation of the whole file.
    """
    suffix = PurePath(filename).suffix.casefold()
    if suffix not in {".csv", ".tsv", ".txt"}:
        raise ValidationError(code="submission_roster_unsupported")
    try:
        try:
            text = body.decode("utf-8-sig")
        except UnicodeDecodeError:
            text = body.decode("gbk")
    except UnicodeDecodeError as exc:
        raise ValidationError(code="submission_roster_decode_failed") from exc
    if not text.strip():
        raise ValidationError(code="submission_roster_empty")
    if "\x00" in text:
        raise ValidationError(code="submission_roster_invalid")

    delimiter = "\t" if suffix == ".tsv" else ","
    try:
        # A quoted TSV header can be invalid CSV syntax (and vice versa),
        # so a failed header parse must still allow the alternate TXT format.
        try:
            reader, header = _reader(text, delimiter)
        except csv.Error:
            reader, header = None, []
        columns = _columns(header)
        if columns is None:
            try:
                alternate_reader, alternate_header = _reader(text, "\t" if delimiter == "," else ",")
            except csv.Error:
                alternate_reader, alternate_header = None, []
            alternate_columns = _columns(alternate_header)
            if alternate_columns is not None:
                if suffix != ".txt":
                    raise ValidationError(code="submission_roster_delimiter_mismatch")
                reader, header, columns = alternate_reader, alternate_header, alternate_columns
            else:
                raise ValidationError(code="submission_roster_invalid" if reader is None else "submission_roster_headers_invalid")
        student_id_column, student_name_column = columns
        items = []
        for row in reader:
            if not any(cell.strip() for cell in row):
                continue
            if len(row) != len(header) or not row[student_id_column].strip():
                raise ValidationError(code="submission_roster_rows_invalid", details={"line": reader.line_num})
            items.append({
                "stu_id": row[student_id_column].strip(),
                "stu_name": row[student_name_column].strip() if student_name_column is not None else "",
            })
    except csv.Error as exc:
        raise ValidationError(code="submission_roster_invalid") from exc
    if not items:
        raise ValidationError(code="submission_roster_empty")
    return items

_EMAIL_HEADERS = {"email", "e-mail", "邮箱", "注册邮箱", "学生邮箱", "学校邮箱", "电子邮箱"}


def _xlsx_rows(body):
    from xml.etree import ElementTree as ET
    from zipfile import ZipFile

    with ZipFile(io.BytesIO(body)) as archive:
        if len(archive.infolist()) > 256 or sum(i.file_size for i in archive.infolist()) > 12 * 1024 ** 2:
            raise ValueError("Workbook too large")

        def xml(name):
            raw = archive.read(name)
            if b"<!DOCTYPE" in raw.upper() or b"\x00" in raw:
                raise ValueError("Invalid XML")
            return ET.fromstring(raw)

        def text(item):
            return "".join(t.text or "" for t in item.iterfind(".//{*}t"))

        shared = [text(item) for item in xml("xl/sharedStrings.xml")] if "xl/sharedStrings.xml" in archive.namelist() else []
        for row in xml("xl/worksheets/sheet1.xml").iterfind(".//{*}row"):
            result = {}
            for cell in row.findall("{*}c"):
                col = cell.get("r", "").rstrip("0123456789")
                value = cell.findtext("{*}v", "")
                if cell.get("t") == "s":
                    value = shared[int(value)]
                elif cell.get("t") == "inlineStr":
                    value = text(cell)
                result[col] = value
            yield result


def parse_email_roster(body: bytes, filename: str) -> list[str]:
    """Use only the email column. Never persist the teacher's spreadsheet."""
    from backend.services.email_registration import normalize_email
    from xml.etree.ElementTree import ParseError
    from zipfile import BadZipFile

    try:
        suffix = PurePath(filename).suffix.lower()
        if suffix == ".csv":
            try:
                text = body.decode("utf-8-sig")
            except UnicodeDecodeError:
                text = body.decode("gbk")
            rows = (dict(enumerate(row)) for row in csv.reader(io.StringIO(text, newline=""), strict=True))
        elif suffix == ".xlsx":
            rows = _xlsx_rows(body)
        else:
            raise ValueError
        rows = (row for row in rows if any(v.strip() for v in row.values()))
        header = next(rows, {})
        columns = [key for key, label in header.items() if label.strip().lower() in _EMAIL_HEADERS]
        if not columns and len(header) == 1:
            from itertools import chain
            columns = list(header)
            rows = chain([header], rows)
        if len(columns) != 1:
            raise ValueError
        emails = set()
        for row in rows:
            emails.add(normalize_email(row[columns[0]]))
            if len(emails) > 10000:
                raise ValueError
        if not emails:
            raise ValueError
        return sorted(emails)
    except (KeyError, IndexError, ValueError, RuntimeError, BadZipFile, ParseError, csv.Error, OSError) as exc:
        raise ValidationError(code="invalid_email_roster") from exc
