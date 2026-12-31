"""Pure-Python crisp vector PDF report engine for UDAAN HUB (zero external dependencies)."""
from __future__ import annotations

import io
import re
import unicodedata
import zlib
from typing import Any

from .services import DEVELOPER_WATERMARK, format_ist_display, now_ist_iso

# Standard Adobe Core-14 Helvetica & Helvetica-Bold widths (1/1000 em) for ASCII 32..126 + WinAnsi extras.
_HELV_REG_ASCII: dict[int, int] = {
    32: 278, 33: 278, 34: 355, 35: 556, 36: 556, 37: 889, 38: 667, 39: 191,
    40: 333, 41: 333, 42: 389, 43: 584, 44: 278, 45: 333, 46: 278, 47: 278,
    48: 556, 49: 556, 50: 556, 51: 556, 52: 556, 53: 556, 54: 556, 55: 556,
    56: 556, 57: 556, 58: 278, 59: 278, 60: 584, 61: 584, 62: 584, 63: 556,
    64: 1015, 65: 667, 66: 667, 67: 722, 68: 722, 69: 667, 70: 611, 71: 778,
    72: 722, 73: 278, 74: 500, 75: 667, 76: 556, 77: 833, 78: 722, 79: 778,
    80: 667, 81: 778, 82: 722, 83: 667, 84: 611, 85: 722, 86: 667, 87: 944,
    88: 667, 89: 667, 90: 611, 91: 278, 92: 278, 93: 278, 94: 469, 95: 556,
    96: 333, 97: 556, 98: 556, 99: 500, 100: 556, 101: 556, 102: 278, 103: 556,
    104: 556, 105: 222, 106: 222, 107: 500, 108: 222, 109: 833, 110: 556, 111: 556,
    112: 556, 113: 556, 114: 333, 115: 500, 116: 278, 117: 556, 118: 500, 119: 722,
    120: 500, 121: 500, 122: 500, 123: 334, 124: 260, 125: 334, 126: 584,
}

_HELV_BOLD_ASCII: dict[int, int] = {
    32: 278, 33: 333, 34: 474, 35: 556, 36: 556, 37: 889, 38: 722, 39: 238,
    40: 333, 41: 333, 42: 389, 43: 584, 44: 278, 45: 333, 46: 278, 47: 278,
    48: 556, 49: 556, 50: 556, 51: 556, 52: 556, 53: 556, 54: 556, 55: 556,
    56: 556, 57: 556, 58: 333, 59: 333, 60: 584, 61: 584, 62: 584, 63: 611,
    64: 975, 65: 722, 66: 722, 67: 722, 68: 722, 69: 667, 70: 611, 71: 778,
    72: 722, 73: 278, 74: 556, 75: 722, 76: 611, 77: 833, 78: 722, 79: 778,
    80: 667, 81: 778, 82: 722, 83: 667, 84: 611, 85: 722, 86: 667, 87: 944,
    88: 667, 89: 667, 90: 611, 91: 333, 92: 278, 93: 333, 94: 584, 95: 556,
    96: 333, 97: 556, 98: 611, 99: 556, 100: 611, 101: 556, 102: 333, 103: 611,
    104: 611, 105: 278, 106: 278, 107: 556, 108: 278, 109: 889, 110: 611, 111: 611,
    112: 611, 113: 611, 114: 389, 115: 556, 116: 333, 117: 611, 118: 556, 119: 778,
    120: 556, 121: 556, 122: 500, 123: 389, 124: 280, 125: 389, 126: 584,
}

_WINANSI_EXTRA_W: dict[int, int] = {
    0x80: 556,  # €
    0x85: 1000, # …
    0x91: 222,  # ‘
    0x92: 222,  # ’
    0x93: 333,  # “
    0x94: 333,  # ”
    0x95: 350,  # •
    0x96: 556,  # –
    0x97: 1000, # —
    0xA0: 278,  # nbsp
    0xB7: 333,  # · (slightly wider in Chrome Arial/Helvetica substitute)
}

_NUMERIC_HEADER_HINTS = (
    "amount", "price", "paid", "pending", "due", "total", "settled", "projected", "guests", "bill", "balance"
)
_ID_OR_PHONE_HEADER_HINTS = ("id", "no.", "#", "sr.", "phone", "mobile", "invoice", "utr", "ref", "date", "room")


def _hex_rgb(hex_color: str) -> tuple[float, float, float]:
    c = hex_color.strip().lstrip("#")
    if len(c) == 3:
        c = "".join(ch * 2 for ch in c)
    return (int(c[0:2], 16) / 255.0, int(c[2:4], 16) / 255.0, int(c[4:6], 16) / 255.0)


def _normalize_text(val: Any) -> str:
    """Clean text for PDF rendering, preserving '₹' as a marker while keeping CP1252 intact."""
    raw = str(val if val is not None else "")
    raw = (
        raw.replace("\r\n", " ")
        .replace("\n", " ")
        .replace("\r", " ")
        .replace("\t", " ")
        .replace("\u2192", "->")
        .replace("\u2713", "Paid")
        .replace("\u2714", "Paid")
        .replace("\u00a0", " ")
    )
    out: list[str] = []
    for ch in raw:
        o = ord(ch)
        if ch == "₹":
            out.append(ch)
        elif o in (0xFE0E, 0xFE0F, 0x200D, 0x200B, 0x200C):
            continue
        elif o < 32:
            out.append(" ")
        else:
            try:
                ch.encode("cp1252")
                out.append(ch)
            except UnicodeEncodeError:
                norm = unicodedata.normalize("NFKD", ch)
                added = False
                for sub in norm:
                    if 32 <= ord(sub) <= 126:
                        out.append(sub)
                        added = True
                if not added:
                    out.append("-")
    return re.sub(r" {2,}", " ", "".join(out)).strip()


def _char_width_em(ch: str, bold: bool) -> int:
    if ch == "₹":
        return 556
    try:
        b = ch.encode("cp1252")[0]
    except Exception:
        return 556
    table = _HELV_BOLD_ASCII if bold else _HELV_REG_ASCII
    if b in table:
        return table[b]
    if b in _WINANSI_EXTRA_W:
        return _WINANSI_EXTRA_W[b]
    return 556


def _text_width(text: str, font_size: float, bold: bool = False) -> float:
    clean = _normalize_text(text)
    if not clean:
        return 0.0
    total = sum(_char_width_em(ch, bold) for ch in clean)
    w = (total * font_size) / 1000.0
    # Add protective breathing margin before '₹' after inline text so substituted viewer fonts never collide
    if "₹" in clean:
        segs = clean.split("₹")
        for seg in segs[:-1]:
            if seg:
                w += font_size * 0.16
    return w


def _fit_ellipsis(text: str, font_size: float, max_w: float, bold: bool = False) -> str:
    clean = _normalize_text(text)
    if max_w <= 4 or not clean:
        return ""
    if _text_width(clean, font_size, bold) <= max_w:
        return clean
    ell = "..."
    lo, hi = 0, len(clean)
    while lo < hi:
        mid = (lo + hi + 1) // 2
        if _text_width(clean[:mid] + ell, font_size, bold) <= max_w:
            lo = mid
        else:
            hi = mid - 1
    return (clean[:lo].rstrip() + ell) if lo > 0 else clean[:1]


