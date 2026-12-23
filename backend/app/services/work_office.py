"""Editable Office deliverables and bounded, package-preserving source edits."""

from __future__ import annotations

from contextlib import contextmanager
from io import BytesIO
import math
import posixpath
import re
from typing import Annotated, Literal
from zipfile import ZIP_DEFLATED, BadZipFile, ZipFile

from docx import Document
from lxml import etree
from openpyxl import Workbook
from openpyxl.styles import Alignment, Font, PatternFill
from openpyxl.utils.cell import column_index_from_string, get_column_letter, coordinate_from_string
from pptx import Presentation
from pptx.dml.color import RGBColor
from pptx.enum.shapes import MSO_SHAPE
from pptx.util import Inches, Pt
from pydantic import BaseModel, ConfigDict, Field, TypeAdapter

MAX_FILE_BYTES = 20 * 1024 * 1024
MIME_TYPES = {
    "pptx": "application/vnd.openxmlformats-officedocument.presentationml.presentation",
    "docx": "application/vnd.openxmlformats-officedocument.wordprocessingml.document",
    "xlsx": "application/vnd.openxmlformats-officedocument.spreadsheetml.sheet",
}
PARTS = {"pptx": "ppt/presentation.xml", "docx": "word/document.xml", "xlsx": "xl/workbook.xml"}
NS = {
    "p": "http://schemas.openxmlformats.org/presentationml/2006/main",
    "a": "http://schemas.openxmlformats.org/drawingml/2006/main",
    "w": "http://schemas.openxmlformats.org/wordprocessingml/2006/main",
    "s": "http://schemas.openxmlformats.org/spreadsheetml/2006/main",
    "r": "http://schemas.openxmlformats.org/officeDocument/2006/relationships",
    "rel": "http://schemas.openxmlformats.org/package/2006/relationships",
}
INK, MUTED, ACCENT, PAPER = "152638", "43596C", "125B66", "F2F7F9"


class WorkInput(BaseModel):
    model_config = ConfigDict(extra="forbid", strict=True)


class Slide(WorkInput):
    title: str = Field(min_length=1, max_length=90)
    layout: Literal["title", "content", "two_columns"] = "content"
    subtitle: str = Field(default="", max_length=180)
    bullets: list[Annotated[str, Field(min_length=1, max_length=140)]] = Field(default_factory=list, max_length=6)
    leftHeading: str = Field(default="", max_length=45)
    rightHeading: str = Field(default="", max_length=45)
    rightBullets: list[Annotated[str, Field(min_length=1, max_length=140)]] = Field(default_factory=list, max_length=6)
    notes: str = Field(default="", max_length=3000)


class Paragraph(WorkInput):
    kind: Literal["heading", "paragraph", "bullet"]
    text: str = Field(min_length=1, max_length=4000)


class Table(WorkInput):
    kind: Literal["table"]
    headers: list[Annotated[str, Field(max_length=100)]] = Field(min_length=1, max_length=8)
    rows: list[list[Annotated[str, Field(max_length=500)]]] = Field(max_length=100)


Block = Annotated[Paragraph | Table, Field(discriminator="kind")]
TextCell = Annotated[str, Field(max_length=1000)]


class Formula(WorkInput):
    formula: str = Field(min_length=2, max_length=300)


Cell = TextCell | int | float | bool | Formula | None


class Sheet(WorkInput):
    name: str = Field(min_length=1, max_length=31, pattern=r"^[^\[\]:*?/\\]+$")
    rows: list[Annotated[list[Cell], Field(min_length=1, max_length=30)]] = Field(min_length=1, max_length=300)


class ReplaceText(WorkInput):
    op: Literal["replace_text"]
    index: int = Field(ge=1)
    old: str = Field(min_length=1, max_length=1000)
    new: str = Field(max_length=3000)


