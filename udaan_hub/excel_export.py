"""Pure-Python styled Microsoft Excel (.xlsx) OOXML workbook engine for UDAAN HUB."""
from __future__ import annotations

import io
import re
import zipfile
from typing import Any
from xml.sax.saxutils import escape as _xml_escape

from .services import DEVELOPER_WATERMARK, format_ist_display, now_ist_iso

# Cell style indices mapped into xl/styles.xml (zero external dependencies)
_STY_TITLE = 1
_STY_SUBTITLE = 2
_STY_HEADER = 3
_STY_TEXT = 4
_STY_TEXT_ALT = 5
_STY_TEXT_BOLD = 6
_STY_NUM = 7
_STY_NUM_ALT = 8
_STY_INR = 9
_STY_INR_ALT = 10
_STY_TOTAL_LBL = 11
_STY_TOTAL_NUM = 12
_STY_TOTAL_INR = 13
_STY_PILL_GREEN = 14
_STY_PILL_AMBER = 15
_STY_PILL_RED = 16
_STY_PILL_INDIGO = 17
_STY_PILL_SKY = 18
_STY_PILL_VIOLET = 19

_DANGEROUS_PREFIXES = ("=", "+", "-", "@", "\t", "\r")


def _col_letter(idx_1: int) -> str:
    """Convert 1-based column index (1..16384) to Excel column letter ('A', 'Z', 'AA'...)."""
    n = idx_1
    chars: list[str] = []
    while n > 0:
        n, rem = divmod(n - 1, 26)
        chars.append(chr(65 + rem))
    return "".join(reversed(chars))


def _sanitize_sheet_title(title: str, used: set[str]) -> str:
    """Return unique Excel worksheet title (<=31 chars, stripped of forbidden []:*?/\\)."""
    cleaned = re.sub(r"[\[\]:\*\?/\\]", " ", str(title or "Sheet")).strip()
    cleaned = re.sub(r"\s+", " ", cleaned) or "Sheet"
    base = cleaned[:31].rstrip()
    cand = base
    seq = 2
    while cand.lower() in used:
        suffix = f" ({seq})"
        cand = f"{base[: 31 - len(suffix)].rstrip()}{suffix}"
        seq += 1
    used.add(cand.lower())
    return cand


def _excel_safe_text(val: Any) -> str:
    """Clean string for XML & protect Excel against CSV/formula injection."""
    s = str(val if val is not None else "")
    s = re.sub(r"[\x00-\x08\x0b\x0c\x0e-\x1f]", "", s)
    if s and s[0] in _DANGEROUS_PREFIXES:
        # Preserve pure negative numeric display if needed, prefix other formula triggers with apostrophe
        if not re.fullmatch(r"-\d+(?:,\d+)*(?:\.\d+)?", s.strip()):
            s = "'" + s
    return s


def _parse_typed_cell(val: Any) -> tuple[str, int | float | str]:
    """Return (kind, typed_val) where kind in {'int', 'float', 'inr', 'str'}."""
    if isinstance(val, bool):
        return ("str", "Yes" if val else "No")
    if isinstance(val, int):
        return ("int", val)
    if isinstance(val, float):
        return ("float", val)
    raw = str(val if val is not None else "").strip()
    if not raw:
        return ("str", "")
    if raw in {"—", "-"}:
        return ("str", raw)
    # Strict ₹ currency strings (e.g. "₹6,255" or "-₹1,200") -> real Excel numeric INR cell
    m_inr = re.fullmatch(r"(-?)₹\s*([\d,]+)", raw)
    if m_inr:
        num_val = int(m_inr.group(2).replace(",", ""))
        return ("inr", -num_val if m_inr.group(1) == "-" else num_val)
    return ("str", raw)


def _pill_style_for_value(val: str) -> int | None:
    low = str(val or "").strip().lower()
    if not low or low in {"—", "-"}:
        return None
    if low in {"paid", "received", "checked in", "kit given", "given", "issued", "boarded", "surplus", "yes"}:
        return _STY_PILL_GREEN
    if low in {"pending", "pledged", "waiting", "awaiting", "need kit", "no", "pending review", "unassigned"}:
        return _STY_PILL_AMBER
    if low in {"rejected", "unpaid", "deficit", "over budget", "over"}:
        return _STY_PILL_RED
    if low in {"zone 1", "og gang", "venue"} or "slab 1" in low or "printing" in low:
        return _STY_PILL_INDIGO
    if low in {"zone 2", "regular", "single"} or "slab 2" in low or "catering" in low or "food" in low:
        return _STY_PILL_SKY
    if low in {"zone 3", "couple", "do dil, ek bill"} or "sound" in low or "dj" in low:
        return _STY_PILL_VIOLET
    if "santa" in low:
        return _STY_PILL_RED
    if "patan" in low or "jain" in low or "travel" in low or "decor" in low:
        return _STY_PILL_AMBER
    if "paid" in low and "pend" in low:
        if "0 pend" in low and not low.startswith("0 paid"):
            return _STY_PILL_GREEN
        if low.startswith("0 paid"):
            return _STY_PILL_RED
        return _STY_PILL_AMBER
    return None