def _wrap_text(text: str, font_size: float, max_w: float, bold: bool = False, max_lines: int = 3) -> list[str]:
    """Word-wrap text cleanly to fit column width without clipping short words."""
    clean = _normalize_text(text)
    if not clean:
        return [""]
    if _text_width(clean, font_size, bold) <= max_w:
        return [clean]

    words = clean.split(" ")
    lines: list[str] = []
    cur = ""
    i = 0
    while i < len(words):
        w = words[i]
        cand = w if not cur else f"{cur} {w}"
        if _text_width(cand, font_size, bold) <= max_w:
            cur = cand
            i += 1
        elif cur:
            lines.append(cur)
            cur = ""
            if len(lines) >= max_lines:
                break
        else:
            # Single token wider than column: break mid-token cleanly (preferring @ / _ -).
            split_idx = 1
            for k in range(len(w), 0, -1):
                if _text_width(w[:k], font_size, bold) <= max_w:
                    split_idx = max(1, k)
                    break
            if split_idx < len(w):
                for sep in ("@", "/", "-", "_"):
                    pos = w[:split_idx].rfind(sep)
                    if pos >= max(2, split_idx // 2):
                        split_idx = pos + 1
                        break
            lines.append(w[:split_idx])
            words[i] = w[split_idx:]
            if len(lines) >= max_lines:
                break
    if cur and len(lines) < max_lines:
        lines.append(cur)

    # Check if overflow remains after max_lines -> add clean ellipsis on last line
    if i < len(words) and lines:
        rem = " ".join([lines[-1]] + words[i:])
        lines[-1] = _fit_ellipsis(rem, font_size, max_w, bold)
    elif len(lines) > max_lines:
        lines = lines[:max_lines]
        lines[-1] = _fit_ellipsis(lines[-1], font_size, max_w, bold)
    return lines or [""]


def _pill_colors(val: str) -> tuple[str, str, str] | None:
    low = _normalize_text(val).lower()
    if not low or low in ("—", "-", "none"):
        return None
    if low in ("paid", "received", "checked in", "kit given", "given", "issued", "boarded", "surplus", "yes"):
        return ("#dcfce7", "#15803d", "#86efac")
    if low in ("pending", "pledged", "waiting", "awaiting", "need kit", "no", "pending review", "unassigned"):
        return ("#fef3c7", "#b45309", "#fcd34d")
    if low in ("rejected", "unpaid", "deficit", "over budget", "over"):
        return ("#fee2e2", "#b91c1c", "#fca5a5")
    if low == "zone 1":
        return ("#e0e7ff", "#3730a3", "#a5b4fc")
    if low == "zone 2":
        return ("#e0f2fe", "#0369a1", "#7dd3fc")
    if low == "zone 3":
        return ("#f3e8ff", "#6d28d9", "#d8b4fe")
    if "jain" in low and len(low) <= 22:
        return ("#fef9c3", "#854d0e", "#fde047")
    if low in ("regular", "regular + regular", "regular+regular") or ("regular" in low and len(low) <= 22):
        return ("#ecfdf5", "#065f46", "#6ee7b7")
    # Colorful minimal slab badges
    if "og gang" in low:
        return ("#e0e7ff", "#3730a3", "#a5b4fc")
    if "slab 1" in low or "early" in low and "not" not in low:
        return ("#e0f2fe", "#0369a1", "#7dd3fc")
    if "slab 2" in low or "not early" in low:
        return ("#ccfbf1", "#0f766e", "#5eead4")
    if "santa" in low:
        return ("#ffe4e6", "#be123c", "#fda4af")
    if "couple" in low or "do dil" in low:
        return ("#f3e8ff", "#6d28d9", "#d8b4fe")
    if low == "single":
        return ("#e0f2fe", "#0369a1", "#7dd3fc")
    if "patan" in low:
        return ("#ffedd5", "#c2410c", "#fdba74")
    # Paid / Pending ratio badges (e.g. "10 Paid / 0 Pend")
    if "paid" in low and "pend" in low:
        if "0 pend" in low and not low.startswith("0 paid"):
            return ("#dcfce7", "#15803d", "#86efac")
        if low.startswith("0 paid"):
            return ("#ffe4e6", "#be123c", "#fda4af")
        return ("#fef3c7", "#b45309", "#fcd34d")
    # Expense Category pastel badges
    if "venue" in low:
        return ("#e0e7ff", "#3730a3", "#a5b4fc")
    if "catering" in low or "food" in low:
        return ("#ecfdf5", "#065f46", "#6ee7b7")
    if "sound" in low or "dj" in low:
        return ("#f3e8ff", "#6d28d9", "#d8b4fe")
    if "printing" in low or "kit" in low:
        return ("#e0f2fe", "#0369a1", "#7dd3fc")
    if "decor" in low or "stage" in low:
        return ("#ffe4e6", "#be123c", "#fda4af")
    if "travel" in low or "logistics" in low:
        return ("#ffedd5", "#c2410c", "#fdba74")
    if "marketing" in low or "media" in low:
        return ("#fae8ff", "#86198f", "#f0abfc")
    if "misc" in low or low == "other":
        return ("#f1f5f9", "#334155", "#cbd5e1")
    return None


def _is_numeric_col(header: str, rows: list[list[Any]], col_idx: int, is_pill: bool) -> bool:
    if is_pill:
        return False
    h_low = _normalize_text(header).lower()
    if any(k in h_low for k in _ID_OR_PHONE_HEADER_HINTS):
        return False
    if any(k in h_low for k in _NUMERIC_HEADER_HINTS):
        return True
    sample = [str(r[col_idx]).strip() for r in rows[:20] if col_idx < len(r) and str(r[col_idx] or "").strip() not in ("", "—", "-")]
    if not sample:
        return False
    num_hits = sum(
        1
        for s in sample
        if s.startswith(("₹", "-₹", "Rs.")) or re.fullmatch(r"[-+]?[\d,]+(?:\.\d+)?%?", s)
    )
    return num_hits >= max(1, int(len(sample) * 0.7))


def _escape_pdf_literal(segment: str) -> bytes:
    raw = segment.encode("cp1252", errors="replace")
    out = bytearray()
    for b in raw:
        if b in (40, 41, 92):  # (, ), \
            out.append(92)
        out.append(b)
    return bytes(out)


class _VectorPage:
    """Top-down coordinate helper producing crisp vector PDF streams."""

    def __init__(self, width: float, height: float) -> None:
        self.w = width
        self.h = height
        self.ops: list[bytes] = []

    def _py(self, y_top: float) -> float:
        return self.h - y_top

    def rect(
        self,
        x: float,
        y_top: float,
        w: float,
        h: float,
        *,
        fill: str | None = None,
        stroke: str | None = None,
        lw: float = 0.6,
    ) -> None:
        py = self._py(y_top + h)
        parts = []
        if fill:
            r, g, b = _hex_rgb(fill)
            parts.append(f"{r:.3f} {g:.3f} {b:.3f} rg")
        if stroke:
            r, g, b = _hex_rgb(stroke)
            parts.append(f"{lw:.2f} w {r:.3f} {g:.3f} {b:.3f} RG")
        parts.append(f"{x:.2f} {py:.2f} {w:.2f} {h:.2f} re")
        parts.append("B" if (fill and stroke) else ("f" if fill else "S"))
        self.ops.append(" ".join(parts).encode("ascii"))

    def line(self, x1: float, y1_top: float, x2: float, y2_top: float, *, color: str = "#cbd5e1", lw: float = 0.6) -> None:
        r, g, b = _hex_rgb(color)
        py1, py2 = self._py(y1_top), self._py(y2_top)
        self.ops.append(f"0 J {lw:.2f} w {r:.3f} {g:.3f} {b:.3f} RG {x1:.2f} {py1:.2f} m {x2:.2f} {py2:.2f} l S".encode("ascii"))

    def rounded_rect(
        self,
        x: float,
        y_top: float,
        w: float,
        h: float,
        radius: float,
        *,
        fill: str | None = None,
        stroke: str | None = None,
        lw: float = 0.6,
    ) -> None:
        r = max(0.0, min(radius, w / 2.0, h / 2.0))
        if r <= 0.2:
            self.rect(x, y_top, w, h, fill=fill, stroke=stroke, lw=lw)
            return
        k = 0.55228475 * r
        x0 = x
        x1 = x + w
        y_bot = self._py(y_top + h)
        y_top_p = self._py(y_top)
        parts = []
        if fill:
            fr, fg, fb = _hex_rgb(fill)
            parts.append(f"{fr:.3f} {fg:.3f} {fb:.3f} rg")
        if stroke:
            sr, sg, sb = _hex_rgb(stroke)
            parts.append(f"{lw:.2f} w {sr:.3f} {sg:.3f} {sb:.3f} RG")
        path = (
            f"{x0 + r:.2f} {y_bot:.2f} m "
            f"{x1 - r:.2f} {y_bot:.2f} l "
            f"{x1 - r + k:.2f} {y_bot:.2f} {x1:.2f} {y_bot + r - k:.2f} {x1:.2f} {y_bot + r:.2f} c "
            f"{x1:.2f} {y_top_p - r:.2f} l "
            f"{x1:.2f} {y_top_p - r + k:.2f} {x1 - r + k:.2f} {y_top_p:.2f} {x1 - r:.2f} {y_top_p:.2f} c "
            f"{x0 + r:.2f} {y_top_p:.2f} l "
            f"{x0 + r - k:.2f} {y_top_p:.2f} {x0:.2f} {y_top_p - r + k:.2f} {x0:.2f} {y_top_p - r:.2f} c "
            f"{x0:.2f} {y_bot + r:.2f} l "
            f"{x0:.2f} {y_bot + r - k:.2f} {x0 + r - k:.2f} {y_bot:.2f} {x0 + r:.2f} {y_bot:.2f} c"
        )
        parts.append(path)
        parts.append("B" if (fill and stroke) else ("f" if fill else "S"))
        self.ops.append(" ".join(parts).encode("ascii"))

    def _draw_rupee_glyph(self, x: float, base_py: float, size: float, bold: bool, color: str) -> None:
        """Render a crisp geometric vector Indian Rupee (₹) symbol matching Helvetica weight."""
        u = size / 1000.0
        r, g, b = _hex_rgb(color)
        lw = (92.0 if bold else 68.0) * u
        cmd = (
            f"q 0 J 1 j {lw:.2f} w {r:.3f} {g:.3f} {b:.3f} RG "
            # Top horizontal bar
            f"{x + 55*u:.2f} {base_py + 675*u:.2f} m {x + 505*u:.2f} {base_py + 675*u:.2f} l S "
            # Middle horizontal bar
            f"{x + 55*u:.2f} {base_py + 490*u:.2f} m {x + 480*u:.2f} {base_py + 490*u:.2f} l S "
            # Bowl + straight diagonal leg
            f"{x + 195*u:.2f} {base_py + 675*u:.2f} m "
            f"{x + 245*u:.2f} {base_py + 675*u:.2f} l "
            f"{x + 350*u:.2f} {base_py + 675*u:.2f} {x + 398*u:.2f} {base_py + 595*u:.2f} {x + 398*u:.2f} {base_py + 490*u:.2f} c "
            f"{x + 398*u:.2f} {base_py + 382*u:.2f} {x + 335*u:.2f} {base_py + 305*u:.2f} {x + 205*u:.2f} {base_py + 305*u:.2f} c "
            f"{x + 108*u:.2f} {base_py + 305*u:.2f} l "
            f"{x + 108*u:.2f} {base_py + 286*u:.2f} l "
            f"{x + 372*u:.2f} {base_py + 18*u:.2f} l S Q"
        )
        self.ops.append(cmd.encode("ascii"))

    def text(
        self,
        x: float,
        y_top_baseline: float,
        text: str,
        *,
        size: float = 8.0,
        bold: bool = False,
        color: str = "#0f172a",
        align: str = "left",
    ) -> None:
        clean = _normalize_text(text)
        if not clean:
            return
        total_w = _text_width(clean, size, bold)
        if align == "right":
            cur_x = x - total_w
        elif align == "center":
            cur_x = x - total_w / 2.0
        else:
            cur_x = x
        base_py = self._py(y_top_baseline)
        r, g, b = _hex_rgb(color)
        font_tag = b"/F2" if bold else b"/F1"

        # Split around '₹' so plain WinAnsi runs use vector font & '₹' renders as crisp vector path
        segments = clean.split("₹")
        for idx, seg in enumerate(segments):
            if idx > 0:
                if segments[idx - 1]:
                    cur_x += size * 0.16
                self._draw_rupee_glyph(cur_x, base_py, size, bold, color)
                cur_x += (556.0 * size) / 1000.0
            if seg:
                lit = _escape_pdf_literal(seg)
                chunk = (
                    b"BT "
                    + font_tag
                    + f" {size:.2f} Tf {r:.3f} {g:.3f} {b:.3f} rg 1 0 0 1 {cur_x:.2f} {base_py:.2f} Tm (".encode("ascii")
                    + lit
                    + b") Tj ET"
                )
                self.ops.append(chunk)
                cur_x += (sum(_char_width_em(ch, bold) for ch in seg) * size) / 1000.0

    def stream_bytes(self) -> bytes:
        return b"\n".join(self.ops)


def _assemble_pdf(pages: list[_VectorPage]) -> io.BytesIO:
    """Serialize vector pages + Core-14 Helvetica/Helvetica-Bold into a compressed PDF-1.4 file."""
    objs: list[bytes] = []

    def add_obj(body: bytes) -> int:
        objs.append(body)
        return len(objs)

    # Reserve 1: Catalog, 2: Pages
    add_obj(b"")  # 1
    add_obj(b"")  # 2
    f1_id = add_obj(b"<< /Type /Font /Subtype /Type1 /BaseFont /Helvetica /Encoding /WinAnsiEncoding >>")
    f2_id = add_obj(b"<< /Type /Font /Subtype /Type1 /BaseFont /Helvetica-Bold /Encoding /WinAnsiEncoding >>")

    page_ids: list[int] = []
    for p in pages:
        raw = p.stream_bytes()
        comp = zlib.compress(raw, level=6)
        c_body = f"<< /Length {len(comp)} /Filter /FlateDecode >>\nstream\n".encode("ascii") + comp + b"\nendstream"
        c_id = add_obj(c_body)
        p_body = (
            f"<< /Type /Page /Parent 2 0 R /MediaBox [0 0 {p.w:.2f} {p.h:.2f}] "
            f"/Resources << /Font << /F1 {f1_id} 0 R /F2 {f2_id} 0 R >> >> "
            f"/Contents {c_id} 0 R >>"
        ).encode("ascii")
        page_ids.append(add_obj(p_body))

    kids_str = " ".join(f"{pid} 0 R" for pid in page_ids)
    objs[0] = b"<< /Type /Catalog /Pages 2 0 R >>"
    objs[1] = f"<< /Type /Pages /Kids [{kids_str}] /Count {len(page_ids)} >>".encode("ascii")

    out = bytearray(b"%PDF-1.4\n%\xe2\xe3\xcf\xd3\n")
    offsets: list[int] = [0]
    for idx, body in enumerate(objs, start=1):
        offsets.append(len(out))
        out.extend(f"{idx} 0 obj\n".encode("ascii"))
        out.extend(body)
        out.extend(b"\nendobj\n")

    xref_pos = len(out)
    out.extend(f"xref\n0 {len(objs) + 1}\n".encode("ascii"))
    out.extend(b"0000000000 65535 f \n")
    for off in offsets[1:]:
        out.extend(f"{off:010d} 00000 n \n".encode("ascii"))
    out.extend(
        f"trailer\n<< /Size {len(objs) + 1} /Root 1 0 R >>\nstartxref\n{xref_pos}\n%%EOF\n".encode("ascii")
    )

    buf = io.BytesIO(bytes(out))
    buf.seek(0)
    return buf


_LINE_H = 11.2
_TD_FS = 8.1
_TH_FS = 8.1
_PILL_FS = 7.3
_TH_H = 26.0
_CELL_PAD_X = 6.5


def _prepare_table(
    headers: list[str],
    rows: list[list[Any]],
    *,
    inner_w: float,
    totals_row: list[Any] | None = None,
    col_weights: list[float] | None = None,
    pill_cols: set[int] | None = None,
    box_cols: set[int] | None = None,
    check_cols: set[int] | None = None,
    min_row_h: float = 22.5,
) -> dict[str, Any]:
    """Compute column widths, wrapped cell lines, pill/box/checkbox styles, and totals layout for a table."""
    n_cols = max(1, len(headers))
    weights = list(col_weights) if col_weights and len(col_weights) == n_cols else [1.0] * n_cols
    tot_w = sum(weights) or float(n_cols)
    col_widths = [(cw / tot_w) * inner_w for cw in weights]
    col_widths[-1] += inner_w - sum(col_widths)

    pill_set = set(pill_cols or set())
    box_set = set(box_cols or set())
    check_set = set(check_cols or set())
    special_cols = pill_set | box_set | check_set
    num_cols = {
        c_i for c_i, hdr in enumerate(headers)
        if _is_numeric_col(hdr, rows, c_i, c_i in special_cols)
    }
    first_hdr_low = _normalize_text(headers[0] if headers else "").lower()
    primary_col = 1 if first_hdr_low in {"no.", "#", "sr."} and n_cols > 1 else 0

    prepared_rows: list[tuple[float, list[tuple[bool, list[str], tuple[str, str, str] | None]]]] = []
    for r in rows:
        cells: list[tuple[bool, list[str], tuple[str, str, str] | None]] = []
        max_lines = 1
        for c_i in range(n_cols):
            cw = col_widths[c_i]
            raw_val = r[c_i] if c_i < len(r) else ""
            if c_i in check_set:
                raw_low = str(raw_val or "").strip().lower()
                is_checked = raw_low in {"1", "true", "yes", "checked", "checked in"}
                cells.append((False, ["checked" if is_checked else ""], None))
                continue
            txt_val = _normalize_text(raw_val)
            p_style = _pill_colors(txt_val) if c_i in pill_set else None
            if p_style:
                p_txt = _fit_ellipsis(txt_val, _PILL_FS, max(10.0, cw - 12.0), bold=True)
                cells.append((True, [p_txt], p_style))
            elif c_i in box_set:
                box_txt = "" if txt_val.lower() in {"", "-", "—", "unassigned", "none"} else _fit_ellipsis(txt_val, _TD_FS, max(10.0, cw - 18.0), bold=False)
                cells.append((False, [box_txt], None))
            else:
                is_bold = c_i == primary_col
                avail_w = max(12.0, cw - _CELL_PAD_X * 2.0)
                wrapped = _wrap_text(txt_val, _TD_FS, avail_w, bold=is_bold, max_lines=3)
                max_lines = max(max_lines, len(wrapped))
                cells.append((False, wrapped, None))
        r_h = max(float(min_row_h or 22.5), 10.0 + max_lines * _LINE_H)
        prepared_rows.append((r_h, cells))

    totals_prepared: tuple[float, list[list[str]]] | None = None
    if totals_row:
        t_cells: list[list[str]] = []
        t_max_lines = 1
        for c_i in range(n_cols):
            cw = col_widths[c_i]
            val = _normalize_text(totals_row[c_i] if c_i < len(totals_row) else "")
            wrapped = _wrap_text(val, _TH_FS, max(12.0, cw - _CELL_PAD_X * 2.0), bold=True, max_lines=2)
            t_max_lines = max(t_max_lines, len(wrapped))
            t_cells.append(wrapped)
        t_h = max(26.0, 10.0 + t_max_lines * 11.0)
        totals_prepared = (t_h, t_cells)

    return {
        "headers": headers,
        "n_cols": n_cols,
        "col_widths": col_widths,
        "pill_set": pill_set,
        "box_set": box_set,
        "check_set": check_set,
        "num_cols": num_cols,
        "primary_col": primary_col,
        "prepared_rows": prepared_rows,
        "totals_prepared": totals_prepared,
    }


def _draw_page_chrome(
    vp: _VectorPage,
    *,
    w: float,
    h: float,
    margin: float,
    inner_w: float,
    title: str,
    subtitle: str,
    gen_str: str,
    right_meta: str,
    is_first: bool,
    kpis: list[tuple[str, str, str]] | None = None,
    minimal: bool = False,
    colorful_accent: bool = False,
) -> float:
    """Render page background, executive/minimal header, optional KPI cards, and return next Y."""
    if minimal:
        vp.rect(0, 0, w, h, fill="#ffffff")
        if colorful_accent:
            bar_colors = ("#4f46e5", "#0ea5e9", "#10b981", "#f59e0b", "#e11d48")
            seg_w = w / len(bar_colors)
            for idx, col in enumerate(bar_colors):
                vp.rect(idx * seg_w, 0, seg_w + 0.5, 4.0, fill=col)
        else:
            vp.rect(0, 0, w, 3.0, fill="#0f172a")
        if is_first:
            vp.text(margin, 20.0, "UDAAN : HIGH FIVE  ·  JAISALMER", size=7.2, bold=True, color="#4f46e5" if colorful_accent else "#64748b")
            fit_title = _fit_ellipsis(title, 15.5 if colorful_accent else 15.0, inner_w * 0.56, bold=True)
            vp.text(margin, 38.0, fit_title, size=15.5 if colorful_accent else 15.0, bold=True, color="#0f172a")
            fit_sub = _fit_ellipsis(subtitle, 7.8, inner_w * 0.44, bold=False)
            vp.text(w - margin, 21.0, fit_sub, size=7.8, bold=False, color="#64748b", align="right")
            vp.text(w - margin, 35.0, right_meta, size=7.8, bold=True, color="#334155", align="right")
            vp.line(margin, 46.5, w - margin, 46.5, color="#e2e8f0", lw=0.75)
            y = 55.0
            if kpis:
                gap = 10.0
                card_w = (inner_w - gap * (len(kpis) - 1)) / len(kpis)
                card_h = 42.0 if colorful_accent else 38.0
                soft_tints = {"#4f46e5": "#f5f7ff", "#10b981": "#f0fdf4", "#f59e0b": "#fffbeb", "#0ea5e9": "#f0f9ff", "#e11d48": "#fff1f2"}
                for k_i, (k_lbl, k_val, k_hex) in enumerate(kpis):
                    cx1 = margin + k_i * (card_w + gap)
                    c_bg = soft_tints.get(k_hex.lower(), "#f8fafc") if colorful_accent else "#f8fafc"
                    vp.rounded_rect(cx1, y, card_w, card_h, 6.0, fill=c_bg, stroke="#e2e8f0", lw=0.65)
                    if colorful_accent:
                        vp.rounded_rect(cx1, y, 4.0, card_h, 2.0, fill=k_hex)
                        lbl_fit = _fit_ellipsis(k_lbl, 7.0, card_w - 20.0, bold=True)
                        val_fit = _fit_ellipsis(k_val, 11.5, card_w - 20.0, bold=True)
                        vp.text(cx1 + 11.0, y + 17.5, lbl_fit, size=7.0, bold=True, color=k_hex)
                        vp.text(cx1 + 11.0, y + 33.0, val_fit, size=11.5, bold=True, color="#0f172a")
                    else:
                        vp.rect(cx1 + 8.0, y + 7.5, 16.0, 2.0, fill=k_hex)
                        lbl_fit = _fit_ellipsis(k_lbl, 6.8, card_w - 16.0, bold=True)
                        val_fit = _fit_ellipsis(k_val, 11.2, card_w - 16.0, bold=True)
                        vp.text(cx1 + 8.0, y + 19.0, lbl_fit, size=6.8, bold=True, color="#64748b")
                        vp.text(cx1 + 8.0, y + 32.0, val_fit, size=11.2, bold=True, color="#0f172a")
                y += card_h + 13.0
            return y
        cont_lbl = _fit_ellipsis(title, 9.5, inner_w * 0.58, bold=True)
        vp.text(margin, 21.5, cont_lbl, size=9.5, bold=True, color="#0f172a")
        vp.text(w - margin, 21.5, f"UDAAN : HIGH FIVE  ·  {gen_str}", size=7.5, bold=False, color="#64748b", align="right")
        vp.line(margin, 29.0, w - margin, 29.0, color="#e2e8f0", lw=0.65)
        return 38.0

    vp.rect(0, 0, w, h, fill="#f8fafc")
    hdr_h = 68.0 if is_first else 44.0
    vp.rect(0, 0, w, hdr_h, fill="#0f172a")
    vp.rect(0, hdr_h - 3.5, w * 0.56, 3.5, fill="#4f46e5")
    vp.rect(w * 0.56, hdr_h - 3.5, w * 0.44, 3.5, fill="#f59e0b")

    tag_txt = "UDAAN : HIGH FIVE  ·  JAISALMER"
    tag_fs = 7.2
    tag_w = _text_width(tag_txt, tag_fs, bold=True) + 16.0
    tag_y = 9.5 if is_first else 12.5
    vp.rounded_rect(margin, tag_y, tag_w, 15.0, 7.5, fill="#312e81", stroke="#818cf8", lw=0.6)
    vp.text(margin + 8.0, tag_y + 10.1, tag_txt, size=tag_fs, bold=True, color="#fde68a")

    if is_first:
        fit_title = _fit_ellipsis(title, 16.5, inner_w * 0.58, bold=True)
        vp.text(margin, 49.0, fit_title, size=16.5, bold=True, color="#ffffff")
        fit_sub = _fit_ellipsis(subtitle, 8.2, inner_w * 0.46, bold=False)
        vp.text(w - margin, 22.0, fit_sub, size=8.2, bold=False, color="#cbd5e1", align="right")
        vp.text(w - margin, 38.0, right_meta, size=8.2, bold=True, color="#93c5fd", align="right")
        y = hdr_h + 11.0
        if kpis:
            gap = 9.0
            card_w = (inner_w - gap * (len(kpis) - 1)) / len(kpis)
            card_h = 46.0
            for k_i, (k_lbl, k_val, k_hex) in enumerate(kpis):
                cx1 = margin + k_i * (card_w + gap)
                vp.rounded_rect(cx1, y, card_w, card_h, 6.0, fill="#ffffff", stroke="#e2e8f0", lw=0.7)
                vp.rounded_rect(cx1, y, 4.5, card_h, 2.2, fill=k_hex)
                lbl_fit = _fit_ellipsis(k_lbl, 7.2, card_w - 18.0, bold=True)
                val_fit = _fit_ellipsis(k_val, 13.0, card_w - 18.0, bold=True)
                vp.text(cx1 + 11.0, y + 17.0, lbl_fit, size=7.2, bold=True, color="#64748b")
                vp.text(cx1 + 11.0, y + 36.0, val_fit, size=13.0, bold=True, color="#0f172a")
            y += card_h + 11.0
        return y

    cont_lbl = _fit_ellipsis(f"{title} (Continued)", 10.5, inner_w - tag_w - 140.0, bold=True)
    vp.text(margin + tag_w + 10.0, 23.5, cont_lbl, size=10.5, bold=True, color="#ffffff")
    vp.text(w - margin, 23.0, gen_str, size=8.0, bold=False, color="#cbd5e1", align="right")
    return hdr_h + 10.0


def _draw_section_banner(
    vp: _VectorPage,
    *,
    margin: float,
    y: float,
    inner_w: float,
    heading: str,
    subheading: str = "",
    accent: str = "#4f46e5",
    minimal: bool = False,
) -> float:
    """Draw a section header strip above a table in multi-section reports."""
    if minimal:
        vp.rect(margin, y + 2.0, 3.0, 15.0, fill=accent)
        sub_w = min(inner_w * 0.48, _text_width(subheading, 7.8, bold=False) + 12.0) if subheading else 0.0
        fit_h = _fit_ellipsis(heading, 10.8, max(90.0, inner_w - sub_w - 18.0), bold=True)
        vp.text(margin + 9.0, y + 13.5, fit_h, size=10.8, bold=True, color="#0f172a")
        if subheading:
            fit_sub = _fit_ellipsis(subheading, 7.8, max(80.0, inner_w * 0.48), bold=True)
            vp.text(margin + inner_w, y + 13.2, fit_sub, size=7.8, bold=True, color="#475569", align="right")
        return y + 23.0

    banner_h = 25.0
    vp.rounded_rect(margin, y, inner_w, banner_h, 5.5, fill="#eef2ff", stroke="#c7d2fe", lw=0.65)
    vp.rounded_rect(margin, y, 4.5, banner_h, 2.2, fill=accent)
    sub_w = min(inner_w * 0.45, _text_width(subheading, 7.4, bold=True) + 14.0) if subheading else 0.0
    fit_h = _fit_ellipsis(heading, 9.6, max(80.0, inner_w - sub_w - 22.0), bold=True)
    vp.text(margin + 11.0, y + 16.0, fit_h, size=9.6, bold=True, color="#0f172a")
    if subheading:
        fit_sub = _fit_ellipsis(subheading, 7.4, max(60.0, inner_w * 0.45), bold=True)
        vp.text(margin + inner_w - 10.0, y + 15.8, fit_sub, size=7.4, bold=True, color=accent, align="right")
    return y + banner_h + 5.0


def _draw_table_header(
    vp: _VectorPage,
    spec: dict[str, Any],
    margin: float,
    y: float,
    inner_w: float,
    header_bg: str = "#1e293b",
    minimal: bool = False,
) -> float:
    if minimal:
        vp.rect(margin, y, inner_w, _TH_H, fill="#f1f5f9")
        vp.line(margin, y, margin + inner_w, y, color="#cbd5e1", lw=0.75)
        vp.line(margin, y + _TH_H, margin + inner_w, y + _TH_H, color="#94a3b8", lw=0.9)
        hdr_fg = "#334155"
    else:
        vp.rounded_rect(margin, y, inner_w, _TH_H, 5.0, fill=header_bg)
        vp.rect(margin, y + _TH_H - 6.0, inner_w, 6.0, fill=header_bg)
        hdr_fg = "#ffffff"
    cx = margin
    col_widths = spec["col_widths"]
    center_set = spec["pill_set"] | spec.get("box_set", set()) | spec.get("check_set", set())
    num_cols = spec["num_cols"]
    for c_i, h_txt in enumerate(spec["headers"]):
        cw = col_widths[c_i]
        txt = _fit_ellipsis(h_txt, _TH_FS, cw - _CELL_PAD_X * 2.0, bold=True)
        if c_i in center_set:
            vp.text(cx + cw / 2.0, y + 14.8, txt, size=_TH_FS, bold=True, color=hdr_fg, align="center")
        elif c_i in num_cols:
            vp.text(cx + cw - _CELL_PAD_X, y + 14.8, txt, size=_TH_FS, bold=True, color=hdr_fg, align="right")
        else:
            vp.text(cx + _CELL_PAD_X, y + 14.8, txt, size=_TH_FS, bold=True, color=hdr_fg, align="left")
        cx += cw
    return y + _TH_H


def _draw_data_row(
    vp: _VectorPage,
    spec: dict[str, Any],
    row_tuple: tuple[float, list[Any]],
    margin: float,
    y: float,
    inner_w: float,
    stripe: int,
    minimal: bool = False,
) -> float:
    row_h, cells = row_tuple
    bg = "#ffffff" if (stripe % 2 == 0) else ("#fafbfc" if minimal else "#f8fafc")
    vp.rect(margin, y, inner_w, row_h, fill=bg)
    vp.line(margin, y + row_h, margin + inner_w, y + row_h, color="#f1f5f9" if minimal else "#e2e8f0", lw=0.5)

    cx = margin
    col_widths = spec["col_widths"]
    num_cols = spec["num_cols"]
    box_set = spec.get("box_set", set())
    check_set = spec.get("check_set", set())
    for c_i in range(spec["n_cols"]):
        cw = col_widths[c_i]
        if c_i > 0 and not minimal:
            vp.line(cx, y, cx, y + row_h, color="#f1f5f9", lw=0.4)
        is_pill, lines, p_style = cells[c_i]
        if c_i in box_set:
            bx = cx + 5.5
            by = y + 3.5
            bw = max(18.0, cw - 11.0)
            bh = max(14.0, row_h - 7.0)
            vp.rounded_rect(bx, by, bw, bh, 3.5, fill="#ffffff", stroke="#94a3b8", lw=0.8)
            pre_val = lines[0] if lines else ""
            if pre_val:
                vp.text(cx + cw / 2.0, y + row_h / 2.0 + 2.8, pre_val, size=_TD_FS, bold=True, color="#0f172a", align="center")
        elif c_i in check_set:
            cb_s = min(14.0, row_h - 8.0)
            cb_x = cx + (cw - cb_s) / 2.0
            cb_y = y + (row_h - cb_s) / 2.0
            is_checked = bool(lines and lines[0] == "checked")
            vp.rounded_rect(
                cb_x,
                cb_y,
                cb_s,
                cb_s,
                2.5,
                fill="#ecfdf5" if is_checked else "#ffffff",
                stroke="#059669" if is_checked else "#475569",
                lw=0.95,
            )
            if is_checked:
                vp.line(cb_x + cb_s * 0.24, cb_y + cb_s * 0.54, cb_x + cb_s * 0.44, cb_y + cb_s * 0.74, color="#059669", lw=1.45)
                vp.line(cb_x + cb_s * 0.44, cb_y + cb_s * 0.74, cb_x + cb_s * 0.78, cb_y + cb_s * 0.28, color="#059669", lw=1.45)
        elif is_pill and p_style:
            p_bg, p_fg, p_bd = p_style
            p_txt = lines[0]
            tw = _text_width(p_txt, _PILL_FS, bold=True)
            pw = min(cw - 6.0, tw + 12.0)
            ph = 14.5
            px = cx + (cw - pw) / 2.0
            py = y + (row_h - ph) / 2.0
            vp.rounded_rect(px, py, pw, ph, 7.0, fill=p_bg, stroke=p_bd, lw=0.45 if minimal else 0.55)
            vp.text(cx + cw / 2.0, py + 9.6, p_txt, size=_PILL_FS, bold=True, color=p_fg, align="center")
        else:
            is_bold = c_i == spec.get("primary_col", 0)
            t_col = "#0f172a" if is_bold else "#334155"
            n_lines = len(lines)
            block_h = n_lines * _LINE_H
            first_base = y + (row_h - block_h) / 2.0 + 7.5
            for l_i, line_str in enumerate(lines):
                ly = first_base + l_i * _LINE_H
                if c_i in num_cols:
                    vp.text(cx + cw - _CELL_PAD_X, ly, line_str, size=_TD_FS, bold=is_bold, color=t_col, align="right")
                else:
                    vp.text(cx + _CELL_PAD_X, ly, line_str, size=_TD_FS, bold=is_bold, color=t_col, align="left")
        cx += cw
    return y + row_h


def _draw_totals_band(
    vp: _VectorPage,
    spec: dict[str, Any],
    margin: float,
    y: float,
    inner_w: float,
    accent: str = "#4f46e5",
    minimal: bool = False,
) -> float:
    t_h, t_cells = spec["totals_prepared"]
    if minimal:
        vp.rect(margin, y, inner_w, t_h, fill="#f8fafc")
        vp.line(margin, y, margin + inner_w, y, color="#0f172a", lw=0.9)
        vp.line(margin, y + t_h, margin + inner_w, y + t_h, color="#cbd5e1", lw=0.8)
        tot_fg = "#0f172a"
    else:
        y += 3.5
        vp.rounded_rect(margin, y, inner_w, t_h, 5.0, fill="#eef2ff", stroke=accent, lw=1.1)
        tot_fg = "#312e81"
    cx = margin
    col_widths = spec["col_widths"]
    pill_set = spec["pill_set"]
    num_cols = spec["num_cols"]
    for c_i in range(spec["n_cols"]):
        cw = col_widths[c_i]
        lines = t_cells[c_i]
        n_lines = len(lines)
        block_h = n_lines * 10.2
        first_base = y + (t_h - block_h) / 2.0 + 7.8
        for l_i, line_str in enumerate(lines):
            if not line_str:
                continue
            ly = first_base + l_i * 10.2
            if c_i in pill_set:
                vp.text(cx + cw / 2.0, ly, line_str, size=_TH_FS, bold=True, color=tot_fg, align="center")
            elif c_i in num_cols:
                vp.text(cx + cw - _CELL_PAD_X, ly, line_str, size=_TH_FS, bold=True, color=tot_fg, align="right")
            else:
                vp.text(cx + _CELL_PAD_X, ly, line_str, size=_TH_FS, bold=True, color=tot_fg, align="left")
        cx += cw
    return y + t_h


def _apply_footers(pages: list[_VectorPage], margin: float, w: float, footer_y: float, minimal: bool = False) -> None:
    total_pages = len(pages)
    wm_txt = _normalize_text(DEVELOPER_WATERMARK)
    for p_i, p in enumerate(pages, start=1):
        p.line(margin, footer_y, w - margin, footer_y, color="#e2e8f0" if minimal else "#cbd5e1", lw=0.6)
        p.text(margin, footer_y + 13.0, "UDAAN : HIGH FIVE  ·  Official PDF Report", size=7.2, bold=False, color="#64748b", align="left")
        p.text(w / 2.0, footer_y + 13.0, wm_txt, size=7.2 if minimal else 7.4, bold=True, color="#475569" if minimal else "#4f46e5", align="center")
        p.text(w - margin, footer_y + 13.0, f"Page {p_i} of {total_pages}", size=7.2, bold=True, color="#475569", align="right")


def render_vector_report_pdf(
    title: str,
    subtitle: str,
    headers: list[str],
    rows: list[list[Any]],
    *,
    kpi_cards: list[tuple[str, str, str]] | None = None,
    totals_row: list[Any] | None = None,
    col_weights: list[float] | None = None,
    pill_cols: set[int] | None = None,
    landscape: bool = True,
) -> io.BytesIO:
    """Render a crisp, infinite-zoom multi-page vector A4 PDF report with wrapping & @KAVIQ watermark."""
    w, h = (841.89, 595.28) if landscape else (595.28, 841.89)
    margin = 24.0
    inner_w = w - margin * 2.0
    gen_str = format_ist_display(now_ist_iso())
    kpis = (kpi_cards or [])[:5]
    footer_y = h - 30.0
    limit_y = footer_y - 10.0

    spec = _prepare_table(
        headers,
        rows,
        inner_w=inner_w,
        totals_row=totals_row,
        col_weights=col_weights,
        pill_cols=pill_cols,
    )
    prepared_rows = spec["prepared_rows"]
    totals_prepared = spec["totals_prepared"]
    total_rows = len(prepared_rows)
    tot_reserve = (totals_prepared[0] + 6.0) if totals_prepared else 0.0

    pages: list[_VectorPage] = []
    idx = 0

    while True:
        is_first = len(pages) == 0
        vp = _VectorPage(w, h)
        y = _draw_page_chrome(
            vp,
            w=w,
            h=h,
            margin=margin,
            inner_w=inner_w,
            title=title,
            subtitle=subtitle,
            gen_str=gen_str,
            right_meta=f"Generated: {gen_str}   |   Records: {total_rows}",
            is_first=is_first,
            kpis=kpis if is_first else None,
        )

        table_top = y
        y = _draw_table_header(vp, spec, margin, y, inner_w)

        if total_rows == 0 and is_first:
            vp.rect(margin, y, inner_w, 34.0, fill="#ffffff")
            vp.line(margin, y + 34.0, margin + inner_w, y + 34.0, color="#cbd5e1", lw=0.6)
            vp.text(margin + 12.0, y + 20.0, "No matching records available for this report.", size=8.5, bold=False, color="#64748b")
            y += 34.0
        else:
            row_start = idx
            while idx < total_rows:
                row_h = prepared_rows[idx][0]
                is_last_row = idx == total_rows - 1
                needed = row_h + (tot_reserve if is_last_row else 0.0)
                if (y + needed) > limit_y and idx > row_start:
                    break
                if (y + row_h) > limit_y and idx > row_start:
                    break
                y = _draw_data_row(vp, spec, prepared_rows[idx], margin, y, inner_w, idx - row_start)
                idx += 1

        draw_totals_here = idx >= total_rows and totals_prepared is not None and (y + totals_prepared[0] + 4.0) <= limit_y
        vp.line(margin, table_top + _TH_H, margin, y, color="#cbd5e1", lw=0.7)
        vp.line(margin + inner_w, table_top + _TH_H, margin + inner_w, y, color="#cbd5e1", lw=0.7)
        if not draw_totals_here:
            vp.line(margin, y, margin + inner_w, y, color="#cbd5e1", lw=0.7)
        else:
            y = _draw_totals_band(vp, spec, margin, y, inner_w)

        pages.append(vp)
        if idx >= total_rows and (totals_prepared is None or draw_totals_here):
            break

    _apply_footers(pages, margin, w, footer_y)
    return _assemble_pdf(pages)


def render_multi_section_vector_pdf(
    title: str,
    subtitle: str,
    sections: list[dict[str, Any]],
    *,
    kpi_cards: list[tuple[str, str, str]] | None = None,
    records_label: str | None = None,
    landscape: bool = True,
    minimal: bool = False,
    colorful_accent: bool = False,
) -> io.BytesIO:
    """Render a structured multi-section vector PDF (each section has a header bar, table & totals)."""
    w, h = (841.89, 595.28) if landscape else (595.28, 841.89)
    margin = 24.0
    inner_w = w - margin * 2.0
    gen_str = format_ist_display(now_ist_iso())
    kpis = (kpi_cards or [])[:5]
    footer_y = h - 30.0
    limit_y = footer_y - 10.0

    prepared_sections: list[tuple[dict[str, Any], dict[str, Any]]] = []
    for sec in sections:
        spec = _prepare_table(
            sec["headers"],
            sec["rows"],
            inner_w=inner_w,
            totals_row=sec.get("totals_row"),
            col_weights=sec.get("col_weights"),
            pill_cols=sec.get("pill_cols"),
            box_cols=sec.get("box_cols"),
            check_cols=sec.get("check_cols"),
            min_row_h=float(sec.get("min_row_h") or 22.5),
        )
        prepared_sections.append((sec, spec))

    pages: list[_VectorPage] = []

    def _new_page(is_first: bool = False) -> tuple[_VectorPage, float]:
        vp_new = _VectorPage(w, h)
        meta_r = records_label or f"Generated: {gen_str}"
        y_new = _draw_page_chrome(
            vp_new,
            w=w,
            h=h,
            margin=margin,
            inner_w=inner_w,
            title=title,
            subtitle=subtitle,
            gen_str=gen_str,
            right_meta=meta_r,
            is_first=is_first,
            kpis=kpis if is_first else None,
            minimal=minimal,
            colorful_accent=colorful_accent,
        )
        pages.append(vp_new)
        return vp_new, y_new

    vp, y = _new_page(is_first=True)
    page_has_body = False

    if not prepared_sections:
        y = _draw_section_banner(vp, margin=margin, y=y, inner_w=inner_w, heading="No Records Found", subheading="", accent="#4f46e5", minimal=minimal)
        vp.rect(margin, y, inner_w, 36.0, fill="#ffffff")
        vp.line(margin, y + 36.0, margin + inner_w, y + 36.0, color="#cbd5e1", lw=0.6)
        vp.text(margin + 12.0, y + 21.0, "No matching records available for this report.", size=8.5, bold=False, color="#64748b")
    else:
        for sec, spec in prepared_sections:
            heading = str(sec.get("heading") or "Section")
            subheading = str(sec.get("subheading") or "")
            accent = str(sec.get("accent") or "#4f46e5")
            header_bg = str(sec.get("header_bg") or "#1e293b")
            prepared_rows = spec["prepared_rows"]
            totals_prepared = spec["totals_prepared"]
            total_rows = len(prepared_rows)
            first_row_h = prepared_rows[0][0] if prepared_rows else 34.0
            min_needed = 30.0 + _TH_H + min(first_row_h, 45.0)
            if total_rows == 0 and totals_prepared:
                min_needed += totals_prepared[0] + 6.0

            if page_has_body and (sec.get("start_new_page") or (y + min_needed) > limit_y):
                vp, y = _new_page(is_first=False)
                page_has_body = False
            elif page_has_body:
                y += 14.0 if minimal else 12.0

            y = _draw_section_banner(vp, margin=margin, y=y, inner_w=inner_w, heading=heading, subheading=subheading, accent=accent, minimal=minimal)
            idx = 0
            cont = False
            while True:
                if cont:
                    vp, y = _new_page(is_first=False)
                    y = _draw_section_banner(
                        vp,
                        margin=margin,
                        y=y,
                        inner_w=inner_w,
                        heading=f"{heading} (contd.)",
                        subheading=subheading,
                        accent=accent,
                        minimal=minimal,
                    )
                table_top = y
                y = _draw_table_header(vp, spec, margin, y, inner_w, header_bg=header_bg, minimal=minimal)
                page_has_body = True

                if total_rows == 0 and not cont:
                    empty_txt = str(sec.get("empty_msg") or "No records in this section.")
                    vp.rect(margin, y, inner_w, 30.0, fill="#ffffff")
                    vp.line(margin, y + 30.0, margin + inner_w, y + 30.0, color="#cbd5e1", lw=0.6)
                    vp.text(margin + 12.0, y + 18.0, empty_txt, size=8.2, bold=False, color="#64748b")
                    y += 30.0
                else:
                    row_start = idx
                    tot_reserve = (totals_prepared[0] + 6.0) if totals_prepared else 0.0
                    while idx < total_rows:
                        row_h = prepared_rows[idx][0]
                        is_last_row = idx == total_rows - 1
                        needed = row_h + (tot_reserve if is_last_row else 0.0)
                        if (y + needed) > limit_y and idx > row_start:
                            break
                        if (y + row_h) > limit_y and idx > row_start:
                            break
                        y = _draw_data_row(vp, spec, prepared_rows[idx], margin, y, inner_w, idx - row_start, minimal=minimal)
                        idx += 1

                draw_totals_here = idx >= total_rows and totals_prepared is not None and (y + totals_prepared[0] + 4.0) <= limit_y
                if not minimal:
                    vp.line(margin, table_top + _TH_H, margin, y, color="#cbd5e1", lw=0.7)
                    vp.line(margin + inner_w, table_top + _TH_H, margin + inner_w, y, color="#cbd5e1", lw=0.7)
                if not draw_totals_here:
                    vp.line(margin, y, margin + inner_w, y, color="#cbd5e1", lw=0.7)
                else:
                    y = _draw_totals_band(vp, spec, margin, y, inner_w, accent=accent, minimal=minimal)

                if idx >= total_rows and (totals_prepared is None or draw_totals_here):
                    break
                cont = True

    _apply_footers(pages, margin, w, footer_y, minimal=minimal)
    return _assemble_pdf(pages)


def _wrap_text_lines(text: str, font_size: float, max_w: float, *, bold: bool = False, max_lines: int = 4) -> list[str]:
    clean = _normalize_text(text).strip()
    if not clean:
        return []
    words = clean.split()
    lines: list[str] = []
    cur = ""
    i = 0
    while i < len(words):
        w = words[i]
        cand = f"{cur} {w}".strip() if cur else w
        if _text_width(cand, font_size, bold) <= max_w:
            cur = cand
            i += 1
        elif cur:
            lines.append(cur)
            cur = ""
            if len(lines) >= max_lines:
                break
        else:
            lines.append(_fit_ellipsis(w, font_size, max_w, bold))
            i += 1
            if len(lines) >= max_lines:
                break
    if cur and len(lines) < max_lines:
        lines.append(cur)
    return lines[:max_lines]


def render_single_invoice_vector_pdf(
    inv: dict[str, Any],
    settings: dict[str, Any] | None = None,
) -> io.BytesIO:
    """Render a crisp, ultra-lightweight single-invoice A4 vector PDF (Pending Bill or VIP Paid Receipt)."""
    cfg = settings or {}
    w, h = 595.28, 841.89  # A4 Portrait
    margin = 38.0
    inner_w = w - 2.0 * margin
    vp = _VectorPage(w, h)

    inv_no = str(inv.get("invoice_no") or "UH5-INV").strip()
    is_paid = str(inv.get("invoice_status") or "Pending").strip() == "Paid"
    name = str(inv.get("delegate_name") or "Delegate").strip()
    slab_label = str(inv.get("slab_label") or "UDAAN Pass").strip()
    entry_count = max(1, int(inv.get("entry_count") or 1))
    total_amt = int(inv.get("total_amount") or 0)
    unit_amt = int(inv.get("unit_price") or round(total_amt / entry_count) or total_amt)
    zone = str(inv.get("zone") or "Zone 3").strip()
    food = str(inv.get("food") or "Regular").strip()
    partner_food = str(inv.get("partner_food") or "").strip()
    meal_str = f"{food}" + (f" / Partner: {partner_food}" if partner_food and partner_food != food else "")
    reg_id = inv.get("registration_id")
    reg_ref = f"UDAAN-{int(reg_id):04d}" if reg_id else "Direct Hub Entry"
    utr_ref = str(inv.get("utr_ref") or "").strip() or "Verified in UDAAN HUB"
    pay_mode = str(inv.get("payment_method") or "UPI").strip()
    sender_email = str(cfg.get("sender_email") or "kaviqstudio17@gmail.com").strip()
    organizer = str(cfg.get("organizer") or "Rotaract Club of Patan").strip()
    dates = str(cfg.get("dates") or "8-10 January 2027").strip()
    venue = str(cfg.get("venue") or "SKK The Fern Jaisal, Jaisalmer, Rajasthan, India").strip()
    upi_vpa = str(cfg.get("upi_vpa") or "paytm.s2ueqzc@pty").strip()
    upi_payee = str(cfg.get("upi_payee") or "Paytm").strip()

    issued_raw = str(inv.get("created_at") or now_ist_iso())
    issued_ist = format_ist_display(issued_raw)

    raw_email = str(inv.get("email") or "").strip()
    if raw_email.lower() in {"none", "null", "nan", "n/a", "na", "-"}:
        raw_email = ""
    raw_phone = str(inv.get("phone") or "").strip()
    if raw_phone.lower() in {"none", "null", "nan", "n/a", "na", "-"}:
        raw_phone = ""
    contact_parts = [p for p in (raw_phone, raw_email) if p]
    contact_line = "  |  ".join(contact_parts) if contact_parts else "Delegate contact linked in UDAAN HUB"

    # Background + Header
    vp.rect(0, 0, w, h, fill="#ffffff")
    if is_paid:
        vp.rect(0, 0, w, 108.0, fill="#064e3b")
        vp.rect(0, 104.0, w, 4.0, fill="#f59e0b")
        vp.rounded_rect(margin, 18.0, 152.0, 18.0, 9.0, fill="#047857", stroke="#fcd34d", lw=0.7)
        vp.text(margin + 76.0, 29.8, "PAID  ·  VIP PASS RECEIPT", size=7.6, bold=True, color="#fef3c7", align="center")
        vp.text(margin, 58.0, "UDAAN : HIGH FIVE", size=20.0, bold=True, color="#ffffff")
        vp.text(margin, 75.0, _fit_ellipsis(f"{organizer}  ·  {dates}", 9.0, inner_w * 0.58), size=9.0, bold=False, color="#d1fae5")
        vp.text(margin, 90.0, _fit_ellipsis(venue, 8.0, inner_w * 0.58), size=8.0, bold=False, color="#a7f3d0")
        vp.text(w - margin, 32.0, "RECEIPT NO.", size=7.2, bold=True, color="#fcd34d", align="right")
        vp.text(w - margin, 50.0, inv_no, size=12.5, bold=True, color="#ffffff", align="right")
        vp.text(w - margin, 67.0, f"Issued: {issued_ist}", size=8.0, bold=False, color="#d1fae5", align="right")
        vp.text(w - margin, 83.0, f"Ref: {reg_ref}", size=8.0, bold=True, color="#ffffff", align="right")
        y = 128.0
    else:
        vp.rect(0, 0, w, 5.0, fill="#1e1b4b")
        vp.text(margin, 31.0, "PAYMENT INVOICE", size=8.5, bold=True, color="#4f46e5")
        vp.text(margin, 54.0, "UDAAN : HIGH FIVE", size=20.0, bold=True, color="#0f172a")
        vp.text(margin, 71.0, _fit_ellipsis(f"{organizer}  ·  {dates}", 9.0, inner_w * 0.58), size=9.0, bold=False, color="#475569")
        vp.text(margin, 85.0, _fit_ellipsis(venue, 8.0, inner_w * 0.58), size=8.0, bold=False, color="#64748b")
        vp.text(w - margin, 31.0, "INVOICE NO.", size=7.2, bold=True, color="#64748b", align="right")
        vp.text(w - margin, 48.0, inv_no, size=12.5, bold=True, color="#0f172a", align="right")
        vp.text(w - margin, 64.0, f"Issued: {issued_ist}", size=8.0, bold=False, color="#475569", align="right")
        vp.text(w - margin, 79.0, f"Ref: {reg_ref}", size=8.0, bold=True, color="#334155", align="right")
        vp.line(margin, 98.0, w - margin, 98.0, color="#cbd5e1", lw=0.85)
        y = 116.0

    # Billed To / Pass Holder Card
    card_bg = "#ecfdf5" if is_paid else "#f8fafc"
    card_bd = "#86efac" if is_paid else "#cbd5e1"
    vp.rounded_rect(margin, y, inner_w, 86.0, 8.0, fill=card_bg, stroke=card_bd, lw=0.8)
    vp.text(margin + 16.0, y + 20.0, "VIP PASS HOLDER" if is_paid else "BILLED TO", size=7.6, bold=True, color="#047857" if is_paid else "#4f46e5")
    name_size = 18.0 if len(name) <= 26 else (15.0 if len(name) <= 38 else 12.5)
    vp.text(margin + 16.0, y + 43.0, _fit_ellipsis(name, name_size, inner_w - 200.0, bold=True), size=name_size, bold=True, color="#0f172a")
    vp.text(margin + 16.0, y + 63.0, _fit_ellipsis(contact_line, 8.6, inner_w - 200.0), size=8.6, bold=False, color="#334155")
    vp.text(margin + 16.0, y + 77.0, f"Hub Seating & Catering: {zone}  ·  {meal_str}", size=8.0, bold=True, color="#065f46" if is_paid else "#475569")

    badge_txt = "PAID · SEAT LOCKED" if is_paid else "PAYMENT PENDING"
    badge_bg = "#166534" if is_paid else "#fef3c7"
    badge_fg = "#ffffff" if is_paid else "#b45309"
    badge_bd = "#166534" if is_paid else "#f59e0b"
    bw = max(136.0, _text_width(badge_txt, 8.4, bold=True) + 22.0)
    vp.rounded_rect(w - margin - 14.0 - bw, y + 18.0, bw, 22.0, 11.0, fill=badge_bg, stroke=badge_bd, lw=0.7)
    vp.text(w - margin - 14.0 - bw / 2.0, y + 32.0, badge_txt, size=8.4, bold=True, color=badge_fg, align="center")
    vp.text(w - margin - 14.0, y + 58.0, f"₹{total_amt:,}/-", size=16.5, bold=True, color="#0f172a", align="right")
    vp.text(w - margin - 14.0, y + 74.0, "No payment due" if is_paid else "Payable via UPI", size=7.8, bold=False, color="#047857" if is_paid else "#b45309", align="right")
    y += 106.0

    # Itemized Pass Allocation Table
    is_couple = "couple" in slab_label.lower() or "do dil" in slab_label.lower() or "couple" in str(inv.get("slab_key") or "").lower()
    qty_lbl = f"{entry_count} {'couple' if is_couple else 'delegate'}{'s' if entry_count > 1 else ''}"
    spec = _prepare_table(
        ["Pass Category / Slab", "Quantity", "Zone & Meal", "Unit Rate", "Total INR"],
        [[slab_label, qty_lbl, f"{zone} · {meal_str}", f"₹{unit_amt:,}", f"₹{total_amt:,}"]],
        inner_w=inner_w,
        totals_row=["TOTAL AMOUNT" if not is_paid else "TOTAL SETTLED", "", zone, "", f"₹{total_amt:,}/-"],
        col_weights=[2.1, 1.0, 1.7, 1.0, 1.1],
    )
    y = _draw_section_banner(
        vp,
        margin=margin,
        y=y,
        inner_w=inner_w,
        heading="Pass & Registration Summary",
        subheading="Conference Fee, Seating Zone & Catering Allocation",
        accent="#047857" if is_paid else "#4f46e5",
        minimal=True,
    )
    y = _draw_table_header(vp, spec, margin, y, inner_w, header_bg="#064e3b" if is_paid else "#0f172a", minimal=True)
    for row_t in spec["prepared_rows"]:
        y = _draw_data_row(vp, spec, row_t, margin, y, inner_w, 0, minimal=True)
    y = _draw_totals_band(vp, spec, margin, y, inner_w, accent="#047857" if is_paid else "#4f46e5", minimal=True)
    y += 24.0

    # Bottom Settlement / Payment Instructions Panel
    if is_paid:
        vp.rounded_rect(margin, y, inner_w, 124.0, 8.0, fill="#f0fdf4", stroke="#86efac", lw=0.8)
        vp.text(margin + 16.0, y + 22.0, "OFFICIAL SETTLEMENT CONFIRMATION", size=8.6, bold=True, color="#166534")
        vp.line(margin + 16.0, y + 30.0, w - margin - 16.0, y + 30.0, color="#bbf7d0", lw=0.7)
        vp.text(margin + 16.0, y + 49.0, f"Payment Mode: {pay_mode}", size=9.2, bold=True, color="#0f172a")
        vp.text(margin + 16.0, y + 66.0, f"UTR / Reference: {utr_ref}", size=9.2, bold=False, color="#334155")
        vp.text(margin + 16.0, y + 83.0, f"Registration Record: {reg_ref}  (Verified & Counted in UDAAN HUB)", size=9.0, bold=False, color="#065f46")
        vp.text(margin + 16.0, y + 106.0, "OFFICIAL SEAT LOCKED · NO PAYMENT DUE  ·  Present this VIP Receipt & Reg ID at Check-In Desk.", size=8.2, bold=True, color="#15803d")
        y += 144.0
    else:
        vp.rounded_rect(margin, y, inner_w, 152.0, 8.0, fill="#fffbeb", stroke="#fcd34d", lw=0.85)
        vp.text(margin + 16.0, y + 22.0, "HOW TO PAY & CONFIRM YOUR PASS", size=8.6, bold=True, color="#b45309")
        vp.line(margin + 16.0, y + 30.0, w - margin - 16.0, y + 30.0, color="#fde68a", lw=0.7)
        vp.text(margin + 16.0, y + 49.0, f"1. Open GPay, PhonePe, Paytm or any UPI app and pay exact  ₹{total_amt:,}/-", size=9.0, bold=True, color="#0f172a")
        vp.text(margin + 16.0, y + 67.0, f"2. UPI ID:  {upi_vpa}   (Payee: {upi_payee})", size=9.2, bold=True, color="#1e1b4b")
        vp.text(margin + 16.0, y + 86.0, f"3. Share your payment screenshot + Invoice No. {inv_no} on WhatsApp or reply to {sender_email}.", size=8.8, bold=False, color="#334155")
        vp.text(margin + 16.0, y + 105.0, "4. Once approved in UDAAN HUB, your VIP Paid Receipt will be issued automatically.", size=8.6, bold=False, color="#475569")
        vp.text(margin + 16.0, y + 132.0, f"Questions? Contact Organizing Desk ({organizer}) · {sender_email}", size=8.0, bold=True, color="#92400e")
        y += 172.0

    # Official Watermark & Footer
    vp.line(margin, h - 56.0, w - margin, h - 56.0, color="#e2e8f0", lw=0.7)
    vp.text(margin, h - 41.0, f"Official Billing Desk: {sender_email}  ·  {organizer}", size=7.8, bold=False, color="#64748b")
    vp.text(w - margin, h - 41.0, f"Generated: {issued_ist}", size=7.8, bold=False, color="#64748b", align="right")
    vp.text(w / 2.0, h - 25.0, DEVELOPER_WATERMARK, size=7.8, bold=True, color="#475569", align="center")
    return _assemble_pdf([vp])