class SetCell(WorkInput):
    op: Literal["set_cell"]
    sheet: str = Field(min_length=1, max_length=31)
    cell: str = Field(pattern=r"^[A-Z]{1,3}[1-9][0-9]{0,6}$")
    value: Cell


OfficeEdit = Annotated[ReplaceText | SetCell, Field(discriminator="op")]
EDIT_LIST = TypeAdapter(Annotated[list[OfficeEdit], Field(min_length=1, max_length=30)])
ITEM_TYPES = {"pptx": TypeAdapter(list[Slide]), "docx": TypeAdapter(list[Block]), "xlsx": TypeAdapter(list[Sheet])}
ITEM_LIMITS = {"pptx": 40, "docx": 120, "xlsx": 12}


def _tag(prefix: str, name: str) -> str:
    return f"{{{NS[prefix]}}}{name}"


def _xml(payload: bytes):
    try:
        root = etree.fromstring(payload, parser=etree.XMLParser(resolve_entities=False, no_network=True, load_dtd=False))
    except etree.XMLSyntaxError as exc:
        raise ValueError("This file contains invalid Office XML.") from exc
    if root.getroottree().docinfo.doctype:
        raise ValueError("Office XML with a document type declaration is unsupported.")
    return root


@contextmanager
def _package(data: bytes, kind: str):
    if not data or len(data) > MAX_FILE_BYTES or kind not in PARTS:
        raise ValueError("Choose a PowerPoint, Word, or Excel file up to 20 MB.")
    try:
        with ZipFile(BytesIO(data)) as archive:
            parts = archive.infolist()
            names = archive.namelist()
            if len(parts) > 2500 or sum(part.file_size for part in parts) > 100 * 1024 * 1024:
                raise ValueError("This Office file is too large to open in Work.")
            if (len(set(names)) != len(names) or any(
                name.startswith("/") or "\\" in name or ".." in name.split("/") for name in names
            ) or not {"[Content_Types].xml", "_rels/.rels", PARTS[kind]} <= set(names)):
                raise ValueError("This file does not match its Office extension.")
            types = _xml(archive.read("[Content_Types].xml"))
            valid_main = any(node.get("PartName") == f"/{PARTS[kind]}" and
                             node.get("ContentType") == MIME_TYPES[kind] + ".main+xml" for node in types)
            if not valid_main:
                raise ValueError("Use a standard, macro-free Office file.")
            for name in names:
                segments = name.lower().split("/")
                if any(part in {"embeddings", "activex", "externallinks", "vbaproject.bin", "_xmlsignatures"}
                       for part in segments) or segments[-1] == "connections.xml":
                    raise ValueError("This Office file contains embedded objects, signatures, or active data connections.")
                if name.endswith(".rels"):
                    for rel in _xml(archive.read(name)):
                        if rel.get("TargetMode") == "External" and not rel.get("Type", "").endswith("/hyperlink"):
                            raise ValueError("This Office file contains an external data reference.")
            yield archive
    except (BadZipFile, KeyError, RuntimeError, NotImplementedError) as exc:
        raise ValueError("This file is damaged, encrypted, or uses an unsupported Office format.") from exc


def _related(archive: ZipFile, main: str, kind: str) -> list[tuple[str, str]]:
    folder, file = posixpath.split(main)
    relations = _xml(archive.read(f"{folder}/_rels/{file}.rels"))
    targets = {rel.get("Id"): rel.get("Target") for rel in relations
               if rel.get("Type", "").endswith("/" + kind) and rel.get("TargetMode") != "External"}
    root = _xml(archive.read(main))
    nodes = root.xpath(".//p:sldId" if kind == "slide" else "./s:sheets/s:sheet", namespaces=NS)
    result = []
    for index, node in enumerate(nodes, 1):
        target = targets.get(node.get(_tag("r", "id")))
        if not target:
            raise ValueError("This Office file contains a missing slide or sheet.")
        name = posixpath.normpath(target.lstrip("/") if target.startswith("/") else posixpath.join(folder, target))
        if not name.startswith(folder + "/") or name not in archive.namelist():
            raise ValueError("This Office file has an invalid slide or sheet.")
        result.append((node.get("name") or f"Slide {index}", name))
    return result


