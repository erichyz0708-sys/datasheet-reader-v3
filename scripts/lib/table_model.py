#!/usr/bin/env python3
"""True 2D table grid model and table-scoped footnote engine for semiconductor datasheets.

Builds structured 2D tables (`Table2D` -> `TableCell`) from PDF vector borders,
word coordinates, row spacing, and header column alignment. Explicitly models:
- Vertical merged cells (`row_span > 1`) and horizontal merged cells (`col_span > 1`)
- Multi-level headers (e.g. device/package/pin-count stacked headers)
- Packed multi-subrow cells with subgroup/variant inheritance (e.g. Onsemi LDOs, ADI ADCs)
- Cross-page continuation tables (`(continued)` / `(续)`)
- Empty cell semantics (`inherited` vs `not_specified` vs `not_applicable` vs `extraction_failed`)
- Strict table-scoped footnotes keyed by `doc_id | revision | table_id | footnote_id`
  with `table_start_page`, `table_end_page`, `footnote_page`, and exact `bbox`.
"""

from __future__ import annotations

import argparse
import contextlib
import io
import json
import re
import sys
from dataclasses import dataclass, field
from pathlib import Path
from typing import Any

try:
    import fitz  # PyMuPDF
    if hasattr(fitz, "TOOLS"):
        fitz.TOOLS.mupdf_display_errors(False)
        if hasattr(fitz.TOOLS, "mupdf_display_warnings"):
            fitz.TOOLS.mupdf_display_warnings(False)
except ImportError as exc:  # pragma: no cover
    raise ImportError("PyMuPDF (fitz) is required for table_model.py") from exc


def configure_stdio_utf8() -> None:
    """Force UTF-8 on stdout/stderr/stdin to avoid Windows CP936/GBK decode/encode crashes."""
    for stream_name in ("stdout", "stderr"):
        stream = getattr(sys, stream_name, None)
        if stream is not None and hasattr(stream, "reconfigure"):
            try:
                stream.reconfigure(encoding="utf-8", errors="replace")
            except Exception:
                pass
    stdin = getattr(sys, "stdin", None)
    if stdin is not None and hasattr(stdin, "reconfigure"):
        try:
            stdin.reconfigure(encoding="utf-8", errors="replace")
        except Exception:
            pass


# Legacy Greek / Symbol font control-character & Windows Symbol PUA mapping
_INTERLEAF_GREEK_MAP = {
    "\x02": "µ",
    "\x03": "Ω",
    "\x04": "θ",
    "\x05": "Δ",
    "\uf02d": "-",
    "\uf0b0": "°",
    "\uf06d": "µ",
    "\uf0b1": "±",
    "\uf057": "Ω",
    "\uf044": "Δ",
    "\uf071": "θ",
    "\uf0a3": "≤",
    "\uf0b3": "≥",
    "\uf0b4": "×",
}

_DASH_CHARS = "\u2010\u2011\u2012\u2013\u2014\u2015\u2212\ufe58\ufe63\uff0d"

SECTION_HEADING_RE = re.compile(
    r"^(?:(\d+(?:\.\d+){0,3})\s+([A-Za-z\u4e00-\u9fff].{1,90}))$"
)
ALL_CAPS_SECTION_RE = re.compile(
    r"^(?:ABSOLUTE\s+MAXIMUM\s+RATINGS|MAXIMUM\s+RATINGS|RECOMMENDED\s+OPERATING\s+CONDITIONS|"
    r"OPERATING\s+CONDITIONS|ELECTRICAL\s+CHARACTERISTICS|THERMAL\s+(?:INFORMATION|CHARACTERISTICS)|"
    r"TIMING\s+(?:SPECIFICATIONS|CHARACTERISTICS)|SPECIFICATIONS|PIN\s+(?:FUNCTIONS|CONFIGURATION|DESCRIPTIONS?)|"
    r"ORDERING\s+(?:INFORMATION|GUIDE)|TYPICAL\s+APPLICATIONS)(?:\s*\((?:continued|cont\.?)\))?$",
    re.IGNORECASE,
)
TABLE_CAPTION_RE = re.compile(
    r"^\s*((?:Table|TABLE|表)\s*[A-Za-z0-9]+(?:[-.][A-Za-z0-9]+)*)\s*(?:[.:：—–\-]|\s)\s*(.*)$"
)
BOILERPLATE_RE = re.compile(
    r"(?:Copyright\s*©|Submit\s+Document\s+Feedback|www\.(?:ti|analog|st|onsemi|espressif)\.com|"
    r"Product\s+Folder\s+Links|Share\s+Feedback|Your\s+Opinion\s+Matters|反馈文档意见|"
    r"All\s+rights\s+reserved|Page\s+\d+\s+of\s+\d+|^\d+/\d+$)",
    re.IGNORECASE,
)

NOT_SPECIFIED_TOKENS = {"", "-", "–", "—", "−", "--", "---", "…", "..."}
NOT_APPLICABLE_RE = re.compile(r"^(?:N/A|n/a|NA|not\s+applicable|Not\s+Applicable|NOT\s+APPLICABLE|不适用|无)$")

# Column role detection patterns
_COL_ROLE_PATTERNS: list[tuple[str, re.Pattern[str]]] = [
    ("min", re.compile(r"^(?:min\.?|最小值|下限)$", re.IGNORECASE)),
    ("typ", re.compile(r"^(?:typ\.?|nom\.?|typical|nominal|典型值|标称值)$", re.IGNORECASE)),
    ("max", re.compile(r"^(?:max\.?|最大值|上限)$", re.IGNORECASE)),
    ("unit", re.compile(r"^(?:units?|单位)$", re.IGNORECASE)),
    ("symbol", re.compile(r"^(?:symbol|sym\.?|符号|标志)$", re.IGNORECASE)),
    ("cond", re.compile(r"^(?:test\s*conditions?(?:/comments)?|conditions?|说明|测试条件|条件|备注)$", re.IGNORECASE)),
    ("value", re.compile(r"^(?:value|values|limit|limits|rating|ratings|规格|数值|额定值)$", re.IGNORECASE)),
    ("param", re.compile(r"^(?:parameter|parameters|characteristic|characteristics|rating|ratings|thermal\s*metric|参数|特性|项目)$", re.IGNORECASE)),
]

# Variant line detector inside packed cells (e.g. "1.5 V", "3.3 V", "12 V", "Adjustable")
_VARIANT_PREFIX_RE = re.compile(
    r"^(Adjustable|Fixed|\d+(?:\.\d+)?\s*V(?:\s+Fixed)?|Case\s+[A-Z0-9]+\s*\([^)]+\)|"
    r"NCP\d+[A-Z]*|NCV\d+[A-Z]*|STM32[A-Z0-9]+|AD\d+[A-Z]*|TPS\d+[A-Z]*)\b",
    re.IGNORECASE,
)


def decode_span_text(text: str, font_name: str = "") -> str:
    """Decode legacy Symbol/Greek control-character & Windows Symbol PUA glyphs while preserving normal text."""
    if not text:
        return ""
    if any((ord(ch) < 32 and ch not in "\t\n\r") or (0xF000 <= ord(ch) <= 0xF0FF) for ch in text):
        return "".join(_INTERLEAF_GREEK_MAP.get(ch, ch) for ch in text)
    return text


def normalize_dashes(text: str) -> str:
    out = text or ""
    for ch in _DASH_CHARS:
        out = out.replace(ch, "-")
    return out


def canonical_table_id(table_id: str) -> str:
    """Canonicalize English and Chinese table IDs ('表5-1' -> 'table 5-1', 'Table  18' -> 'table 18')."""
    s = " ".join(str(table_id or "").strip().split())
    if not s:
        return ""
    s = re.sub(r"^表\s*", "table ", s)
    s = re.sub(r"^table\s*", "table ", s, flags=re.IGNORECASE)
    return s.lower().strip()


def infer_section_category(heading: str) -> str:
    low = (heading or "").lower()
    if any(k in low for k in ("absolute maximum", "maximum rating", "limiting value", "绝对最大", "极限参数", "最大额定")):
        return "abs_max"
    if any(k in low for k in ("recommended operating", "operating condition", "general operating", "建议工作", "推荐工作")):
        return "recommended"
    if any(k in low for k in ("thermal", "热阻", "热特性", "封装热")):
        return "thermal"
    if any(k in low for k in ("esd", "静电")):
        return "esd"
    if any(k in low for k in ("timing", "switching", "ac characteristics", "dynamic characteristics", "时序")):
        return "timing"
    if any(k in low for k in ("electrical", "dc characteristics", "static characteristics", "specification", "电气特性", "直流特性")):
        return "electrical"
    if any(k in low for k in ("pin ", "pinout", "pinning", "引脚", "管脚")):
        return "pin"
    if any(k in low for k in ("register", "寄存器")):
        return "register"
    return "other"