def _build_styles_xml() -> str:
    """Return Office Open XML xl/styles.xml with clean fonts, pastel fills, borders, and ₹ format."""
    return """<?xml version="1.0" encoding="UTF-8" standalone="yes"?>
<styleSheet xmlns="http://schemas.openxmlformats.org/spreadsheetml/2006/main">
  <numFmts count="2">
    <numFmt numFmtId="164" formatCode="&quot;₹&quot;#,##0;[Red]-&quot;₹&quot;#,##0"/>
    <numFmt numFmtId="165" formatCode="#,##0"/>
  </numFmts>
  <fonts count="10">
    <font><sz val="10"/><color rgb="FF0F172A"/><name val="Calibri"/></font>
    <font><b/><sz val="13"/><color rgb="FFFFFFFF"/><name val="Calibri"/></font>
    <font><sz val="9"/><color rgb="FF475569"/><name val="Calibri"/></font>
    <font><b/><sz val="10"/><color rgb="FFFFFFFF"/><name val="Calibri"/></font>
    <font><b/><sz val="10"/><color rgb="FF0F172A"/><name val="Calibri"/></font>
    <font><b/><sz val="10"/><color rgb="FF312E81"/><name val="Calibri"/></font>
    <font><b/><sz val="10"/><color rgb="FF15803D"/><name val="Calibri"/></font>
    <font><b/><sz val="10"/><color rgb="FFB45309"/><name val="Calibri"/></font>
    <font><b/><sz val="10"/><color rgb="FFB91C1C"/><name val="Calibri"/></font>
    <font><b/><sz val="10"/><color rgb="FF3730A3"/><name val="Calibri"/></font>
  </fonts>
  <fills count="12">
    <fill><patternFill patternType="none"/></fill>
    <fill><patternFill patternType="gray125"/></fill>
    <fill><patternFill patternType="solid"><fgColor rgb="FF1E1B4B"/></patternFill></fill>
    <fill><patternFill patternType="solid"><fgColor rgb="FFF1F5F9"/></patternFill></fill>
    <fill><patternFill patternType="solid"><fgColor rgb="FF312E81"/></patternFill></fill>
    <fill><patternFill patternType="solid"><fgColor rgb="FFF8FAFC"/></patternFill></fill>
    <fill><patternFill patternType="solid"><fgColor rgb="FFEEF2FF"/></patternFill></fill>
    <fill><patternFill patternType="solid"><fgColor rgb="FFDCFCE7"/></patternFill></fill>
    <fill><patternFill patternType="solid"><fgColor rgb="FFFEF3C7"/></patternFill></fill>
    <fill><patternFill patternType="solid"><fgColor rgb="FFFEE2E2"/></patternFill></fill>
    <fill><patternFill patternType="solid"><fgColor rgb="FFE0E7FF"/></patternFill></fill>
    <fill><patternFill patternType="solid"><fgColor rgb="FFE0F2FE"/></patternFill></fill>
  </fills>
  <borders count="3">
    <border><left/><right/><top/><bottom/><diagonal/></border>
    <border>
      <left style="thin"><color rgb="FFE2E8F0"/></left>
      <right style="thin"><color rgb="FFE2E8F0"/></right>
      <top style="thin"><color rgb="FFE2E8F0"/></top>
      <bottom style="thin"><color rgb="FFE2E8F0"/></bottom>
      <diagonal/>
    </border>
    <border>
      <left style="thin"><color rgb="FFC7D2FE"/></left>
      <right style="thin"><color rgb="FFC7D2FE"/></right>
      <top style="medium"><color rgb="FF4F46E5"/></top>
      <bottom style="thin"><color rgb="FF4F46E5"/></bottom>
      <diagonal/>
    </border>
  </borders>
  <cellStyleXfs count="1">
    <xf numFmtId="0" fontId="0" fillId="0" borderId="0"/>
  </cellStyleXfs>
  <cellXfs count="20">
    <xf numFmtId="0" fontId="0" fillId="0" borderId="0" xfId="0"/>
    <xf numFmtId="0" fontId="1" fillId="2" borderId="0" xfId="0" applyFont="1" applyFill="1" applyAlignment="1"><alignment vertical="center" horizontal="left"/></xf>
    <xf numFmtId="0" fontId="2" fillId="3" borderId="1" xfId="0" applyFont="1" applyFill="1" applyBorder="1" applyAlignment="1"><alignment vertical="center" horizontal="left"/></xf>
    <xf numFmtId="0" fontId="3" fillId="4" borderId="1" xfId="0" applyFont="1" applyFill="1" applyBorder="1" applyAlignment="1"><alignment vertical="center" horizontal="center" wrapText="1"/></xf>
    <xf numFmtId="0" fontId="0" fillId="0" borderId="1" xfId="0" applyFont="1" applyBorder="1" applyAlignment="1"><alignment vertical="center" wrapText="1"/></xf>
    <xf numFmtId="0" fontId="0" fillId="5" borderId="1" xfId="0" applyFont="1" applyFill="1" applyBorder="1" applyAlignment="1"><alignment vertical="center" wrapText="1"/></xf>
    <xf numFmtId="0" fontId="4" fillId="0" borderId="1" xfId="0" applyFont="1" applyBorder="1" applyAlignment="1"><alignment vertical="center" wrapText="1"/></xf>
    <xf numFmtId="165" fontId="0" fillId="0" borderId="1" xfId="0" applyNumberFormat="1" applyFont="1" applyBorder="1" applyAlignment="1"><alignment vertical="center" horizontal="right"/></xf>
    <xf numFmtId="165" fontId="0" fillId="5" borderId="1" xfId="0" applyNumberFormat="1" applyFont="1" applyFill="1" applyBorder="1" applyAlignment="1"><alignment vertical="center" horizontal="right"/></xf>
    <xf numFmtId="164" fontId="4" fillId="0" borderId="1" xfId="0" applyNumberFormat="1" applyFont="1" applyBorder="1" applyAlignment="1"><alignment vertical="center" horizontal="right"/></xf>
    <xf numFmtId="164" fontId="4" fillId="5" borderId="1" xfId="0" applyNumberFormat="1" applyFont="1" applyFill="1" applyBorder="1" applyAlignment="1"><alignment vertical="center" horizontal="right"/></xf>
    <xf numFmtId="0" fontId="5" fillId="6" borderId="2" xfId="0" applyFont="1" applyFill="1" applyBorder="1" applyAlignment="1"><alignment vertical="center" wrapText="1"/></xf>
    <xf numFmtId="165" fontId="5" fillId="6" borderId="2" xfId="0" applyNumberFormat="1" applyFont="1" applyFill="1" applyBorder="1" applyAlignment="1"><alignment vertical="center" horizontal="right"/></xf>
    <xf numFmtId="164" fontId="5" fillId="6" borderId="2" xfId="0" applyNumberFormat="1" applyFont="1" applyFill="1" applyBorder="1" applyAlignment="1"><alignment vertical="center" horizontal="right"/></xf>
    <xf numFmtId="0" fontId="6" fillId="7" borderId="1" xfId="0" applyFont="1" applyFill="1" applyBorder="1" applyAlignment="1"><alignment vertical="center" horizontal="center"/></xf>
    <xf numFmtId="0" fontId="7" fillId="8" borderId="1" xfId="0" applyFont="1" applyFill="1" applyBorder="1" applyAlignment="1"><alignment vertical="center" horizontal="center"/></xf>
    <xf numFmtId="0" fontId="8" fillId="9" borderId="1" xfId="0" applyFont="1" applyFill="1" applyBorder="1" applyAlignment="1"><alignment vertical="center" horizontal="center"/></xf>
    <xf numFmtId="0" fontId="9" fillId="10" borderId="1" xfId="0" applyFont="1" applyFill="1" applyBorder="1" applyAlignment="1"><alignment vertical="center" horizontal="center"/></xf>
    <xf numFmtId="0" fontId="9" fillId="11" borderId="1" xfId="0" applyFont="1" applyFill="1" applyBorder="1" applyAlignment="1"><alignment vertical="center" horizontal="center"/></xf>
    <xf numFmtId="0" fontId="9" fillId="6" borderId="1" xfId="0" applyFont="1" applyFill="1" applyBorder="1" applyAlignment="1"><alignment vertical="center" horizontal="center"/></xf>
  </cellXfs>
  <cellStyles count="1"><cellStyle name="Normal" xfId="0" builtinId="0"/></cellStyles>
</styleSheet>"""