def _texts(node, prefix: str) -> list:
    return node.xpath(f".//{prefix}:t", namespaces=NS)


def _preview_text(nodes: list, limit: int = 1200) -> str:
    return "".join(node.text or "" for node in nodes)[:limit]


def _visible_cell(cell, strings: list[str]) -> str:
    formula = cell.find(_tag("s", "f"))
    if formula is not None:
        return "=" + (formula.text or "")
    value = cell.findtext(_tag("s", "v"), "")
    match cell.get("t"):
        case "s":
            return strings[int(value)] if value.isdigit() and int(value) < len(strings) else ""
        case "inlineStr":
            return _preview_text(_texts(cell, "s"))
        case "b":
            return "TRUE" if value == "1" else "FALSE"
        case _:
            return value


def inspect_office(data: bytes, kind: str, offset: int = 0, limit: int = 8) -> dict:
    """Return one bounded page of addressable content in display order."""
    items = []
    with _package(data, kind) as archive:
        if kind == "docx":
            root = _xml(archive.read(PARTS[kind]))
            units = root.xpath("./w:body//w:p", namespaces=NS)
            for index, paragraph in enumerate(units[offset:offset + limit], offset + 1):
                label = f"Table paragraph {index}" if paragraph.xpath("ancestor::w:tc", namespaces=NS) else f"Paragraph {index}"
                items.append({"index": index, "label": label, "text": _preview_text(_texts(paragraph, "w"))})
        elif kind == "pptx":
            units = _related(archive, PARTS[kind], "slide")
            for index, (label, part) in enumerate(units[offset:offset + limit], offset + 1):
                root = _xml(archive.read(part))
                paragraphs = root.xpath(".//a:p[a:r/a:t]", namespaces=NS)[:30]
                text = "\n".join(_preview_text(_texts(p, "a"), 250) for p in paragraphs)
                items.append({"index": index, "label": label, "text": text[:2400]})
        else:
            units = _related(archive, PARTS[kind], "worksheet")
            strings = []
            if "xl/sharedStrings.xml" in archive.namelist():
                root = _xml(archive.read("xl/sharedStrings.xml"))
                strings = [_preview_text(_texts(item, "s")) for item in root]
            for index, (label, part) in enumerate(units[offset:offset + limit], offset + 1):
                root = _xml(archive.read(part))
                rows = root.xpath("./s:sheetData/s:row", namespaces=NS)
                grid = [[{"cell": cell.get("r") or "", "text": _visible_cell(cell, strings)[:160]}
                         for cell in row[:16] if cell.tag == _tag("s", "c")] for row in rows[:20]]
                items.append({"index": index, "label": label, "rows": grid, "rowCount": len(rows)})
    return {"format": kind, "offset": offset, "total": len(units), "items": items}


def inspect_sheet_rows(data: bytes, sheet: str, offset: int, limit: int) -> dict:
    with _package(data, "xlsx") as archive:
        part = dict(_related(archive, PARTS["xlsx"], "worksheet")).get(sheet)
        if not part:
            raise ValueError("This worksheet does not exist.")
        strings = []
        if "xl/sharedStrings.xml" in archive.namelist():
            strings = [_preview_text(_texts(item, "s")) for item in _xml(archive.read("xl/sharedStrings.xml"))]
        rows = _xml(archive.read(part)).xpath("./s:sheetData/s:row", namespaces=NS)
        return {"sheet": sheet, "offset": offset, "total": len(rows),
                "rows": [[{"cell": cell.get("r"), "text": _visible_cell(cell, strings)[:250]}
                          for cell in row[:25] if cell.tag == _tag("s", "c")] for row in rows[offset:offset + limit]]}