@dataclass
class TableCell:
    row: int
    column: int
    row_span: int = 1
    col_span: int = 1
    text: str = ""
    bbox: tuple[float, float, float, float] = (0.0, 0.0, 0.0, 0.0)
    inherited_from: tuple[int, int] | None = None
    source_page: int = 1
    cell_kind: str = "value"  # value | inherited | not_specified | not_applicable | extraction_failed | header | subgroup
    superscript_fns: list[str] = field(default_factory=list)

    def to_dict(self) -> dict[str, Any]:
        return {
            "row": self.row,
            "column": self.column,
            "row_span": self.row_span,
            "col_span": self.col_span,
            "text": self.text,
            "bbox": [round(float(v), 2) for v in self.bbox],
            "inherited_from": list(self.inherited_from) if self.inherited_from is not None else None,
            "source_page": self.source_page,
            "cell_kind": self.cell_kind,
            "superscript_fns": list(self.superscript_fns),
        }


@dataclass
class FootnoteRecord:
    doc_id: str
    revision: str
    table_id: str
    footnote_id: str
    text: str
    table_start_page: int
    table_end_page: int
    footnote_page: int
    bbox: tuple[float, float, float, float]

    @property
    def scope_key(self) -> str:
        return f"{self.doc_id}|{self.revision}|{canonical_table_id(self.table_id)}|{self.footnote_id}"

    def to_dict(self) -> dict[str, Any]:
        return {
            "scope_key": self.scope_key,
            "doc_id": self.doc_id,
            "revision": self.revision,
            "table_id": self.table_id,
            "footnote_id": self.footnote_id,
            "text": self.text,
            "table_start_page": self.table_start_page,
            "table_end_page": self.table_end_page,
            "footnote_page": self.footnote_page,
            "bbox": [round(float(v), 2) for v in self.bbox],
        }


@dataclass
class Table2D:
    table_id: str
    title: str
    section: str
    section_category: str
    start_page: int
    end_page: int
    bbox_by_page: dict[int, tuple[float, float, float, float]]
    header_rows: list[int]
    col_headers: list[str]
    col_roles: list[str]
    rows: list[list[TableCell]]
    footnotes: dict[str, FootnoteRecord] = field(default_factory=dict)
    table_conditions: str = ""
    header_footnotes: set[str] = field(default_factory=set)
    col_footnotes: dict[str, set[str]] = field(default_factory=lambda: {"min": set(), "typ": set(), "max": set(), "cond": set()})
    is_continuation: bool = False
    is_bordered: bool = True

    def to_dict(self) -> dict[str, Any]:
        return {
            "table_id": self.table_id,
            "title": self.title,
            "section": self.section,
            "section_category": self.section_category,
            "start_page": self.start_page,
            "end_page": self.end_page,
            "bbox_by_page": {str(k): [round(v, 2) for v in b] for k, b in self.bbox_by_page.items()},
            "header_rows": list(self.header_rows),
            "col_headers": list(self.col_headers),
            "col_roles": list(self.col_roles),
            "row_count": len(self.rows),
            "col_count": len(self.col_roles),
            "table_conditions": self.table_conditions,
            "header_footnotes": sorted(self.header_footnotes),
            "cells": [[c.to_dict() for c in r] for r in self.rows],
            "footnotes": {k: v.to_dict() for k, v in self.footnotes.items()},
        }


@dataclass
class _SpanItem:
    x0: float
    y0: float
    x1: float
    y1: float
    text: str
    size: float
    font: str
    is_sup: bool = False
    is_sub: bool = False


_FIND_TABLES_CACHE: dict[tuple[int, int], Any] = {}


def safe_find_tables(page: fitz.Page) -> Any:
    """Invoke PyMuPDF page.find_tables() while suppressing stdout advisory banners and caching per page."""
    key = (id(page.parent), page.number)
    cached = _FIND_TABLES_CACHE.get(key)
    if cached is not None:
        return cached
    if len(_FIND_TABLES_CACHE) > 256:
        _FIND_TABLES_CACHE.clear()
    with contextlib.redirect_stdout(io.StringIO()):
        res = page.find_tables()
    _FIND_TABLES_CACHE[key] = res
    return res


def _extract_page_spans(page: fitz.Page) -> list[_SpanItem]:
    """Extract all non-empty text spans with font-aware Greek/Symbol decoding."""
    out: list[_SpanItem] = []
    pdict = page.get_text("dict")
    for block in pdict.get("blocks", []):
        if block.get("type") != 0:
            continue
        for line in block.get("lines", []):
            raw_spans = [s for s in line.get("spans", []) if s.get("text", "").strip()]
            if not raw_spans:
                continue
            max_sz = max(s["size"] for s in raw_spans)
            # Dominant baseline y1 of normal-sized spans on this line
            main_y1s = [s["bbox"][3] for s in raw_spans if s["size"] >= max_sz * 0.85]
            base_y1 = max(main_y1s) if main_y1s else max(s["bbox"][3] for s in raw_spans)
            for s in raw_spans:
                txt = decode_span_text(s["text"], s.get("font", ""))
                if not txt.strip():
                    continue
                x0, y0, x1, y1 = s["bbox"]
                sz = float(s["size"])
                is_sup = (
                    (sz < max_sz * 0.84 and y1 < base_y1 - 1.0)
                    or (y1 < base_y1 - 2.2 and re.match(r"^\d{1,2}(?:\s*,\s*\d{1,2})*$", txt.strip()) is not None)
                )
                is_sub = (sz < max_sz * 0.84 and y1 > base_y1 + 0.6)
                out.append(_SpanItem(x0, y0, x1, y1, txt, sz, s.get("font", ""), is_sup=is_sup, is_sub=is_sub))
    return out


def _classify_cell_kind(text: str, role: str, is_header: bool = False, is_subgroup: bool = False, is_inherited: bool = False) -> str:
    if is_header:
        return "header"
    if is_subgroup:
        return "subgroup"
    if is_inherited:
        return "inherited"
    s = text.strip()
    if "\ufffd" in s or any(ord(ch) < 32 and ch not in "\t\n\r" for ch in s):
        return "extraction_failed"
    if role != "unit" and NOT_APPLICABLE_RE.match(s):
        return "not_applicable"
    norm_s = normalize_dashes(s)
    if norm_s in NOT_SPECIFIED_TOKENS:
        return "not_specified"
    return "value"


def _classify_col_role(header_text: str) -> str:
    clean = re.sub(r"[\(\[]\d+[\)\]]", "", header_text or "")
    clean = re.sub(r"\d+$", "", clean).strip()
    clean = " ".join(clean.split())
    if not clean:
        return "other"
    for role, pat in _COL_ROLE_PATTERNS:
        if pat.match(clean):
            return role
    low = clean.lower()
    if any(k in low for k in ("min", "最小值")) and not any(k in low for k in ("max", "typ", "unit")):
        return "min"
    if any(k in low for k in ("typ", "nom", "典型")) and not any(k in low for k in ("min", "max", "unit")):
        return "typ"
    if any(k in low for k in ("max", "最大值")) and not any(k in low for k in ("min", "typ", "unit")):
        return "max"
    if any(k in low for k in ("unit", "单位")):
        return "unit"
    if any(k in low for k in ("symbol", "符号")):
        return "symbol"
    if any(k in low for k in ("condition", "comment", "说明", "测试条件")):
        return "cond"
    if any(k in low for k in ("parameter", "characteristic", "参数", "特性", "thermal metric")):
        return "param"
    if any(k in low for k in ("rating", "value", "limit", "额定", "数值")):
        return "value"
    return "other"


def _spans_in_rect(spans: list[_SpanItem], rect: tuple[float, float, float, float], pad: float = 1.5) -> list[_SpanItem]:
    x0, y0, x1, y1 = rect
    out: list[_SpanItem] = []
    for sp in spans:
        cx = 0.5 * (sp.x0 + sp.x1)
        cy = 0.5 * (sp.y0 + sp.y1)
        if (x0 - pad) <= cx <= (x1 + pad) and (y0 - pad) <= cy <= (y1 + pad):
            out.append(sp)
    return out


