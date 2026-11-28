"""Read the small OOXML review queue without evaluating cells or loading Excel."""

import io
import posixpath
import re
import xml.etree.ElementTree as ET
from zipfile import BadZipFile, ZipFile


SHEET_NS = "{http://schemas.openxmlformats.org/spreadsheetml/2006/main}"
OFFICE_REL = "{http://schemas.openxmlformats.org/officeDocument/2006/relationships}"
PACKAGE_REL = "{http://schemas.openxmlformats.org/package/2006/relationships}"
MAX_XML_BYTES = 8 * 1024 * 1024


class ReviewError(ValueError):
    """A fixed diagnostic that can be printed without exposing source values."""


def require(condition, code):
    if not condition:
        raise ReviewError(code)


def xml_part(archive, name):
    entry = archive.getinfo(name)
    require(entry.file_size <= MAX_XML_BYTES, "oversized_xlsx_part")
    text = archive.read(entry).decode("utf-8-sig")
    require(not re.search(r"<!DOCTYPE|<!ENTITY", text, re.IGNORECASE), "forbidden_xml_declaration")
    return ET.fromstring(text)


def excel_text(element):
    # Exclude phonetic annotations, which are not part of the cell's value.
    pieces = element.findall(f"{SHEET_NS}t") + element.findall(f"{SHEET_NS}r/{SHEET_NS}t")
    return "".join(piece.text or "" for piece in pieces)


def cell_value(cell, strings):
    require(cell.find(f"{SHEET_NS}f") is None, "formula_in_review_queue")
    kind = cell.get("t", "n")
    value = cell.findtext(f"{SHEET_NS}v")
    if kind == "inlineStr":
        inline = cell.find(f"{SHEET_NS}is")
        require(inline is not None, "invalid_xlsx_cell")
        return excel_text(inline)
    if value is None or value == "":
        return None
    if kind == "s":
        require(re.fullmatch(r"[0-9]{1,9}", value) and int(value) < len(strings), "invalid_shared_string")
        return strings[int(value)]
    if kind == "n":
        require(re.fullmatch(r"[0-9]{1,9}", value), "invalid_xlsx_number")
        return int(value)
    require(kind == "str", "unsupported_xlsx_cell")
    return value


def queue_sheet(archive, sheet_name):
    workbook = xml_part(archive, "xl/workbook.xml")
    sheets = workbook.findall(f"{SHEET_NS}sheets/{SHEET_NS}sheet")
    selected = [sheet for sheet in sheets if sheet.get("name") == sheet_name]
    require(len(selected) == 1, "review_sheet_missing_or_duplicated")
    relationships = xml_part(archive, "xl/_rels/workbook.xml.rels")
    links = [link for link in relationships.findall(f"{PACKAGE_REL}Relationship")
             if link.get("Id") == selected[0].get(f"{OFFICE_REL}id")]
    require(len(links) == 1, "invalid_review_sheet_relationship")
    link = links[0]
    target = link.get("Target", "")
    require(link.get("TargetMode", "Internal") == "Internal"
            and link.get("Type") == f"{OFFICE_REL[1:-1]}/worksheet"
            and re.fullmatch(r"/?([A-Za-z0-9_-]+/)*[A-Za-z0-9_-]+\.xml", target),
            "invalid_review_sheet_relationship")
    path = target.lstrip("/") if target.startswith("/") else posixpath.join("xl", target)
    require(path.startswith("xl/worksheets/"), "invalid_review_sheet_relationship")
    return xml_part(archive, path)


def queue_cells(data, headers):
    """Use exact labels, accept a different column order, and ignore empty rows."""
    try:
        with ZipFile(io.BytesIO(data)) as archive:
            names = archive.namelist()
            require(len(names) == len(set(names)), "duplicate_xlsx_part")
            sheet = queue_sheet(archive, "Очередь")
            strings = []
            if "xl/sharedStrings.xml" in names:
                strings = [excel_text(node) for node in xml_part(archive, "xl/sharedStrings.xml")
                           .findall(f"{SHEET_NS}si")]
            rows = []
            positions = set()
            for row in sheet.findall(f"{SHEET_NS}sheetData/{SHEET_NS}row"):
                position = row.get("r", "")
                require(re.fullmatch(r"[1-9][0-9]{0,6}", position) and position not in positions,
                        "invalid_xlsx_row")
                positions.add(position)
                cells = {}
                for cell in row.findall(f"{SHEET_NS}c"):
                    reference = re.fullmatch(r"([A-Z]{1,3})([1-9][0-9]{0,6})", cell.get("r", ""))
                    require(reference is not None and reference[2] == position and reference[1] not in cells,
                            "invalid_xlsx_cell_reference")
                    cells[reference[1]] = cell_value(cell, strings)
                meaningful = {column: value for column, value in cells.items() if value not in ("", None)}
                if meaningful:
                    rows.append(meaningful)
    except (BadZipFile, ET.ParseError, KeyError, UnicodeError, RuntimeError, NotImplementedError):
        raise ReviewError("invalid_xlsx") from None
    require(rows and len(rows[0]) == len(headers) and set(rows[0].values()) == set(headers),
            "invalid_review_headers")
    columns = rows[0]
    for row in rows[1:]:
        require(not row.keys() - columns.keys(), "unexpected_review_column")
    return [{name: row.get(column) for column, name in columns.items()} for row in rows[1:]]