def _formula(value: Formula) -> str:
    text = value.formula
    if (not re.fullmatch(r"=[A-Z0-9$:.(),+*/<>= %^-]+", text, re.IGNORECASE)
            or any(name.upper() not in {"SUM", "AVERAGE", "MIN", "MAX", "COUNT", "IF", "ROUND"}
                   for name in re.findall(r"([A-Z][A-Z0-9_.]*)\s*\(", text, re.IGNORECASE))):
        raise ValueError("Use a local cell formula with SUM, AVERAGE, MIN, MAX, COUNT, IF, or ROUND.")
    return text


def _cell_value(value: Cell):
    if isinstance(value, Formula):
        return _formula(value)
    if isinstance(value, float) and not math.isfinite(value):
        raise ValueError("Spreadsheet numbers must be finite.")
    if type(value) is int and abs(value) >= 10**15:
        raise ValueError("Save identifiers with more than 15 digits as text.")
    return value


def _presentation(title: str, items: list[Slide]):
    deck = Presentation()
    deck.slide_width, deck.slide_height = Inches(13.333), Inches(7.5)
    deck.core_properties.title = title

    def text(slide, value, x, y, width, height, size, color, *, bold=False):
        frame = slide.shapes.add_textbox(Inches(x), Inches(y), Inches(width), Inches(height)).text_frame
        frame.word_wrap = True
        frame.margin_left = frame.margin_right = Pt(0)
        frame.margin_top = frame.margin_bottom = Pt(0)
        run = frame.paragraphs[0].add_run()
        run.text = value
        run.font.name, run.font.size, run.font.bold = "Aptos", Pt(size), bold
        run.font.color.rgb = RGBColor.from_string(color)

    for index, item in enumerate(items, 1):
        slide = deck.slides.add_slide(deck.slide_layouts[6])
        slide.background.fill.solid()
        slide.background.fill.fore_color.rgb = RGBColor.from_string(PAPER)
        bar = slide.shapes.add_shape(MSO_SHAPE.RECTANGLE, Inches(0), Inches(0), Inches(13.333), Inches(0.13))
        bar.fill.solid()
        bar.fill.fore_color.rgb = RGBColor.from_string(ACCENT)
        bar.line.fill.background()
        title_only = item.layout == "title" and not item.bullets
        text(slide, item.title, 0.75, 2.2 if title_only else 0.48, 11.8, 1.5 if title_only else 1.15,
             44 if title_only else 32, INK, bold=True)
        if item.subtitle:
            text(slide, item.subtitle, 0.78, 3.85 if title_only else 1.65, 11.7, 0.85, 18, MUTED)
        start = 2.50 if item.subtitle else 1.95
        columns = [(0.78, 11.35, "", item.bullets)]
        if item.layout == "two_columns":
            columns = [(0.78, 5.35, item.leftHeading, item.bullets), (6.84, 5.35, item.rightHeading, item.rightBullets)]
        elif item.rightBullets:
            raise ValueError("Use the two_columns layout to include a second column.")
        for x, width, heading, bullets in columns:
            if heading:
                text(slide, heading, x, start, width + 0.26, 0.42, 17, ACCENT, bold=True)
            base = start + (0.50 if item.layout == "two_columns" else 0)
            for line, bullet in enumerate(bullets):
                y = base + line * 0.65
                size = (15 if len(bullet) > 85 else 18) if item.layout == "two_columns" else 20
                text(slide, "•", x, y, 0.26, 0.56, 16, ACCENT, bold=True)
                text(slide, bullet, x + 0.30, y, width, 0.63, size, INK)
        text(slide, str(index), 12, 6.98, 0.6, 0.25, 10, MUTED)
        if item.notes:
            slide.notes_slide.notes_text_frame.text = item.notes
    return deck