def _group_spans_into_lines(spans: list[_SpanItem], y_tol: float = 3.5) -> list[dict[str, Any]]:
    """Cluster spans into visual lines keeping subscripts/superscripts attached to their baseline."""
    if not spans:
        return []
    # Sort by dominant baseline (subscripts slightly adjusted up, superscripts slightly adjusted down)
    def _anchor_y(sp: _SpanItem) -> float:
        if sp.is_sub:
            return sp.y0 - 1.5
        if sp.is_sup:
            return sp.y1 + 1.5
        return 0.5 * (sp.y0 + sp.y1)

    ordered = sorted(spans, key=lambda s: (_anchor_y(s), s.x0))
    lines: list[dict[str, Any]] = []
    for sp in ordered:
        ay = _anchor_y(sp)
        placed = False
        for ln in lines:
            if abs(ay - ln["anchor_y"]) <= y_tol:
                ln["spans"].append(sp)
                if not sp.is_sub and not sp.is_sup:
                    ln["normal_ys"].append(0.5 * (sp.y0 + sp.y1))
                    ln["anchor_y"] = sum(ln["normal_ys"]) / len(ln["normal_ys"])
                placed = True
                break
        if not placed:
            lines.append({
                "anchor_y": ay,
                "normal_ys": [0.5 * (sp.y0 + sp.y1)] if not (sp.is_sub or sp.is_sup) else [],
                "spans": [sp],
            })

    result: list[dict[str, Any]] = []
    for ln in sorted(lines, key=lambda l: l["anchor_y"]):
        sps_raw = sorted(ln["spans"], key=lambda s: s.x0)
        # Deduplicate legacy PostScript faux-bold double-printed identical spans (offset < 1.5 pt)
        sps: list[_SpanItem] = []
        for sp in sps_raw:
            if sps and sp.text.strip() == sps[-1].text.strip() and abs(sp.x0 - sps[-1].x0) <= 1.5 and abs(sp.y0 - sps[-1].y0) <= 1.5:
                continue
            sps.append(sp)
        parts: list[str] = []
        sup_fns: list[str] = []
        prev_x1: float | None = None
        for idx, sp in enumerate(sps):
            t = sp.text
            st = t.strip()
            if sp.is_sup and re.match(r"^\d{1,2}(?:\s*,\s*\d{1,2})*$", st):
                for num in re.findall(r"\d{1,2}", st):
                    if num not in sup_fns:
                        sup_fns.append(num)
                # Keep superscript numbers only if part of an expression or don't pollute plain numbers
                if idx > 0 and re.search(r"[A-Za-z\u4e00-\u9fff0-9)]$", sps[idx - 1].text.strip()):
                    # Record as footnote marker without breaking adjacent numeric parsing
                    continue
            if prev_x1 is not None:
                gap = sp.x0 - prev_x1
                if gap > 1.8 and not sp.is_sub and not (parts and parts[-1].endswith(("(", "-", "/", "–", "—"))):
                    parts.append(" ")
            parts.append(t)
            prev_x1 = sp.x1
        text = " ".join("".join(parts).split())
        # Also detect inline "(1)" or "(Note 4)" footnote refs
        for m in re.finditer(r"(?:\(\s*Notes?\s*|\(\s*)(\d{1,2})(?:\s*(?:and|,)\s*(\d{1,2}))?\s*\)", text, re.IGNORECASE):
            for g in (m.group(1), m.group(2)):
                if g and g not in sup_fns:
                    sup_fns.append(g)
        x0 = min(s.x0 for s in sps)
        y0 = min(s.y0 for s in sps)
        x1 = max(s.x1 for s in sps)
        y1 = max(s.y1 for s in sps)
        result.append({
            "text": text,
            "x0": x0,
            "y0": y0,
            "x1": x1,
            "y1": y1,
            "y_mid": 0.5 * (y0 + y1),
            "sup_fns": sup_fns,
            "spans": sps,
        })
    return result


def _merge_sub_lines_text(lines: list[dict[str, Any]]) -> tuple[str, list[str], tuple[float, float, float, float]]:
    if not lines:
        return "", [], (0.0, 0.0, 0.0, 0.0)
    txt = " ".join(ln["text"] for ln in lines if ln["text"]).strip()
    fns: list[str] = []
    for ln in lines:
        for f in ln["sup_fns"]:
            if f not in fns:
                fns.append(f)
    bbox = (
        min(ln["x0"] for ln in lines),
        min(ln["y0"] for ln in lines),
        max(ln["x1"] for ln in lines),
        max(ln["y1"] for ln in lines),
    )
    return txt, fns, bbox


def _detect_header_subcolumns(
    spans: list[_SpanItem],
    col_bbox: tuple[float, float, float, float],
) -> list[tuple[str, float, float]] | None:
    """If a bordered header cell contains multiple distinct spec column headers (e.g. TI 'MIN MAX'), split it."""
    cell_spans = _spans_in_rect(spans, col_bbox, pad=1.5)
    if not cell_spans:
        return None
    # Group into words by horizontal gap
    words: list[tuple[str, float, float]] = []
    for sp in sorted(cell_spans, key=lambda s: s.x0):
        for tok in sp.text.split():
            words.append((tok, sp.x0, sp.x1))
    # Only split if we find >=2 distinct spec keywords like MIN/TYP/MAX/NOM/UNIT in separate horizontal positions
    found: list[tuple[str, float, float]] = []
    for tok, x0, x1 in words:
        role = _classify_col_role(tok)
        if role in ("min", "typ", "max", "unit", "value"):
            if not found or abs(x0 - found[-1][1]) > 14.0:
                found.append((tok, x0, x1))
    if len(found) >= 2:
        # Build non-overlapping x-intervals within col_bbox
        cx0, _, cx1, _ = col_bbox
        bands: list[tuple[str, float, float]] = []
        for idx, (tok, x0, x1) in enumerate(found):
            left = cx0 if idx == 0 else 0.5 * (found[idx - 1][2] + x0)
            right = cx1 if idx == len(found) - 1 else 0.5 * (x1 + found[idx + 1][1])
            bands.append((tok, left, right))
        return bands
    return None