def render_excel_workbook(
    sheets: list[dict[str, Any]],
    *,
    generated_at: str | None = None,
) -> io.BytesIO:
    """Build a multi-sheet styled native .xlsx workbook with frozen headers, auto-widths, and ₹ formatting.

    Each entry in `sheets` expects:
      - name: worksheet tab name (truncated to <=31 chars)
      - title: banner heading
      - subtitle: descriptive line (watermark added automatically)
      - headers: list of column header labels
      - rows: list of row iterables
      - totals_row: optional list matching headers
      - pill_cols: optional set[int] for status/category/zone pastel highlights
    """
    gen_str = generated_at or format_ist_display(now_ist_iso())
    used_names: set[str] = set()
    shared_strings: list[str] = []
    shared_index: dict[str, int] = {}

    def intern_str(text: Any) -> int:
        safe = _excel_safe_text(text)
        idx = shared_index.get(safe)
        if idx is None:
            idx = len(shared_strings)
            shared_strings.append(safe)
            shared_index[safe] = idx
        return idx

    sheet_xmls: list[tuple[str, str]] = []
    for raw_sheet in sheets:
        tab_name = _sanitize_sheet_title(str(raw_sheet.get("name") or "Sheet"), used_names)
        title = str(raw_sheet.get("title") or tab_name)
        subtitle = str(raw_sheet.get("subtitle") or "")
        headers = [str(h) for h in (raw_sheet.get("headers") or [])]
        if not headers:
            headers = ["Item"]
        n_cols = len(headers)
        rows = list(raw_sheet.get("rows") or [])
        totals_row = raw_sheet.get("totals_row")
        pill_cols = set(raw_sheet.get("pill_cols") or set())
        bold_cols = set(raw_sheet.get("bold_cols") or set())

        col_widths = [max(9, len(h) + 4) for h in headers]
        for r in rows:
            for c_i in range(n_cols):
                val = r[c_i] if c_i < len(r) else ""
                col_widths[c_i] = min(44, max(col_widths[c_i], len(str(val or "")) + 3))
        if totals_row:
            for c_i in range(n_cols):
                val = totals_row[c_i] if c_i < len(totals_row) else ""
                col_widths[c_i] = min(44, max(col_widths[c_i], len(str(val or "")) + 4))

        cols_xml = "".join(
            f'<col min="{i}" max="{i}" width="{w}" customWidth="1"/>'
            for i, w in enumerate(col_widths, start=1)
        )
        last_col = _col_letter(n_cols)

        xml_rows: list[str] = []
        # Row 1: Merged Dark Indigo Banner Title
        banner_s = intern_str(f"UDAAN : HIGH FIVE  ·  {title}")
        r1_cells = [f'<c r="A1" t="s" s="{_STY_TITLE}"><v>{banner_s}</v></c>'] + [
            f'<c r="{_col_letter(c)}1" s="{_STY_TITLE}"/>' for c in range(2, n_cols + 1)
        ]
        xml_rows.append(f'<row r="1" ht="28" customHeight="1">{"".join(r1_cells)}</row>')

        # Row 2: Subtitle + IST Timestamp + Watermark
        sub_txt = f"{subtitle}  |  Generated: {gen_str}  |  {DEVELOPER_WATERMARK}".strip(" |")
        sub_s = intern_str(sub_txt)
        r2_cells = [f'<c r="A2" t="s" s="{_STY_SUBTITLE}"><v>{sub_s}</v></c>'] + [
            f'<c r="{_col_letter(c)}2" s="{_STY_SUBTITLE}"/>' for c in range(2, n_cols + 1)
        ]
        xml_rows.append(f'<row r="2" ht="20" customHeight="1">{"".join(r2_cells)}</row>')

        # Row 3: Clean Spacer
        xml_rows.append('<row r="3" ht="8" customHeight="1"/>')

        # Row 4: Frozen Colored Column Headers
        hdr_cells = [
            f'<c r="{_col_letter(c_i + 1)}4" t="s" s="{_STY_HEADER}"><v>{intern_str(hdr)}</v></c>'
            for c_i, hdr in enumerate(headers)
        ]
        xml_rows.append(f'<row r="4" ht="25" customHeight="1">{"".join(hdr_cells)}</row>')

        # Data rows starting at Row 5
        cur_row = 5
        if not rows:
            empty_s = intern_str("No matching records.")
            empty_cells = [f'<c r="A{cur_row}" t="s" s="{_STY_TEXT}"><v>{empty_s}</v></c>'] + [
                f'<c r="{_col_letter(c)}{cur_row}" s="{_STY_TEXT}"/>' for c in range(2, n_cols + 1)
            ]
            xml_rows.append(f'<row r="{cur_row}" ht="22" customHeight="1">{"".join(empty_cells)}</row>')
            cur_row += 1
        else:
            for r_idx, row_vals in enumerate(rows):
                alt = (r_idx % 2) == 1
                row_cells: list[str] = []
                for c_i in range(n_cols):
                    ref = f"{_col_letter(c_i + 1)}{cur_row}"
                    raw_val = row_vals[c_i] if c_i < len(row_vals) else ""
                    kind, typed = _parse_typed_cell(raw_val)
                    if kind == "inr":
                        sty = _STY_INR_ALT if alt else _STY_INR
                        row_cells.append(f'<c r="{ref}" s="{sty}"><v>{typed}</v></c>')
                    elif kind in {"int", "float"}:
                        sty = _STY_NUM_ALT if alt else _STY_NUM
                        row_cells.append(f'<c r="{ref}" s="{sty}"><v>{typed}</v></c>')
                    else:
                        pill_sty = _pill_style_for_value(str(typed)) if c_i in pill_cols else None
                        if pill_sty is not None:
                            sty = pill_sty
                        elif c_i in bold_cols:
                            sty = _STY_TEXT_BOLD
                        else:
                            sty = _STY_TEXT_ALT if alt else _STY_TEXT
                        s_idx = intern_str(typed)
                        row_cells.append(f'<c r="{ref}" t="s" s="{sty}"><v>{s_idx}</v></c>')
                xml_rows.append(f'<row r="{cur_row}" ht="21" customHeight="1">{"".join(row_cells)}</row>')
                cur_row += 1

        # Optional Totals Footer Row
        if totals_row:
            tot_cells: list[str] = []
            for c_i in range(n_cols):
                ref = f"{_col_letter(c_i + 1)}{cur_row}"
                raw_val = totals_row[c_i] if c_i < len(totals_row) else ""
                kind, typed = _parse_typed_cell(raw_val)
                if kind == "inr":
                    tot_cells.append(f'<c r="{ref}" s="{_STY_TOTAL_INR}"><v>{typed}</v></c>')
                elif kind in {"int", "float"}:
                    tot_cells.append(f'<c r="{ref}" s="{_STY_TOTAL_NUM}"><v>{typed}</v></c>')
                else:
                    s_idx = intern_str(typed)
                    tot_cells.append(f'<c r="{ref}" t="s" s="{_STY_TOTAL_LBL}"><v>{s_idx}</v></c>')
            xml_rows.append(f'<row r="{cur_row}" ht="23" customHeight="1">{"".join(tot_cells)}</row>')

        merges_xml = ""
        if n_cols > 1:
            merges_xml = (
                '<mergeCells count="2">'
                f'<mergeCell ref="A1:{last_col}1"/>'
                f'<mergeCell ref="A2:{last_col}2"/>'
                "</mergeCells>"
            )
        filter_end_row = max(4, cur_row - 1)
        ws_xml = (
            '<?xml version="1.0" encoding="UTF-8" standalone="yes"?>'
            '<worksheet xmlns="http://schemas.openxmlformats.org/spreadsheetml/2006/main">'
            "<sheetViews><sheetView workbookViewId=\"0\">"
            '<pane ySplit="4" topLeftCell="A5" activePane="bottomLeft" state="frozen"/>'
            "</sheetView></sheetViews>"
            '<sheetFormatPr defaultRowHeight="20"/>'
            f"<cols>{cols_xml}</cols>"
            f"<sheetData>{''.join(xml_rows)}</sheetData>"
            f'<autoFilter ref="A4:{last_col}{filter_end_row}"/>'
            f"{merges_xml}"
            '<pageSetup orientation="landscape" paperSize="9" fitToWidth="1" fitToHeight="0"/>'
            "</worksheet>"
        )
        sheet_xmls.append((tab_name, ws_xml))

    # Build sharedStrings.xml
    si_items = "".join(
        f'<si><t xml:space="preserve">{_xml_escape(s)}</t></si>' for s in shared_strings
    )
    sst_xml = (
        '<?xml version="1.0" encoding="UTF-8" standalone="yes"?>'
        f'<sst xmlns="http://schemas.openxmlformats.org/spreadsheetml/2006/main" count="{len(shared_strings)}" uniqueCount="{len(shared_strings)}">'
        f"{si_items}</sst>"
    )

    # Workbook + Relationships + Content Types
    sheets_decl = "".join(
        f'<sheet name="{_xml_escape(tab_name)}" sheetId="{idx}" r:id="rId{idx}"/>'
        for idx, (tab_name, _) in enumerate(sheet_xmls, start=1)
    )
    workbook_xml = (
        '<?xml version="1.0" encoding="UTF-8" standalone="yes"?>'
        '<workbook xmlns="http://schemas.openxmlformats.org/spreadsheetml/2006/main" '
        'xmlns:r="http://schemas.openxmlformats.org/officeDocument/2006/relationships">'
        f"<sheets>{sheets_decl}</sheets></workbook>"
    )

    wb_rels = "".join(
        f'<Relationship Id="rId{idx}" Type="http://schemas.openxmlformats.org/officeDocument/2006/relationships/worksheet" Target="worksheets/sheet{idx}.xml"/>'
        for idx in range(1, len(sheet_xmls) + 1)
    )
    n_ws = len(sheet_xmls)
    wb_rels_xml = (
        '<?xml version="1.0" encoding="UTF-8" standalone="yes"?>'
        '<Relationships xmlns="http://schemas.openxmlformats.org/package/2006/relationships">'
        f"{wb_rels}"
        f'<Relationship Id="rId{n_ws + 1}" Type="http://schemas.openxmlformats.org/officeDocument/2006/relationships/styles" Target="styles.xml"/>'
        f'<Relationship Id="rId{n_ws + 2}" Type="http://schemas.openxmlformats.org/officeDocument/2006/relationships/sharedStrings" Target="sharedStrings.xml"/>'
        "</Relationships>"
    )

    ws_overrides = "".join(
        f'<Override PartName="/xl/worksheets/sheet{idx}.xml" ContentType="application/vnd.openxmlformats-officedocument.spreadsheetml.worksheet+xml"/>'
        for idx in range(1, n_ws + 1)
    )
    content_types_xml = (
        '<?xml version="1.0" encoding="UTF-8" standalone="yes"?>'
        '<Types xmlns="http://schemas.openxmlformats.org/package/2006/content-types">'
        '<Default Extension="rels" ContentType="application/vnd.openxmlformats-package.relationships+xml"/>'
        '<Default Extension="xml" ContentType="application/xml"/>'
        '<Override PartName="/xl/workbook.xml" ContentType="application/vnd.openxmlformats-officedocument.spreadsheetml.sheet.main+xml"/>'
        f"{ws_overrides}"
        '<Override PartName="/xl/styles.xml" ContentType="application/vnd.openxmlformats-officedocument.spreadsheetml.styles+xml"/>'
        '<Override PartName="/xl/sharedStrings.xml" ContentType="application/vnd.openxmlformats-officedocument.spreadsheetml.sharedStrings+xml"/>'
        "</Types>"
    )

    root_rels_xml = (
        '<?xml version="1.0" encoding="UTF-8" standalone="yes"?>'
        '<Relationships xmlns="http://schemas.openxmlformats.org/package/2006/relationships">'
        '<Relationship Id="rId1" Type="http://schemas.openxmlformats.org/officeDocument/2006/relationships/officeDocument" Target="xl/workbook.xml"/>'
        "</Relationships>"
    )

    out = io.BytesIO()
    with zipfile.ZipFile(out, mode="w", compression=zipfile.ZIP_DEFLATED) as zf:
        zf.writestr("[Content_Types].xml", content_types_xml.encode("utf-8"))
        zf.writestr("_rels/.rels", root_rels_xml.encode("utf-8"))
        zf.writestr("xl/workbook.xml", workbook_xml.encode("utf-8"))
        zf.writestr("xl/_rels/workbook.xml.rels", wb_rels_xml.encode("utf-8"))
        zf.writestr("xl/styles.xml", _build_styles_xml().encode("utf-8"))
        zf.writestr("xl/sharedStrings.xml", sst_xml.encode("utf-8"))
        for idx, (_, ws_xml) in enumerate(sheet_xmls, start=1):
            zf.writestr(f"xl/worksheets/sheet{idx}.xml", ws_xml.encode("utf-8"))

    out.seek(0)
    return out