def _document(title: str, items: list[Block]):
    document = Document()
    document.core_properties.title = title
    document.add_heading(title, 0)
    for block in items:
        if isinstance(block, Table):
            width = len(block.headers)
            if any(len(row) != width for row in block.rows):
                raise ValueError("Each document table row must match its headers.")
            table = document.add_table(rows=1, cols=width)
            table.style = "Light Shading Accent 1"
            for cell, label in zip(table.rows[0].cells, block.headers):
                cell.text = label
            for row in block.rows:
                for cell, label in zip(table.add_row().cells, row):
                    cell.text = label
        elif block.kind == "heading":
            document.add_heading(block.text, 1)
        else:
            document.add_paragraph(block.text, "List Bullet" if block.kind == "bullet" else None)
    return document


def _workbook(title: str, items: list[Sheet]):
    workbook = Workbook()
    workbook.properties.title = title
    workbook.remove(workbook.active)
    names = set()
    for sheet in items:
        if sheet.name.casefold() in names:
            raise ValueError("Use a different name for each worksheet.")
        names.add(sheet.name.casefold())
        ws = workbook.create_sheet(sheet.name)
        ws.freeze_panes = "A2"
        for index, row in enumerate(sheet.rows, 1):
            for column, value in enumerate(row, 1):
                cell = ws.cell(index, column)
                cell.value = _cell_value(value)
                if isinstance(value, str):
                    cell.data_type = "s"
                if index == 1:
                    cell.fill = PatternFill("solid", fgColor=ACCENT)
                    cell.font = Font(bold=True, color="FFFFFF")
                cell.alignment = Alignment(vertical="top", wrap_text=True)
                dimension = ws.column_dimensions[get_column_letter(column)]
                dimension.width = min(45, max(dimension.width, len(str(value or "")) + 2))
        ws.row_dimensions[1].height = 24
    return workbook


def render_office(kind: str, title: str, raw_items: list) -> bytes:
    if kind not in ITEM_TYPES or not 1 <= len(raw_items) <= ITEM_LIMITS[kind]:
        raise ValueError("Provide at least one item and stay within the file's item limit.")
    items = ITEM_TYPES[kind].validate_python(raw_items)
    renderer = {"pptx": _presentation, "docx": _document, "xlsx": _workbook}[kind]
    stream = BytesIO()
    renderer(title, items).save(stream)
    data = stream.getvalue()
    inspect_office(data, kind, limit=1)
    return data


def _replace_in_runs(nodes: list, old: str, new: str) -> None:
    # Keep the existing run elements and their formatting. Put replacement
    # text in the first affected run and preserve any trailing run content.
    full = "".join(node.text or "" for node in nodes)
    start = full.find(old)
    if start < 0:
        raise ValueError("The exact text was not found. Inspect the file and try again.")
    if full.find(old, start + 1) != -1:
        raise ValueError("The text is ambiguous. Include more of the original text.")
    end = start + len(old)
    pos = 0
    for node in nodes:
        text = node.text or ""
        next_pos = pos + len(text)
        if pos < end and start < next_pos:
            node.text = text[:max(0, start - pos)] + (new if pos <= start else "") + text[max(0, end - pos):]
            if node.text and (node.text[0].isspace() or node.text[-1].isspace()):
                node.set("{http://www.w3.org/XML/1998/namespace}space", "preserve")
        pos = next_pos