def _build_bordered_table_2d(
    page: fitz.Page,
    page_num: int,
    tb: Any,
    page_spans: list[_SpanItem],
    table_id: str,
    title: str,
    section: str,
    section_category: str,
    table_conditions: str,
    pending_header_fns: set[str],
    is_continuation: bool = False,
) -> Table2D | None:
    """Convert a PyMuPDF detected bordered table into a true 2D Table2D with merged cells & unpacked sub-rows."""
    raw_rows = tb.rows
    if not raw_rows or tb.col_count < 2:
        return None

    n_raw_r = len(raw_rows)
    n_raw_c = tb.col_count

    # Extract raw cell bbox matrix (None means covered by a merged span)
    raw_bboxes: list[list[tuple[float, float, float, float] | None]] = [
        [tuple(c) if c is not None else None for c in r.cells] for r in raw_rows
    ]
    row_ys: list[tuple[float, float]] = [(float(r.bbox[1]), float(r.bbox[3])) for r in raw_rows]

    # Identify header rows (row 0, plus row 1..2 if multi-level header like TI Thermal Metric)
    header_raw_indices: list[int] = [0]
    for ri in range(1, min(3, n_raw_r)):
        # Check if row ri contains header keywords like UNIT, MIN, MAX, PINS, Package, or has no numeric spec values
        row_texts = []
        for ci in range(n_raw_c):
            bb = raw_bboxes[ri][ci]
            if bb is not None:
                lns = _group_spans_into_lines(_spans_in_rect(page_spans, bb))
                row_texts.append(" ".join(l["text"] for l in lns))
        joined = " ".join(row_texts).strip()
        if not joined:
            continue
        # Multi-level header heuristic: contains UNIT/MIN/MAX/TYP/THERMAL METRIC or "<N> PINS" / package codes without prose sentences
        has_hdr_kw = bool(
            re.search(
                r"\b(?:UNIT|MIN|TYP|MAX|NOM|THERMAL\s+METRIC|\d+\s+PINS|WSON|WQFN|SOT-\d+|LQFP|QFN|BGA|TSSOP)\b",
                joined,
                re.IGNORECASE,
            )
        )
        has_decimal_val = bool(re.search(r"(?<![A-Za-z0-9-])\d+\.\d+", joined))
        has_standalone_val = bool(re.search(r"(?:^|\s)\d{2,}(?:\s|$)", joined)) and not re.search(r"\d+\s+PINS", joined, re.IGNORECASE)
        if has_hdr_kw and not has_decimal_val and not has_standalone_val and len(joined) < 70 and ri == len(header_raw_indices):
            header_raw_indices.append(ri)
        else:
            break

    # Build physical column x-bands (splitting any header cell that holds multiple borderless headers like TI MIN/MAX)
    col_x_bands: list[tuple[float, float, int, str]] = []  # (x0, x1, orig_c, forced_hdr_tok)
    for ci in range(n_raw_c):
        # Find representative bbox for column ci across header rows (or any row)
        rep_bb = None
        for ri in header_raw_indices:
            if raw_bboxes[ri][ci] is not None:
                rep_bb = raw_bboxes[ri][ci]
                break
        if rep_bb is None:
            for ri in range(n_raw_r):
                if raw_bboxes[ri][ci] is not None:
                    rep_bb = raw_bboxes[ri][ci]
                    break
        if rep_bb is None:
            continue
        # Check if this header cell actually holds multiple borderless sub-columns
        hdr_bb = (rep_bb[0], row_ys[header_raw_indices[0]][0], rep_bb[2], row_ys[header_raw_indices[-1]][1])
        sub_cols = _detect_header_subcolumns(page_spans, hdr_bb)
        if sub_cols:
            for tok, sx0, sx1 in sub_cols:
                col_x_bands.append((sx0, sx1, ci, tok))
        else:
            col_x_bands.append((rep_bb[0], rep_bb[2], ci, ""))

    n_cols = len(col_x_bands)
    if n_cols < 2:
        return None

    # Build header text & roles per physical column
    col_headers: list[str] = []
    col_roles: list[str] = []
    header_fns: set[str] = set(pending_header_fns)
    col_fns: dict[str, set[str]] = {"min": set(), "typ": set(), "max": set(), "cond": set()}
    header_cells_rows: list[list[TableCell]] = []

    for h_idx, ri in enumerate(header_raw_indices):
        ry0, ry1 = row_ys[ri]
        h_row_cells: list[TableCell] = []
        for ci, (cx0, cx1, orig_c, forced_tok) in enumerate(col_x_bands):
            cell_rect = (cx0, ry0, cx1, ry1)
            lns = _group_spans_into_lines(_spans_in_rect(page_spans, cell_rect))
            txt, fns, bb = _merge_sub_lines_text(lns)
            if forced_tok and h_idx == len(header_raw_indices) - 1 and not txt:
                txt = forced_tok
            h_row_cells.append(
                TableCell(
                    row=h_idx,
                    column=ci,
                    row_span=1,
                    col_span=1,
                    text=txt,
                    bbox=bb if txt else cell_rect,
                    inherited_from=None,
                    source_page=page_num,
                    cell_kind="header",
                    superscript_fns=fns,
                )
            )
        header_cells_rows.append(h_row_cells)

    for ci, (cx0, cx1, orig_c, forced_tok) in enumerate(col_x_bands):
        parts = [hr[ci].text for hr in header_cells_rows if hr[ci].text]
        full_hdr = " | ".join(parts) if parts else forced_tok
        col_headers.append(full_hdr)
        # Role is determined primarily by the deepest non-empty header label or forced_tok
        role_src = forced_tok or (parts[-1] if parts else "")
        role = _classify_col_role(role_src)
        if role == "other" and len(parts) >= 2:
            for p in reversed(parts[:-1]):
                r2 = _classify_col_role(p)
                if r2 != "other":
                    role = r2
                    break
        col_roles.append(role)
        # Collect header/column footnotes
        for hr in header_cells_rows:
            for fn in hr[ci].superscript_fns:
                if role in ("min", "typ", "max", "cond"):
                    col_fns[role].add(fn)
                else:
                    header_fns.add(fn)

    # Disambiguate columns when header has Rating/Symbol/Value/Unit (e.g. Onsemi Max Ratings, ST Table 18/19)
    if "param" not in col_roles:
        # If column 0 is "other" or "value" (like "Rating"), treat first text column as param
        if col_roles[0] in ("other", "value"):
            col_roles[0] = "param"
        elif col_roles[0] == "symbol" and n_cols >= 2 and col_roles[1] in ("value", "other", "cond"):
            # ST style: Symbol | Ratings | Min | Max | Unit -> Ratings is param description!
            col_roles[1] = "param"

    # Now group data raw rows into vertical blocks whenever row r+1 has col 0 == None (vertically merged left cell,
    # e.g. Onsemi Line Regulation r03+r04, ST Table 18 r04+r05, ST Table 19 r03+r04+r05, ST Table 21 r01+r02!)
    data_start = len(header_raw_indices)
    blocks: list[list[int]] = []
    ri = data_start
    while ri < n_raw_r:
        blk = [ri]
        rj = ri + 1
        while rj < n_raw_r:
            # Check if ANY column in rj is None (covered by a vertical merge from above!)
            # Specifically check col 0 or unit column being vertically merged
            col0_merged = raw_bboxes[rj][0] is None
            # Also check if right-most (unit) column is None while col 0 has a new symbol (ST Table 21 fHCLK+fPCLK!)
            # Wait: for ST Table 21, fHCLK and fPCLK are separate rows that share a vertically merged Unit cell.
            # Grouping them in one block handles BOTH vertical merges cleanly!
            any_vmerge = any(
                raw_bboxes[rj][c] is None
                and raw_bboxes[rj - 1][c] is not None
                and raw_bboxes[rj - 1][c][3] >= row_ys[rj][0] + 1.0
                for c in range(n_raw_c)
            )
            # Also check continuing vmerge from earlier row in blk
            if not any_vmerge:
                for c in range(n_raw_c):
                    if raw_bboxes[rj][c] is None:
                        # Look upward inside blk
                        for prev_r in reversed(blk):
                            if raw_bboxes[prev_r][c] is not None:
                                if raw_bboxes[prev_r][c][3] >= row_ys[rj][0] + 1.0:
                                    any_vmerge = True
                                break
                        if any_vmerge:
                            break
            if col0_merged or any_vmerge:
                blk.append(rj)
                rj += 1
            else:
                break
        blocks.append(blk)
        ri = rj

    # Identify which column indices hold numeric/value data
    val_col_indices = [i for i, r in enumerate(col_roles) if r in ("min", "typ", "max", "value")]
    if not val_col_indices:
        # Thermal/multi-package table where value columns have package names (role='other')
        val_col_indices = [i for i, r in enumerate(col_roles) if r == "other" and i > 0]

    param_col_indices = [i for i, r in enumerate(col_roles) if r == "param"]
    symbol_col_indices = [i for i, r in enumerate(col_roles) if r == "symbol"]

    all_rows: list[list[TableCell]] = list(header_cells_rows)

    for blk in blocks:
        blk_y0 = row_ys[blk[0]][0]
        blk_y1 = row_ys[blk[-1]][1]

        # Collect actual cell boxes per physical column inside this block
        col_boxes: dict[int, list[tuple[float, float, float, float]]] = {ci: [] for ci in range(n_cols)}
        for ci, (cx0, cx1, orig_c, _) in enumerate(col_x_bands):
            seen_y: set[tuple[int, int]] = set()
            for r_idx in blk:
                bb = raw_bboxes[r_idx][orig_c]
                if bb is None:
                    continue
                yk = (round(bb[1]), round(bb[3]))
                if yk in seen_y:
                    continue
                seen_y.add(yk)
                col_boxes[ci].append((cx0, bb[1], cx1, bb[3]))

        # Check if this block is a simple 1-grid-row-per-logical-row block (like ST Table 21, TI, Espressif)
        # vs a packed multi-subrow block (like Onsemi p.2/p.3/p.4 or ADI p.3/p.4).
        # Test: in value columns, does any single grid row contain >= 2 distinct vertical lines of numbers/dashes?
        is_packed = False
        for r_idx in blk:
            ry0, ry1 = row_ys[r_idx]
            for vci in val_col_indices:
                vx0, vx1 = col_x_bands[vci][0], col_x_bands[vci][1]
                vlns = _group_spans_into_lines(_spans_in_rect(page_spans, (vx0, ry0, vx1, ry1)))
                # Count lines that look like numeric values or dash placeholders
                num_like = [
                    ln for ln in vlns
                    if re.search(r"\d", ln["text"]) or normalize_dashes(ln["text"]) in NOT_SPECIFIED_TOKENS
                ]
                if len(num_like) >= 2:
                    is_packed = True
                    break
            if is_packed:
                break

        if not is_packed:
            # Standard 2D grid rows (1 logical row per grid row in blk), with exact vertical & horizontal merge propagation!
            start_out_row = len(all_rows)
            # First detect horizontal merges within each raw row
            for offset, r_idx in enumerate(blk):
                out_r = start_out_row + offset
                ry0, ry1 = row_ys[r_idx]
                row_cells: list[TableCell] = []
                # Check if entire row is a single full-width subgroup divider
                non_none_orig = [c for c in range(n_raw_c) if raw_bboxes[r_idx][c] is not None]
                row_spans_all = _spans_in_rect(page_spans, (col_x_bands[0][0], ry0, col_x_bands[-1][1], ry1))
                row_lns_all = _group_spans_into_lines(row_spans_all)
                val_has_text = any(
                    bool(_spans_in_rect(page_spans, (col_x_bands[vci][0], ry0, col_x_bands[vci][1], ry1)))
                    for vci in val_col_indices
                )
                is_subgroup_row = (len(non_none_orig) == 1 and not val_has_text and bool(row_lns_all))

                for ci, (cx0, cx1, orig_c, _) in enumerate(col_x_bands):
                    orig_bb = raw_bboxes[r_idx][orig_c]
                    if orig_bb is not None:
                        # Compute row_span by checking how many grid rows inside blk this bbox covers
                        r_span = 1
                        for nxt_off in range(offset + 1, len(blk)):
                            nxt_r = blk[nxt_off]
                            if raw_bboxes[nxt_r][orig_c] is None and orig_bb[3] >= row_ys[nxt_r][0] + 1.0:
                                r_span += 1
                            else:
                                break
                        # Compute col_span
                        c_span = 1
                        for nxt_ci in range(ci + 1, n_cols):
                            nxt_orig_c = col_x_bands[nxt_ci][2]
                            if nxt_orig_c != orig_c and raw_bboxes[r_idx][nxt_orig_c] is None and orig_bb[2] >= col_x_bands[nxt_ci][0] + 1.0:
                                c_span += 1
                            else:
                                break
                        cell_rect = (cx0, orig_bb[1], cx1 if c_span == 1 else orig_bb[2], orig_bb[3])
                        lns = _group_spans_into_lines(_spans_in_rect(page_spans, cell_rect))
                        txt, fns, bb = _merge_sub_lines_text(lns)
                        ckind = _classify_cell_kind(txt, col_roles[ci], is_subgroup=is_subgroup_row)
                        row_cells.append(
                            TableCell(
                                row=out_r,
                                column=ci,
                                row_span=r_span,
                                col_span=c_span,
                                text=txt,
                                bbox=bb if txt else cell_rect,
                                inherited_from=None,
                                source_page=page_num,
                                cell_kind=ckind,
                                superscript_fns=fns,
                            )
                        )
                    else:
                        # Covered by a vertical merge from above or horizontal merge from left!
                        inherited_cell: TableCell | None = None
                        # Check vertical ancestor first
                        for prev_off in range(offset - 1, -1, -1):
                            prev_cell = all_rows[start_out_row + prev_off][ci]
                            if prev_cell.inherited_from is None and prev_cell.row + prev_cell.row_span > out_r:
                                inherited_cell = prev_cell
                                break
                        # Check horizontal ancestor if no vertical ancestor
                        if inherited_cell is None and ci > 0:
                            for prev_ci in range(ci - 1, -1, -1):
                                prev_cell = row_cells[prev_ci]
                                if prev_cell.inherited_from is None and prev_cell.column + prev_cell.col_span > ci:
                                    inherited_cell = prev_cell
                                    break
                        if inherited_cell is not None:
                            row_cells.append(
                                TableCell(
                                    row=out_r,
                                    column=ci,
                                    row_span=1,
                                    col_span=1,
                                    text=inherited_cell.text,
                                    bbox=(cx0, ry0, cx1, ry1),
                                    inherited_from=(inherited_cell.row, inherited_cell.column),
                                    source_page=page_num,
                                    cell_kind="inherited",
                                    superscript_fns=list(inherited_cell.superscript_fns),
                                )
                            )
                        else:
                            row_cells.append(
                                TableCell(
                                    row=out_r,
                                    column=ci,
                                    row_span=1,
                                    col_span=1,
                                    text="",
                                    bbox=(cx0, ry0, cx1, ry1),
                                    inherited_from=None,
                                    source_page=page_num,
                                    cell_kind="not_specified",
                                )
                            )
                all_rows.append(row_cells)
        else:
            # PACKED MULTI-SUBROW EXPANSION (e.g. Onsemi NCP1117 p.2/3/4, ADI AD7799 p.3/4)!
            # 1. Discover every physical value sub-row y-band across all value columns inside [blk_y0, blk_y1]
            val_lines_all: list[dict[str, Any]] = []
            for vci in val_col_indices:
                vx0, vx1 = col_x_bands[vci][0], col_x_bands[vci][1]
                vlns = _group_spans_into_lines(_spans_in_rect(page_spans, (vx0, blk_y0, vx1, blk_y1)))
                for ln in vlns:
                    if ln["text"]:
                        val_lines_all.append({**ln, "col": vci})

            # Cluster value lines by y_mid to obtain exact sub-row y-bands
            val_lines_all.sort(key=lambda l: l["y_mid"])
            subrow_bands: list[dict[str, Any]] = []
            for ln in val_lines_all:
                placed = False
                for sb in subrow_bands:
                    if abs(ln["y_mid"] - sb["y_mid"]) <= 4.0:
                        sb["y0"] = min(sb["y0"], ln["y0"])
                        sb["y1"] = max(sb["y1"], ln["y1"])
                        sb["ys"].append(ln["y_mid"])
                        sb["y_mid"] = sum(sb["ys"]) / len(sb["ys"])
                        placed = True
                        break
                if not placed:
                    subrow_bands.append({
                        "y0": ln["y0"],
                        "y1": ln["y1"],
                        "y_mid": ln["y_mid"],
                        "ys": [ln["y_mid"]],
                    })

            if not subrow_bands:
                continue

            n_sub = len(subrow_bands)
            start_out_row = len(all_rows)

            # Pre-extract per-column boxes and lines within this block
            # For each column, classify boxes as:
            #   - "span_single": box has 1 logical text item covering M >= 1 sub-rows (e.g. Symbol='IQ', Unit='mA', or '%' + 'mV'!)
            #   - "per_line": box has multiple lines aligned to sub-rows (e.g. Characteristic, Min, Typ, Max, Conditions)
            col_assigned: dict[int, list[tuple[str, list[str], tuple[float, float, float, float], tuple[int, int] | None, int]]] = {}
            # tuple: (text, sup_fns, bbox, inherited_from, row_span)

            for ci, (cx0, cx1, orig_c, _) in enumerate(col_x_bands):
                role = col_roles[ci]
                boxes = col_boxes[ci]
                if not boxes:
                    boxes = [(cx0, blk_y0, cx1, blk_y1)]

                # Initialize empty slots for each sub-row
                slots: list[tuple[str, list[str], tuple[float, float, float, float], tuple[int, int] | None, int]] = [
                    ("", [], (cx0, sb["y0"], cx1, sb["y1"]), None, 1) for sb in subrow_bands
                ]

                if role in ("param",):
                    # Special hierarchical param + subgroup + variant + condition propagation!
                    p_lns = _group_spans_into_lines(_spans_in_rect(page_spans, (cx0, blk_y0, cx1, blk_y1)))
                    # Determine which sub-row (if any) each param line aligns with
                    top_header_parts: list[str] = []
                    cur_sub_header = ""
                    cur_variant = ""
                    sub_line_map: dict[int, list[dict[str, Any]]] = {i: [] for i in range(n_sub)}

                    first_sub_y = subrow_bands[0]["y_mid"]
                    for pln in p_lns:
                        # Check nearest subrow band
                        best_si = min(range(n_sub), key=lambda i: abs(pln["y_mid"] - subrow_bands[i]["y_mid"]))
                        dist = abs(pln["y_mid"] - subrow_bands[best_si]["y_mid"])
                        if pln["y_mid"] < first_sub_y - 4.5:
                            # Header line above all numeric sub-rows!
                            # Distinguish group title vs package/variant subheader (e.g. Case 318H (SOT-223))
                            if re.match(r"^Case\s+[A-Z0-9]+", pln["text"], re.IGNORECASE):
                                cur_sub_header = pln["text"]
                            else:
                                top_header_parts.append(pln["text"])
                        elif dist <= 4.5:
                            sub_line_map[best_si].append(pln)
                        else:
                            # Interstitial line between two sub-rows -> subgroup/variant divider (e.g. Case 369A (DPAK), 3.3 V)
                            # Attach as active sub-header for subsequent sub-rows
                            # Find first subrow below this line
                            below = [i for i in range(n_sub) if subrow_bands[i]["y_mid"] > pln["y_mid"]]
                            if below:
                                sub_line_map[below[0]].insert(0, {**pln, "_is_divider": True})

                    base_group_title = " ".join(top_header_parts).strip()
                    active_sub_hdr = cur_sub_header
                    active_variant = ""
                    # Track footnotes on group header
                    hdr_fns_local: list[str] = []
                    for pln in p_lns:
                        if pln["y_mid"] < first_sub_y - 4.5:
                            for f in pln["sup_fns"]:
                                if f not in hdr_fns_local:
                                    hdr_fns_local.append(f)

                    for si in range(n_sub):
                        matched_lns = sub_line_map[si]
                        div_lns = [l for l in matched_lns if l.get("_is_divider")]
                        row_lns = [l for l in matched_lns if not l.get("_is_divider")]
                        for dl in div_lns:
                            if re.match(r"^Case\s+[A-Z0-9]+", dl["text"], re.IGNORECASE):
                                active_sub_hdr = dl["text"]
                            elif _VARIANT_PREFIX_RE.match(dl["text"]):
                                active_variant = dl["text"]
                            else:
                                active_sub_hdr = dl["text"]

                        row_txt, row_fns, row_bb = _merge_sub_lines_text(row_lns)
                        # Check if row_txt starts with a variant prefix (e.g. "3.3 V (Vin = 5.3 V, ...)")
                        m_var = _VARIANT_PREFIX_RE.match(row_txt)
                        if m_var:
                            active_variant = m_var.group(1).strip()
                            rest = row_txt[m_var.end():].strip()
                            display_parts = [p for p in (base_group_title, active_sub_hdr, active_variant, rest) if p]
                        elif row_txt.startswith("("):
                            # Condition-only sub-row inheriting base_group_title + active_variant!
                            display_parts = [p for p in (base_group_title, active_sub_hdr, active_variant, row_txt) if p]
                        else:
                            # Distinct sub-parameter name (e.g. "Thermal Resistance, Junction-to-Ambient...")
                            if row_txt:
                                active_variant = ""
                            display_parts = [p for p in (base_group_title, active_sub_hdr, row_txt) if p]

                        full_txt = " | ".join(display_parts) if len(display_parts) > 1 else (display_parts[0] if display_parts else "")
                        comb_fns = list(hdr_fns_local)
                        for f in row_fns:
                            if f not in comb_fns:
                                comb_fns.append(f)
                        bb = row_bb if row_txt else (cx0, subrow_bands[si]["y0"], cx1, subrow_bands[si]["y1"])
                        slots[si] = (full_txt, comb_fns, bb, None, 1)
                else:
                    # Non-param column (Symbol, Min, Typ, Max, Value, Unit, Cond)
                    for bx0, by0, bx1, by1 in boxes:
                        # Which sub-rows fall vertically inside this cell box?
                        covered = [
                            si for si, sb in enumerate(subrow_bands)
                            if (by0 - 3.0) <= sb["y_mid"] <= (by1 + 3.0)
                        ]
                        if not covered:
                            continue
                        blns = _group_spans_into_lines(_spans_in_rect(page_spans, (bx0, by0, bx1, by1)))
                        if not blns:
                            continue
                        if len(blns) == 1 and len(covered) >= 1:
                            # Single item vertically spanning ALL covered sub-rows (e.g. Symbol='IQ', Unit='mA', Unit='%', Unit='mV')!
                            txt = blns[0]["text"]
                            fns = list(blns[0]["sup_fns"])
                            anchor_si = covered[0]
                            slots[anchor_si] = (
                                txt,
                                fns,
                                (bx0, by0, bx1, by1),
                                None,
                                len(covered),
                            )
                            for sub_i in covered[1:]:
                                slots[sub_i] = (
                                    txt,
                                    fns,
                                    (bx0, subrow_bands[sub_i]["y0"], bx1, subrow_bands[sub_i]["y1"]),
                                    (start_out_row + anchor_si, ci),
                                    1,
                                )
                        else:
                            # Multiple lines inside box -> align each line by nearest y_mid to a covered sub-row!
                            # Special check: if role=='symbol' or role=='unit' and len(blns) == 2 and the 2 lines are
                            # actually a single wrapped symbol like "V" + "ref" or "V" + "out" or "I" + "Q" (close y gap),
                            # check if their combined y-span is small (< 13pt) while covered > 1!
                            y_span_blns = max(l["y1"] for l in blns) - min(l["y0"] for l in blns)
                            if role in ("symbol", "unit") and len(covered) > len(blns) and y_span_blns <= 14.0:
                                txt, fns, _ = _merge_sub_lines_text(blns)
                                # Collapse space inside broken symbol like "V out" -> "Vout", "I Q" -> "IQ"
                                if role == "symbol":
                                    txt = txt.replace(" ", "")
                                anchor_si = covered[0]
                                slots[anchor_si] = (txt, fns, (bx0, by0, bx1, by1), None, len(covered))
                                for sub_i in covered[1:]:
                                    slots[sub_i] = (
                                        txt,
                                        fns,
                                        (bx0, subrow_bands[sub_i]["y0"], bx1, subrow_bands[sub_i]["y1"]),
                                        (start_out_row + anchor_si, ci),
                                        1,
                                    )
                            else:
                                # Align each line to nearest covered sub-row
                                per_sub: dict[int, list[dict[str, Any]]] = {si: [] for si in covered}
                                for ln in blns:
                                    best_si = min(covered, key=lambda i: abs(ln["y_mid"] - subrow_bands[i]["y_mid"]))
                                    per_sub[best_si].append(ln)
                                # If unit/symbol has fewer lines than covered subrows (e.g. Onsemi p.2 RthetaJA has 6 rows, 6 units),
                                # inherit downward within the same box only if a sub-row received nothing and role in ('unit', 'symbol')
                                last_nonempty_si: int | None = None
                                for si in covered:
                                    if per_sub[si]:
                                        txt, fns, bb = _merge_sub_lines_text(per_sub[si])
                                        slots[si] = (txt, fns, bb, None, 1)
                                        last_nonempty_si = si
                                    elif role in ("unit", "symbol") and last_nonempty_si is not None:
                                        p_txt, p_fns, _, _, _ = slots[last_nonempty_si]
                                        slots[si] = (
                                            p_txt,
                                            list(p_fns),
                                            (bx0, subrow_bands[si]["y0"], bx1, subrow_bands[si]["y1"]),
                                            (start_out_row + last_nonempty_si, ci),
                                            1,
                                        )
                col_assigned[ci] = slots

            for si in range(n_sub):
                out_r = start_out_row + si
                row_cells = []
                for ci in range(n_cols):
                    txt, fns, bb, inh, r_span = col_assigned[ci][si]
                    ckind = _classify_cell_kind(txt, col_roles[ci], is_inherited=(inh is not None))
                    row_cells.append(
                        TableCell(
                            row=out_r,
                            column=ci,
                            row_span=r_span,
                            col_span=1,
                            text=txt,
                            bbox=bb,
                            inherited_from=inh,
                            source_page=page_num,
                            cell_kind=ckind,
                            superscript_fns=fns,
                        )
                    )
                all_rows.append(row_cells)

    tb_bbox = tuple(float(v) for v in tb.bbox)
    return Table2D(
        table_id=table_id,
        title=title,
        section=section,
        section_category=section_category,
        start_page=page_num,
        end_page=page_num,
        bbox_by_page={page_num: tb_bbox},
        header_rows=list(range(len(header_raw_indices))),
        col_headers=col_headers,
        col_roles=col_roles,
        rows=all_rows,
        table_conditions=table_conditions,
        header_footnotes=header_fns,
        col_footnotes=col_fns,
        is_continuation=is_continuation,
        is_bordered=True,
    )


def extract_page_footnote_blocks(
    page: fitz.Page,
    table_bboxes: list[tuple[float, float, float, float]] | None = None,
) -> list[dict[str, Any]]:
    """Extract all footnote definition blocks on a page with exact bbox (supports TI, ADI, ST, Onsemi, Espressif CN).

    Unlike the V1.3.0 flat dict extractor, this preserves each footnote's exact `(x0, y0, x1, y1)`
    and allows centered-table footnotes aligned to a table's left edge (e.g. Espressif CN `x0 ~ 108..170`).
    """
    pdict = page.get_text("dict")
    page_h = page.rect.height
    t_boxes = table_bboxes or []

    line_records: list[dict[str, Any]] = []
    for block in pdict.get("blocks", []):
        if block.get("type") != 0:
            continue
        for line in block.get("lines", []):
            raw_spans = [s for s in line.get("spans", []) if s.get("text", "").strip()]
            if not raw_spans:
                continue
            x0 = min(s["bbox"][0] for s in raw_spans)
            y0 = min(s["bbox"][1] for s in raw_spans)
            x1 = max(s["bbox"][2] for s in raw_spans)
            y1 = max(s["bbox"][3] for s in raw_spans)
            full_text = "".join(decode_span_text(s["text"], s.get("font", "")) for s in raw_spans).strip()
            if not full_text:
                continue
            if y0 > page_h - 52.0 and BOILERPLATE_RE.search(full_text):
                continue
            first = raw_spans[0]
            first_txt = decode_span_text(first["text"], first.get("font", "")).strip()
            body_sizes = [s["size"] for s in raw_spans[1:]] if len(raw_spans) > 1 else [first["size"]]
            body_size = max(body_sizes) if body_sizes else first["size"]
            body_y1 = max((s["bbox"][3] for s in raw_spans[1:]), default=first["bbox"][3])
            is_sup_lead = (
                len(raw_spans) >= 2
                and re.match(r"^\d{1,2}$", first_txt) is not None
                and (
                    (first["size"] < body_size * 0.84 and first["bbox"][3] < body_y1 - 0.8)
                    or (first["bbox"][3] < body_y1 - 1.8)
                )
            )
            line_records.append({
                "x0": x0,
                "y0": y0,
                "x1": x1,
                "y1": y1,
                "text": full_text,
                "first_text": first_txt,
                "is_sup_lead": is_sup_lead,
                "size": body_size,
            })

    # Merge lines sharing the same visual baseline (e.g. ST '1.' at x=67.3 and body at x=81.4)
    line_records.sort(key=lambda r: (round(r["y1"] / 3.0), r["x0"]))
    merged_lines: list[dict[str, Any]] = []
    for rec in line_records:
        if (
            merged_lines
            and abs(rec["y1"] - merged_lines[-1]["y1"]) <= 3.8
            and rec["x0"] > merged_lines[-1]["x0"] + 4.0
        ):
            # If previous span was just a bare digit/number marker like "1" or "1."
            prev = merged_lines[-1]
            # Check if previous was raised superscript digit (e.g. separate span block)
            if re.match(r"^\d{1,2}$", prev["text"].strip()) and prev["y1"] < rec["y1"] - 1.5:
                prev["is_sup_lead"] = True
            prev["text"] = prev["text"] + " " + rec["text"]
            prev["x1"] = max(prev["x1"], rec["x1"])
            prev["y0"] = min(prev["y0"], rec["y0"])
            prev["y1"] = max(prev["y1"], rec["y1"])
        else:
            merged_lines.append(dict(rec))

    # Helper: is this line inside a table body? (Skip table rows!)
    def _inside_any_table(rec: dict[str, Any]) -> bool:
        cy = 0.5 * (rec["y0"] + rec["y1"])
        cx = 0.5 * (rec["x0"] + rec["x1"])
        for bx0, by0, bx1, by1 in t_boxes:
            if (bx0 - 2.0) <= cx <= (bx1 + 2.0) and (by0 + 2.0) <= cy <= (by1 - 2.0):
                return True
        return False

    # Helper: is x0 left-aligned to either the page margin OR a preceding table's left edge?
    def _valid_fn_x0(rec: dict[str, Any]) -> bool:
        if rec["x0"] < 100.0:
            return True
        for bx0, by0, bx1, by1 in t_boxes:
            if rec["y0"] >= by1 - 3.0 and (bx0 - 15.0) <= rec["x0"] <= (bx0 + 45.0):
                return True
        return False

    fn_paren_re = re.compile(r"^[\(\[（](\d{1,2})[\)\]）]\s*(.*)$")
    fn_dot_re = re.compile(r"^(\d{1,2})\.\s*([A-Za-z\u4e00-\u9fff].{3,})$")
    fn_sup_re = re.compile(r"^(\d{1,2})\s*([A-Za-z\u4e00-\u9fff].{3,})$")
    fn_seq_re = re.compile(r"^(\d{1,2})\s+([A-Za-z\u4e00-\u9fff].{3,})$")
    fn_zh_re = re.compile(r"^(?:注|註|Note)\s*(\d{1,2})?\s*[:：.]\s*(.+)$", re.IGNORECASE)

    results: list[dict[str, Any]] = []
    i = 0
    while i < len(merged_lines):
        rec = merged_lines[i]
        if _inside_any_table(rec):
            i += 1
            continue
        txt = rec["text"].strip()
        if TABLE_CAPTION_RE.match(txt) or ALL_CAPS_SECTION_RE.match(txt):
            i += 1
            continue

        fn_num: str | None = None
        body_start = ""

        m_p = fn_paren_re.match(txt)
        m_d = fn_dot_re.match(txt)
        m_z = fn_zh_re.match(txt)
        m_seq = fn_seq_re.match(txt)

        # Sequential footnote right below a previous footnote at the same x0 (handles PyMuPDF merging '2 V' into one span)
        is_seq_after_prev = (
            m_seq is not None
            and bool(results)
            and abs(rec["x0"] - results[-1]["bbox"][0]) <= 4.0
            and 0.0 <= rec["y0"] - results[-1]["bbox"][3] <= 22.0
            and int(m_seq.group(1)) == int(results[-1]["footnote_id"]) + 1
        )

        if m_p and _valid_fn_x0(rec):
            fn_num = m_p.group(1)
            body_start = m_p.group(2).strip()
        elif m_z and _valid_fn_x0(rec):
            fn_num = m_z.group(1) or "1"
            body_start = m_z.group(2).strip()
        elif m_d and _valid_fn_x0(rec) and not SECTION_HEADING_RE.match(txt):
            # Guard against "1.5 V" or "2.5 mm" (dot followed by digit) — regex already requires letter/CJK after dot!
            fn_num = m_d.group(1)
            body_start = m_d.group(2).strip()
        elif (rec["is_sup_lead"] or is_seq_after_prev) and _valid_fn_x0(rec):
            m_s = fn_sup_re.match(txt)
            if m_s:
                fn_num = m_s.group(1)
                body_start = m_s.group(2).strip()

        if fn_num is not None:
            buf = [body_start] if body_start else []
            bx0, by0, bx1, by1 = rec["x0"], rec["y0"], rec["x1"], rec["y1"]
            start_y = rec["y1"]
            j = i + 1
            while j < len(merged_lines):
                nxt = merged_lines[j]
                if _inside_any_table(nxt):
                    break
                nxt_txt = nxt["text"].strip()
                if not nxt_txt or BOILERPLATE_RE.search(nxt_txt):
                    break
                m_nxt_seq = fn_seq_re.match(nxt_txt)
                nxt_is_seq = (
                    m_nxt_seq is not None
                    and abs(nxt["x0"] - bx0) <= 4.0
                    and int(m_nxt_seq.group(1)) == int(fn_num) + 1
                )
                if fn_paren_re.match(nxt_txt) or fn_dot_re.match(nxt_txt) or fn_zh_re.match(nxt_txt) or nxt["is_sup_lead"] or nxt_is_seq:
                    break
                if SECTION_HEADING_RE.match(nxt_txt) or TABLE_CAPTION_RE.match(nxt_txt) or ALL_CAPS_SECTION_RE.match(nxt_txt):
                    break
                if nxt["y0"] - start_y > 14.5:
                    break
                if re.match(r"^(?:Figure\s+\d|Fig\.\s*\d|MIN\s+MAX|PARAMETER|www\.)", nxt_txt, re.IGNORECASE):
                    break
                buf.append(nxt_txt)
                bx0 = min(bx0, nxt["x0"])
                bx1 = max(bx1, nxt["x1"])
                by1 = max(by1, nxt["y1"])
                start_y = nxt["y1"]
                j += 1
            full_fn = " ".join(" ".join(buf).split())
            if full_fn:
                results.append({
                    "footnote_id": fn_num,
                    "text": full_fn,
                    "bbox": (bx0, by0, bx1, by1),
                })
            i = j
        else:
            i += 1

    return results