def _set_spreadsheet_cell(root, edit: SetCell) -> None:
    column, row_number = coordinate_from_string(edit.cell)
    column_number = column_index_from_string(column)
    if column_number > 16384 or row_number > 1_048_576:
        raise ValueError("The cell is outside Excel's worksheet limits.")
    rows = root.find(_tag("s", "sheetData"))
    row = next((node for node in rows if node.get("r") == str(row_number)), None)
    if row is None:
        row = etree.Element(_tag("s", "row"), r=str(row_number))
        index = next((i for i, node in enumerate(rows) if int(node.get("r", "0")) > row_number), len(rows))
        rows.insert(index, row)
    cell = next((node for node in row if node.get("r") == edit.cell), None)
    if cell is None:
        cell = etree.Element(_tag("s", "c"), r=edit.cell)
        index = next((i for i, node in enumerate(row) if node.get("r") and
                      column_index_from_string(coordinate_from_string(node.get("r"))[0]) > column_number), len(row))
        row.insert(index, cell)
    formula_node = cell.find(_tag("s", "f"))
    if formula_node is not None and formula_node.attrib:
        raise ValueError("Work can edit individual formulas. Shared or array formulas require Excel.")
    if cell.get("cm") or cell.get("vm") or any(node.tag not in {_tag("s", "v"), _tag("s", "f"), _tag("s", "is")} for node in cell):
        raise ValueError("Choose a cell with a standard value or formula.")
    for node in list(cell):
        cell.remove(node)
    cell.attrib.pop("t", None)
    value = _cell_value(edit.value)
    if isinstance(edit.value, Formula):
        etree.SubElement(cell, _tag("s", "f")).text = value[1:]
    elif isinstance(value, str):
        cell.set("t", "inlineStr")
        entry = etree.SubElement(cell, _tag("s", "is"))
        text = etree.SubElement(entry, _tag("s", "t"))
        text.set("{http://www.w3.org/XML/1998/namespace}space", "preserve")
        text.text = value
    elif isinstance(value, bool):
        cell.set("t", "b")
        etree.SubElement(cell, _tag("s", "v")).text = "1" if value else "0"
    elif value is not None:
        etree.SubElement(cell, _tag("s", "v")).text = str(value)
    # Omit an outdated optional dimension so Office recalculates the used range.
    dimension = root.find(_tag("s", "dimension"))
    if dimension is not None:
        root.remove(dimension)


def edit_office(data: bytes, kind: str, raw_edits: list) -> bytes:
    edits = EDIT_LIST.validate_python(raw_edits)
    changed = {}
    with _package(data, kind) as archive:
        related = _related(archive, PARTS[kind], "slide" if kind == "pptx" else "worksheet") if kind != "docx" else []
        for edit in edits:
            if isinstance(edit, SetCell):
                part = dict(related).get(edit.sheet) if kind == "xlsx" else None
                if not part:
                    raise ValueError("Use set_cell with a worksheet in this Excel file.")
            elif kind == "docx":
                part = PARTS[kind]
            elif kind == "pptx" and edit.index <= len(related):
                part = related[edit.index - 1][1]
            else:
                raise ValueError("Use replace_text with a valid Word paragraph or PowerPoint slide number.")
            if part not in changed:
                changed[part] = _xml(archive.read(part))
            root = changed[part]
            if isinstance(edit, SetCell):
                _set_spreadsheet_cell(root, edit)
            elif kind == "docx":
                paragraphs = root.xpath("./w:body//w:p", namespaces=NS)
                if edit.index > len(paragraphs):
                    raise ValueError("The Word paragraph no longer exists.")
                _replace_in_runs(_texts(paragraphs[edit.index - 1], "w"), edit.old, edit.new)
            else:
                runs = [_texts(p, "a") for p in root.xpath(".//a:p", namespaces=NS)]
                matches = [nodes for nodes in runs if edit.old in "".join(node.text or "" for node in nodes)]
                if len(matches) != 1:
                    raise ValueError("Use an exact phrase that appears once on this slide.")
                _replace_in_runs(matches[0], edit.old, edit.new)
        stream = BytesIO()
        with ZipFile(stream, "w", ZIP_DEFLATED) as revised:
            for part in archive.namelist():
                revised.writestr(part, etree.tostring(changed[part], encoding="utf-8", xml_declaration=True)
                                 if part in changed else archive.read(part))
    revised_data = stream.getvalue()
    inspect_office(revised_data, kind, limit=1)
    return revised_data