def extract_page_tables_and_footnotes(
    page: fitz.Page,
    page_num: int,
    doc_id: str = "",
    revision: str = "",
    inherited_section: str = "",
    inherited_table_id: str = "",
    prev_page_last_table: Table2D | None = None,
) -> tuple[list[Table2D], list[FootnoteRecord], str, str]:
    """Extract all 2D bordered tables and strictly table-scoped footnotes on a single PDF page.

    Returns `(tables, footnote_records, last_section, last_table_id)`.
    """
    page_spans = _extract_page_spans(page)
    pdict = page.get_text("dict")
    page_h = page.rect.height

    # Gather headings, table captions, and subtitle conditions sorted by visual y0!
    headings: list[dict[str, Any]] = []
    captions: list[dict[str, Any]] = []
    subtitles: list[dict[str, Any]] = []

    raw_lines: list[dict[str, Any]] = []
    for block in pdict.get("blocks", []):
        if block.get("type") != 0:
            continue
        for line in block.get("lines", []):
            sps = [s for s in line.get("spans", []) if s.get("text", "").strip()]
            if not sps:
                continue
            x0 = min(s["bbox"][0] for s in sps)
            y0 = min(s["bbox"][1] for s in sps)
            x1 = max(s["bbox"][2] for s in sps)
            y1 = max(s["bbox"][3] for s in sps)
            txt = " ".join("".join(decode_span_text(s["text"], s.get("font", "")) for s in sps).split())
            if not txt or (y0 > page_h - 52.0 and BOILERPLATE_RE.search(txt)):
                continue
            raw_lines.append({"x0": x0, "y0": y0, "x1": x1, "y1": y1, "text": txt})

    # Merge same-y lines (e.g. "5.2" and "Absolute maximum ratings" on ST PDFs)
    raw_lines.sort(key=lambda r: (round(r["y0"] / 3.0), r["x0"]))
    vis_lines: list[dict[str, Any]] = []
    for r in raw_lines:
        if vis_lines and abs(r["y0"] - vis_lines[-1]["y0"]) <= 3.5 and r["x0"] > vis_lines[-1]["x0"] + 4.0:
            vis_lines[-1]["text"] += " " + r["text"]
            vis_lines[-1]["x1"] = max(vis_lines[-1]["x1"], r["x1"])
            vis_lines[-1]["y1"] = max(vis_lines[-1]["y1"], r["y1"])
        else:
            vis_lines.append(dict(r))

    # Detect bordered tables first so heading detection never triggers on text inside table cells
    found = safe_find_tables(page)
    raw_tbs = sorted(list(found.tables), key=lambda t: t.bbox[1])

    def _in_raw_table(vl: dict[str, Any]) -> bool:
        cy = 0.5 * (vl["y0"] + vl["y1"])
        cx = 0.5 * (vl["x0"] + vl["x1"])
        for tb in raw_tbs:
            bx0, by0, bx1, by1 = tb.bbox
            if (bx0 - 2.0) <= cx <= (bx1 + 2.0) and (by0 + 1.0) <= cy <= (by1 - 1.0):
                return True
        return False

    for vl in vis_lines:
        txt = vl["text"].strip()
        if _in_raw_table(vl):
            continue
        m_cap = TABLE_CAPTION_RE.match(txt)
        if m_cap:
            tid = " ".join(m_cap.group(1).split())
            captions.append({**vl, "table_id": tid, "title": m_cap.group(2).strip()})
            continue
        if (
            ALL_CAPS_SECTION_RE.match(txt)
            or (SECTION_HEADING_RE.match(txt) and len(txt) < 95 and vl["x0"] < 95.0)
            or (
                len(txt) < 150
                and vl["x0"] < 110.0
                and infer_section_category(txt) != "other"
                and not re.search(r"[.;]\s+[A-Z]", txt)
                and not re.match(r"^(?:Note\s+\d|Stresses\s|Exposure\s|Functional\s)", txt, re.IGNORECASE)
            )
        ):
            headings.append(vl)
            continue
        if (
            "unless otherwise" in txt.lower()
            or "all specifications" in txt.lower()
            or "除非另有说明" in txt
            or "除非特别说明" in txt
            or re.search(r"\b(?:T[AJ]|V(?:IN|DD|CC|OUT)|C(?:in|out))\s*=", normalize_dashes(txt), re.IGNORECASE)
        ):
            subtitles.append(vl)

    tables: list[Table2D] = []
    cur_section = inherited_section
    cur_table_id = inherited_table_id
    auto_table_counter = 0

    for ti, tb in enumerate(raw_tbs):
        tb_y0, tb_y1 = float(tb.bbox[1]), float(tb.bbox[3])
        prev_tb_y1 = float(raw_tbs[ti - 1].bbox[3]) if ti > 0 else 0.0

        # Active section heading immediately above this table
        sec_above = [h for h in headings if prev_tb_y1 <= h["y0"] < tb_y0]
        if sec_above:
            cur_section = sec_above[-1]["text"]

        # Closest caption above this table (after previous table and after active section)
        min_cap_y = max(prev_tb_y1, sec_above[-1]["y0"] if sec_above else 0.0)
        caps_above = [c for c in captions if min_cap_y - 2.0 <= c["y0"] < tb_y0 + 3.0 and (tb_y0 - c["y1"]) <= 65.0]

        is_cont = False
        tid = ""
        title = ""
        if caps_above:
            cap = caps_above[-1]
            tid = cap["table_id"]
            title = cap["title"]
            if re.search(r"\b(?:continued|cont\.?)\b|续", cap["text"], re.IGNORECASE):
                is_cont = True
        else:
            # Check if section heading itself says "(continued)" (e.g. Onsemi p.4 ELECTRICAL CHARACTERISTICS (continued))
            if sec_above and re.search(r"\b(?:continued|cont\.?)\b|续", cur_section, re.IGNORECASE):
                is_cont = True
                if prev_page_last_table is not None:
                    tid = prev_page_last_table.table_id
                    title = prev_page_last_table.title
            elif ti == 0 and not sec_above and prev_page_last_table is not None and tb_y0 < 160.0:
                # Top-of-page headerless/repeated-header continuation table
                is_cont = True
                tid = prev_page_last_table.table_id
                title = prev_page_last_table.title

        if not tid:
            auto_table_counter += 1
            tid = f"SectionTable p.{page_num}-{auto_table_counter}"
            title = cur_section

        cur_table_id = tid
        cat = infer_section_category(title or cur_section)
        if cat == "other":
            cat = infer_section_category(cur_section)

        # Collect subtitle condition lines immediately above this table (between min_cap_y and tb_y0)
        sub_min_y = caps_above[-1]["y1"] if caps_above else min_cap_y
        subs = [s for s in subtitles if sub_min_y - 2.0 <= s["y0"] < tb_y0 and (tb_y0 - s["y1"]) <= 60.0]
        tbl_cond_str = " ; ".join(s["text"] for s in subs)
        pending_fns: set[str] = set()
        for s in subs:
            for m in re.finditer(r"(?:\(\s*Notes?\s*|\(\s*)(\d{1,2})\s*\)", s["text"], re.IGNORECASE):
                pending_fns.add(m.group(1))

        t2d = _build_bordered_table_2d(
            page=page,
            page_num=page_num,
            tb=tb,
            page_spans=page_spans,
            table_id=tid,
            title=title,
            section=cur_section,
            section_category=cat,
            table_conditions=tbl_cond_str,
            pending_header_fns=pending_fns,
            is_continuation=is_cont,
        )
        if t2d is not None:
            if is_cont and prev_page_last_table is not None:
                t2d.start_page = prev_page_last_table.start_page
            tables.append(t2d)

    # Extract all footnotes on this page and bind each strictly to the table immediately above it!
    t_bboxes = [t.bbox_by_page[page_num] for t in tables]
    raw_fns = extract_page_footnote_blocks(page, table_bboxes=t_bboxes)

    fn_records: list[FootnoteRecord] = []
    # Also include virtual markers for unbordered captions (if any page had captions without bordered tables)
    for fn in raw_fns:
        fn_y0 = fn["bbox"][1]
        # Find the closest table ABOVE this footnote (with no intervening section heading or new table caption!)
        bound_tbl: Table2D | None = None
        for t in reversed(tables):
            ty1 = t.bbox_by_page[page_num][3]
            if ty1 <= fn_y0 + 5.0:
                # Ensure no new table caption or major section heading lies strictly between ty1 and fn_y0
                intervening_cap = any(ty1 + 2.0 < c["y0"] < fn_y0 - 2.0 for c in captions)
                intervening_sec = any(ty1 + 2.0 < h["y0"] < fn_y0 - 2.0 for h in headings)
                if not intervening_cap and not intervening_sec:
                    bound_tbl = t
                break

        if bound_tbl is not None:
            rec = FootnoteRecord(
                doc_id=doc_id,
                revision=revision,
                table_id=bound_tbl.table_id,
                footnote_id=fn["footnote_id"],
                text=fn["text"],
                table_start_page=bound_tbl.start_page,
                table_end_page=bound_tbl.end_page,
                footnote_page=page_num,
                bbox=fn["bbox"],
            )
            bound_tbl.footnotes[fn["footnote_id"]] = rec
            fn_records.append(rec)
        else:
            # Bind to closest caption above if table was borderless
            cap_above = [c for c in captions if c["y1"] <= fn_y0 + 5.0]
            fallback_tid = cap_above[-1]["table_id"] if cap_above else (inherited_table_id or f"Page {page_num}")
            rec = FootnoteRecord(
                doc_id=doc_id,
                revision=revision,
                table_id=fallback_tid,
                footnote_id=fn["footnote_id"],
                text=fn["text"],
                table_start_page=page_num,
                table_end_page=page_num,
                footnote_page=page_num,
                bbox=fn["bbox"],
            )
            fn_records.append(rec)

    # Update trailing section/table state from bottom of page
    if headings:
        cur_section = headings[-1]["text"]
    if tables:
        cur_table_id = tables[-1].table_id

    return tables, fn_records, cur_section, cur_table_id


def extract_tables_for_pages(
    doc: fitz.Document,
    pages: list[int],
    doc_id: str = "",
    revision: str = "",
) -> tuple[list[Table2D], list[FootnoteRecord]]:
    """Extract 2D tables and strictly table-scoped footnotes across a sequence of 1-based pages,
    linking cross-page continuation tables (`(continued)` / `(续)`)."""
    all_tables: list[Table2D] = []
    all_fns: list[FootnoteRecord] = []
    cur_section = ""
    cur_table_id = ""
    prev_last_tbl: Table2D | None = None
    prev_pno: int | None = None

    for pno in sorted(set(pages)):
        if not (1 <= pno <= len(doc)):
            continue
        if prev_pno is not None and pno != prev_pno + 1:
            # Non-contiguous jump: reset continuation state
            prev_last_tbl = None
        tbls, fns, cur_section, cur_table_id = extract_page_tables_and_footnotes(
            doc[pno - 1],
            pno,
            doc_id=doc_id,
            revision=revision,
            inherited_section=cur_section,
            inherited_table_id=cur_table_id,
            prev_page_last_table=prev_last_tbl,
        )
        # Merge continuation table with previous page's table if same table_id & compatible columns
        for t in tbls:
            if (
                t.is_continuation
                and all_tables
                and canonical_table_id(t.table_id) == canonical_table_id(all_tables[-1].table_id)
                and all_tables[-1].end_page == pno - 1
            ):
                parent = all_tables[-1]
                parent.end_page = pno
                parent.bbox_by_page[pno] = t.bbox_by_page[pno]
                # Append non-header data rows with offset row indices
                row_offset = len(parent.rows)
                if len(t.col_roles) == len(parent.col_roles):
                    for r_idx, row in enumerate(t.rows):
                        if r_idx in t.header_rows:
                            continue
                        new_row: list[TableCell] = []
                        for c in row:
                            inh = (c.inherited_from[0] - len(t.header_rows) + row_offset, c.inherited_from[1]) if c.inherited_from else None
                            new_row.append(
                                TableCell(
                                    row=len(parent.rows),
                                    column=c.column,
                                    row_span=c.row_span,
                                    col_span=c.col_span,
                                    text=c.text,
                                    bbox=c.bbox,
                                    inherited_from=inh,
                                    source_page=c.source_page,
                                    cell_kind=c.cell_kind,
                                    superscript_fns=list(c.superscript_fns),
                                )
                            )
                        parent.rows.append(new_row)
                for fn_id, fn_rec in t.footnotes.items():
                    fn_rec.table_start_page = parent.start_page
                    fn_rec.table_end_page = parent.end_page
                    parent.footnotes[fn_id] = fn_rec
            else:
                all_tables.append(t)
        all_fns.extend(fns)
        prev_last_tbl = all_tables[-1] if tbls else None
        prev_pno = pno

    return all_tables, all_fns


def main(argv: list[str] | None = None) -> int:
    configure_stdio_utf8()
    parser = argparse.ArgumentParser(description="Extract 2D table models and table-scoped footnotes from a datasheet PDF.")
    parser.add_argument("pdf", help="Path to datasheet PDF.")
    parser.add_argument("--pages", required=True, help="1-based page list/ranges, e.g. '2-4,40-41'.")
    parser.add_argument("--doc-id", default="", help="Optional Document ID for footnote scope keys.")
    parser.add_argument("--revision", default="", help="Optional Revision for footnote scope keys.")
    args = parser.parse_args(argv)

    pages: list[int] = []
    for chunk in args.pages.split(","):
        tok = chunk.strip()
        if "-" in tok:
            a, b = tok.split("-", 1)
            pages.extend(range(int(a), int(b) + 1))
        elif tok:
            pages.append(int(tok))

    with fitz.open(args.pdf) as doc:
        tables, fns = extract_tables_for_pages(doc, pages, doc_id=args.doc_id, revision=args.revision)

    out = {
        "file": str(args.pdf),
        "tables": [t.to_dict() for t in tables],
        "footnotes": [f.to_dict() for f in fns],
    }
    sys.stdout.write(json.dumps(out, ensure_ascii=False, indent=2) + "\n")
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
