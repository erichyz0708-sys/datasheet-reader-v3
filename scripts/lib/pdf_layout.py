#!/usr/bin/env python3
"""Spatial PDF layout parser for semiconductor datasheets using PyMuPDF.

Provides vendor-agnostic, coordinate-driven extraction of:
  - Geometric vector overline detection (filtering out table/register box gridlines)
  - Superscript footnote reference extraction via span font-size/baseline geometry
  - Table-bottom and cross-page footnote definition extraction (TI & ADI styles)
  - Spatial specification table parsing (section/category, MIN/TYP/MAX/UNIT columns,
    parent-parameter inheritance, and header/subgroup/row footnote inheritance)
  - Pin table extraction (handling multi-line cells via shared y-coordinates)
  - Register map & bitfield table extraction (hex & ADI binary RS2/RS1/RS0 addresses)
  - Unit normalization & SI magnitude comparison
"""

from __future__ import annotations

import re
import sys
from dataclasses import dataclass, field
from pathlib import Path
from typing import Any

import fitz  # PyMuPDF

try:
    import table_model
except ImportError:  # pragma: no cover
    sys.path.insert(0, str(Path(__file__).resolve().parent))
    import table_model


OVERLINE_STOPWORDS = {
    "UNIT", "UNITS", "VALUE", "VALUES", "MIN", "MAX", "TYP", "NOM",
    "PIN", "PINS", "NAME", "TYPE", "NO", "DESCRIPTION", "PARAMETER",
    "PARAMETERS", "TEST", "CONDITIONS", "CONDITION", "RATING", "RATINGS",
    "TABLE", "FIGURE", "MODE", "REGISTER", "REGISTERS", "BIT", "BITS",
    "ADDRESS", "RESET", "DEFAULT", "ACCESS", "FUNCTION", "SYMBOL",
    "RESERVED", "RSVD", "INPUT", "OUTPUT", "POWER", "SUPPLY", "CURRENT",
    "VOLTAGE", "ENABLE", "FEEDBACK", "OSCILLATOR", "OVERTEMPERATURE",
    "PROTECTION", "LIMIT", "TIMING", "CONTROL", "THERMAL", "STAGE",
    "ELECTRICAL", "CHARACTERISTICS", "SPECIFICATIONS", "ABSOLUTE",
    "MAXIMUM", "RECOMMENDED", "OPERATING", "PACKAGE", "ORDERING",
}

BOILERPLATE_RE = re.compile(
    r"(?:^copyright\s+©|submit\s+document\s+feedback|product\s+folder\s+links|"
    r"^www\.[a-z0-9.-]+\.[a-z]{2,}$|^rev\.\s*[a-z0-9.]+\s*\|\s*page\s+\d+\s+of\s+\d+|"
    r"^data\s+sheet$|^addendum-page\s+\d+$)",
    re.IGNORECASE,
)

# Unit parsing: map (prefix + base) -> (canonical_dimension, multiplier)
_SI_PREFIXES: dict[str, float] = {
    "f": 1e-15,
    "p": 1e-12,
    "n": 1e-9,
    "u": 1e-6,
    "µ": 1e-6,
    "μ": 1e-6,
    "m": 1e-3,
    "k": 1e3,
    "K": 1e3,
    "M": 1e6,
    "G": 1e9,
}

_BASE_UNITS: dict[str, str] = {
    "v": "V",
    "vrms": "Vrms",
    "vpp": "Vpp",
    "a": "A",
    "hz": "Hz",
    "s": "s",
    "sec": "s",
    "f": "F",
    "h": "H",
    "w": "W",
    "ohm": "ohm",
    "ohms": "ohm",
    "ω": "ohm",
    "Ω": "ohm",
    "sps": "SPS",
    "bps": "bps",
    "db": "dB",
    "dbm": "dBm",
    "ppm": "ppm",
    "bits": "bits",
    "bit": "bits",
    "cycles": "cycles",
    "cycle": "cycles",
    "%": "%",
}

UNIT_QUALIFIER_RE = re.compile(
    r"\b(min/max|min|typ|max|nom)\b", re.IGNORECASE
)

SECTION_HEADING_RE = re.compile(
    r"^(\d+(?:\.\d+){0,3})\s+([A-Z\u4e00-\u9fff][A-Za-z0-9\u4e00-\u9fff /&(),._\-–—（）]{1,90})$"
)

ALL_CAPS_SECTION_RE = re.compile(
    r"^(SPECIFICATIONS|TIMING\s+CHARACTERISTICS|ABSOLUTE\s+MAXIMUM\s+RATINGS|"
    r"RECOMMENDED\s+OPERATING\s+CONDITIONS|ELECTRICAL\s+CHARACTERISTICS|"
    r"THERMAL\s+INFORMATION|ESD\s+RATINGS|PIN\s+CONFIGURATION(?:\s+AND\s+FUNCTION\s+DESCRIPTIONS)?|"
    r"ON-CHIP\s+REGISTERS|[A-Z0-9 -]{2,32}\s+REGISTER|ORDERING\s+GUIDE|OUTLINE\s+DIMENSIONS)$"
)

TABLE_TITLE_RE = re.compile(
    r"^((?:Table|表)\s*[A-Za-z0-9]+(?:[-.][A-Za-z0-9]+)*)\b\.?[:：]?\s*(.*)$", re.IGNORECASE
)

NUM_TOKEN_RE = re.compile(r"^[+-]?\d+(?:\.\d+)?$")
PM_NUM_RE = re.compile(r"^±\s*(\d+(?:\.\d+)?)$")
SLASH_PAIR_RE = re.compile(r"^([+-]?\d+(?:\.\d+)?)\s*/\s*([+-]?\d+(?:\.\d+)?)$")
RANGE_TEXT_RE = re.compile(
    r"([+-]?\d+(?:\.\d+)?)\s*([A-Za-z°µμΩ/%]+)?\s*(?:to|–|−|-)\s*([+-]?\d+(?:\.\d+)?)\s*([A-Za-z°µμΩ/%]+)?",
    re.IGNORECASE,
)


def normalize_dashes(text: str) -> str:
    return (
        table_model.decode_span_text(text or "")
        .replace("\u2212", "-")
        .replace("\u2013", "-")
        .replace("\u2014", "-")
        .replace("\u00a0", " ")
    )


def normalize_for_match(text: str) -> str:
    s = normalize_dashes(text)
    s = s.replace("\u00b5", "u").replace("\u03bc", "u").replace("\u2126", "ohm").replace("\u03a9", "ohm")
    return " ".join(s.split()).lower()


def parse_unit(unit_str: str) -> tuple[str, float, str] | None:
    """Parse an electrical unit into (dimension, multiplier, normalized_str).

    Returns None for empty/dimensionless strings.
    """
    raw = normalize_dashes(str(unit_str or "")).strip()
    if not raw:
        return None
    # Strip trailing qualifier words like 'min', 'max', 'typ', 'nom', 'min/max'
    cleaned = UNIT_QUALIFIER_RE.sub("", raw).strip()
    cleaned = re.sub(r"\bof\s+fsr?\b", "", cleaned, flags=re.IGNORECASE).strip()
    if not cleaned:
        return None

    # Special temperature / thermal resistance / compound units
    low = cleaned.lower().replace(" ", "")
    if low in ("°c", "c", "degc", "deg.c", "°c/°c"):
        return ("degC", 1.0, "°C")
    if low in ("°c/w", "c/w", "k/w", "degc/w"):
        return ("degC/W", 1.0, "°C/W")
    if "/" in cleaned:
        parts = [p.strip() for p in cleaned.split("/", 1)]
        p0 = parse_unit(parts[0])
        p1 = parse_unit(parts[1])
        if p0 and p1:
            return (f"{p0[0]}/{p1[0]}", p0[1] / p1[1], f"{p0[2]}/{p1[2]}")
        return (low, 1.0, cleaned)

    # Exact base unit without prefix
    if low in _BASE_UNITS:
        return (_BASE_UNITS[low], 1.0, cleaned)

    # Single-character SI prefix + base unit (case-sensitive for m vs M, k vs K, etc.)
    if len(cleaned) >= 2 and cleaned[0] in _SI_PREFIXES:
        prefix = cleaned[0]
        rest = cleaned[1:]
        rest_low = rest.lower()
        if rest_low in _BASE_UNITS:
            return (_BASE_UNITS[rest_low], _SI_PREFIXES[prefix], cleaned)

    # Fallback: preserve normalized token as its own dimension
    return (low, 1.0, cleaned)


def verify_value_and_unit(
    json_val: float,
    json_unit: str,
    pdf_val: float,
    pdf_unit: str,
    rel_tol: float = 1e-3,
) -> dict[str, str]:
    """Strict field-level comparison of (json_val, json_unit) against (pdf_val, pdf_unit).

    Enforces V1.4.0 non-negotiable unit verification rule:
      - PDF unit recognized & compatible -> unit_status='PASS'
      - PDF unit recognized & incompatible -> unit_status='FAIL', overall='FAIL'
      - PDF unit NOT recognized for a dimensional JSON parameter -> unit_status='UNVERIFIED'
        (and overall='UNVERIFIED' if numeric value matches, or 'FAIL' if numeric value contradicts).
      NEVER returns overall='PASS' or unit_status='PASS' when pdf_unit cannot be identified for a dimensional parameter.
    """
    # Strict sign check (except 0)
    if abs(json_val) > 1e-12 and abs(pdf_val) > 1e-12:
        if (json_val < 0) != (pdf_val < 0):
            return {
                "value_status": "FAIL",
                "unit_status": "UNVERIFIED" if parse_unit(pdf_unit) is None and parse_unit(json_unit) is not None else "PASS",
                "overall": "FAIL",
                "reason": f"sign mismatch (JSON {json_val} vs PDF {pdf_val})",
            }

    ju = parse_unit(json_unit)
    pu = parse_unit(pdf_unit)

    # Dimensionless parameter (neither has a unit)
    if ju is None and pu is None:
        ok = abs(json_val - pdf_val) <= max(1e-9, abs(pdf_val) * rel_tol)
        return {
            "value_status": "PASS" if ok else "FAIL",
            "unit_status": "NOT_APPLICABLE",
            "overall": "PASS" if ok else "FAIL",
            "reason": "" if ok else f"value mismatch (JSON {json_val} vs PDF {pdf_val})",
        }

    # JSON dimensional, PDF unit unrecognized -> NEVER PASS!
    if ju is not None and pu is None:
        val_ok = abs(json_val - pdf_val) <= max(1e-9, abs(pdf_val) * rel_tol)
        if not val_ok:
            return {
                "value_status": "FAIL",
                "unit_status": "UNVERIFIED",
                "overall": "FAIL",
                "reason": f"value mismatch (JSON {json_val} {json_unit} vs PDF {pdf_val}; PDF unit unrecognized)",
            }
        return {
            "value_status": "PASS",
            "unit_status": "UNVERIFIED",
            "overall": "UNVERIFIED",
            "reason": f"PDF unit could not be identified on row; cannot verify dimensional unit '{json_unit}'",
        }

    # JSON omitted unit, PDF specifies one -> FAIL
    if ju is None and pu is not None:
        return {
            "value_status": "FAIL",
            "unit_status": "FAIL",
            "overall": "FAIL",
            "reason": f"missing unit (PDF specifies '{pdf_unit}')",
        }

    assert ju is not None and pu is not None
    j_dim, j_mult, _ = ju
    p_dim, p_mult, _ = pu
    if j_dim != p_dim:
        return {
            "value_status": "FAIL",
            "unit_status": "FAIL",
            "overall": "FAIL",
            "reason": f"unit dimension mismatch (JSON '{json_unit}' [{j_dim}] vs PDF '{pdf_unit}' [{p_dim}])",
        }

    j_scaled = json_val * j_mult
    p_scaled = pdf_val * p_mult
    tol = max(1e-15, abs(p_scaled) * rel_tol)
    if abs(j_scaled - p_scaled) <= tol:
        return {
            "value_status": "PASS",
            "unit_status": "PASS",
            "overall": "PASS",
            "reason": "",
        }
    if abs(json_val - pdf_val) <= max(1e-9, abs(pdf_val) * rel_tol) and j_mult != p_mult:
        return {
            "value_status": "PASS",
            "unit_status": "FAIL",
            "overall": "FAIL",
            "reason": f"unit magnitude mismatch (JSON '{json_val} {json_unit}' vs PDF '{pdf_val} {pdf_unit}')",
        }
    return {
        "value_status": "FAIL",
        "unit_status": "PASS",
        "overall": "FAIL",
        "reason": f"value/unit mismatch (JSON '{json_val} {json_unit}' vs PDF '{pdf_val} {pdf_unit}')",
    }


def units_compatible_and_scaled(
    json_val: float,
    json_unit: str,
    pdf_val: float,
    pdf_unit: str,
    rel_tol: float = 1e-3,
) -> tuple[bool, str]:
    """Compare (json_val, json_unit) against (pdf_val, pdf_unit) checking sign, dimension, and magnitude."""
    res = verify_value_and_unit(json_val, json_unit, pdf_val, pdf_unit, rel_tol=rel_tol)
    return res["overall"] == "PASS", res["reason"]


def _merge_colinear_horizontal_bars(
    raw_bars: list[tuple[float, float, float]]
) -> list[tuple[float, float, float]]:
    """Merge touching/overlapping horizontal segments sharing the same y-level.

    Table gridlines and register bit-box borders are often drawn as chained segments
    across columns. Merging colinear segments exposes their true full-table width so
    overline detection never mistakes table borders for active-low overlines.
    """
    if not raw_bars:
        return []
    # Sort by y, then x0
    sorted_bars = sorted(raw_bars, key=lambda b: (round(b[2], 1), b[0]))
    y_groups: list[list[tuple[float, float, float]]] = []
    for bar in sorted_bars:
        if y_groups and abs(bar[2] - y_groups[-1][0][2]) <= 1.2:
            y_groups[-1].append(bar)
        else:
            y_groups.append([bar])

    merged: list[tuple[float, float, float]] = []
    for grp in y_groups:
        grp.sort(key=lambda b: b[0])
        cur_x0, cur_x1, cur_y = grp[0]
        for x0, x1, y in grp[1:]:
            if x0 <= cur_x1 + 2.0:
                cur_x1 = max(cur_x1, x1)
                cur_y = (cur_y + y) / 2.0
            else:
                merged.append((cur_x0, cur_x1, cur_y))
                cur_x0, cur_x1, cur_y = x0, x1, y
        merged.append((cur_x0, cur_x1, cur_y))
    return merged


def detect_overline_hints(page: fitz.Page) -> list[dict[str, Any]]:
    """Detect short isolated horizontal vector bars directly above uppercase signal tokens.

    Improvements over V1.1:
      - Merges colinear horizontal segments before filtering, eliminating table gridlines
        and register bit-box borders (TI/ADI false positives).
      - Enforces tight horizontal containment around the word (or its '/'-delimited
        sub-token such as 'RDY' in 'DOUT/RDY').
    """
    drawings = page.get_drawings()
    if not drawings:
        return []

    raw_horiz: list[tuple[float, float, float]] = []
    for d in drawings:
        items = d.get("items") or []
        rect = d.get("rect")
        # Extract horizontal line segments or thin horizontal rectangles
        if rect is not None:
            w = rect.x1 - rect.x0
            h = rect.y1 - rect.y0
            if w >= 3.5 and h <= 2.2:
                raw_horiz.append((rect.x0, rect.x1, (rect.y0 + rect.y1) / 2.0))
                continue
        # Also inspect individual line primitives inside multi-segment paths
        for it in items:
            if it[0] == "l":
                p1, p2 = it[1], it[2]
                if abs(p1.y - p2.y) <= 1.5 and abs(p2.x - p1.x) >= 3.5:
                    raw_horiz.append((min(p1.x, p2.x), max(p1.x, p2.x), (p1.y + p2.y) / 2.0))

    if not raw_horiz:
        return []

    merged_bars = _merge_colinear_horizontal_bars(raw_horiz)
    # Real active-low overlines are short, isolated bars (never full-table rules)
    candidate_bars = [
        (x0, x1, y) for (x0, x1, y) in merged_bars if 4.0 <= (x1 - x0) <= 65.0
    ]
    if not candidate_bars:
        return []

    words = page.get_text("words")
    hints: list[dict[str, Any]] = []
    seen: set[tuple[str, int]] = set()
    for wx0, wy0, wx1, wy1, token, *_ in words:
        clean = normalize_dashes(token).strip(",.;:()[]{}")
        if not clean or len(clean) > 16 or clean.upper() in OVERLINE_STOPWORDS:
            continue
        if not re.match(r"^[A-Z][A-Z0-9_/-]{0,15}$", clean):
            continue
        word_h = max(wy1 - wy0, 4.0)
        word_w = max(wx1 - wx0, 1.0)
        is_compound = "/" in clean
        min_overlap_ratio = 0.22 if is_compound else 0.65

        for bx0, bx1, by in candidate_bars:
            vertical_gap = wy0 - by
            if not (-1.5 <= vertical_gap <= max(3.2, word_h * 0.38)):
                continue
            overlap = min(wx1, bx1) - max(wx0, bx0)
            bar_w = bx1 - bx0
            # Strict horizontal containment: bar must stay tightly aligned with the word
            # (or with a sub-token of a compound name like DOUT/RDY)
            if bx0 < wx0 - 3.5 or bx1 > wx1 + 3.5:
                continue
            if overlap >= word_w * min_overlap_ratio and bar_w <= word_w * 1.25 + 3.0:
                key = (clean, round(wy0))
                if key not in seen:
                    seen.add(key)
                    hints.append(
                        {
                            "token": clean,
                            "bbox": [round(wx0, 1), round(wy0, 1), round(wx1, 1), round(wy1, 1)],
                            "bar_bbox": [round(bx0, 1), round(by, 1), round(bx1, 1), round(by, 1)],
                            "note": "Isolated vector overline detected directly above token; verify active-low polarity visually.",
                        }
                    )
                break
    return hints


def extract_superscript_markers(page: fitz.Page) -> list[dict[str, Any]]:
    """Extract superscript footnote markers and their coordinates via PyMuPDF span geometry.

    Distinguishes superscripts (smaller font AND raised bottom edge y1 relative to
    adjacent normal-size spans on the same line) from subscripts (lowered y1) and
    ignores 'I2C' superscript '2'.
    """
    markers: list[dict[str, Any]] = []
    pdict = page.get_text("dict")
    for block in pdict.get("blocks", []):
        if block.get("type") != 0:
            continue
        for line in block.get("lines", []):
            spans = [s for s in line.get("spans", []) if s.get("text", "").strip()]
            if len(spans) < 2:
                continue
            max_size = max(s["size"] for s in spans)
            base_spans = [s for s in spans if s["size"] >= max_size * 0.9]
            if not base_spans:
                continue
            base_y1 = sum(s["bbox"][3] for s in base_spans) / len(base_spans)

            for idx, s in enumerate(spans):
                txt = s["text"].strip()
                if s["size"] >= max_size * 0.88:
                    continue
                # Must be vertically raised (superscript), not lowered (subscript)
                if s["bbox"][3] >= base_y1 - 1.1:
                    continue
                # Skip leading footnote definition marker at left margin (handled separately)
                if idx == 0 and s["bbox"][0] < 75.0:
                    continue
                # Skip I^2C
                prev_txt = spans[idx - 1]["text"].strip() if idx > 0 else ""
                next_txt = spans[idx + 1]["text"].strip() if idx + 1 < len(spans) else ""
                if txt == "2" and prev_txt.endswith("I") and next_txt.startswith("C"):
                    continue
                # Parse footnote numbers: "(1)", "[2]", "1", "1, 2", "3, 5", "5, 6"
                m_paren = re.findall(r"[\(\[](\d{1,2})[\)\]]", txt)
                nums: list[str] = []
                if m_paren:
                    nums = m_paren
                elif re.match(r"^\d{1,2}(?:\s*,\s*\d{1,2})*$", txt):
                    nums = re.findall(r"\d{1,2}", txt)
                if nums:
                    x0, y0, x1, y1 = s["bbox"]
                    markers.append(
                        {
                            "nums": nums,
                            "raw": txt,
                            "bbox": (x0, y0, x1, y1),
                            "yc": (y0 + y1) / 2.0,
                            "x0": x0,
                            "x1": x1,
                        }
                    )
    return markers


def extract_page_footnotes(page: fitz.Page) -> dict[str, str]:
    """Extract footnote definitions (num -> full text) from a PDF page.

    Supports both TI style '(1) ...' / '[1] ...' and ADI style superscript-digit
    leading footnotes ('1 Sample tested ...', '2 See Figure 3 ...').
    """
    footnotes: dict[str, str] = {}
    pdict = page.get_text("dict")
    page_h = page.rect.height

    # Collect visual lines with their first span metadata
    line_records: list[dict[str, Any]] = []
    for block in pdict.get("blocks", []):
        if block.get("type") != 0:
            continue
        for line in block.get("lines", []):
            spans = [s for s in line.get("spans", []) if s.get("text", "").strip()]
            if not spans:
                continue
            x0 = min(s["bbox"][0] for s in spans)
            y0 = min(s["bbox"][1] for s in spans)
            y1 = max(s["bbox"][3] for s in spans)
            full_text = "".join(s["text"] for s in spans).strip()
            if y0 > page_h - 55.0 and BOILERPLATE_RE.search(full_text):
                continue
            first = spans[0]
            body_sizes = [s["size"] for s in spans[1:]] if len(spans) > 1 else [first["size"]]
            body_size = max(body_sizes) if body_sizes else first["size"]
            body_y1 = max((s["bbox"][3] for s in spans[1:]), default=first["bbox"][3])
            is_sup_lead = (
                len(spans) >= 2
                and first["size"] < body_size * 0.82
                and first["bbox"][3] < body_y1 - 1.0
                and re.match(r"^\d{1,2}$", first["text"].strip()) is not None
            )
            line_records.append(
                {
                    "x0": x0,
                    "y0": y0,
                    "y1": y1,
                    "text": full_text,
                    "first_text": first["text"].strip(),
                    "is_sup_lead": is_sup_lead,
                    "size": body_size,
                }
            )

    # Merge lines that share the same visual baseline (using y1 so superscripts like I^2C don't reorder ahead of '(5)')
    line_records.sort(key=lambda r: (round(r["y1"] / 3.0), r["x0"]))
    merged_lines: list[dict[str, Any]] = []
    for rec in line_records:
        if merged_lines and abs(rec["y1"] - merged_lines[-1]["y1"]) <= 3.5 and rec["x0"] > merged_lines[-1]["x0"] + 5.0:
            merged_lines[-1]["text"] = merged_lines[-1]["text"] + " " + rec["text"]
            merged_lines[-1]["y0"] = min(merged_lines[-1]["y0"], rec["y0"])
            merged_lines[-1]["y1"] = max(merged_lines[-1]["y1"], rec["y1"])
        else:
            merged_lines.append(dict(rec))

    fn_paren_re = re.compile(r"^[\(\[（](\d{1,2})[\)\]）]\s*(.*)$")
    fn_dot_re = re.compile(r"^(\d{1,2})\.\s+([A-Za-z\u4e00-\u9fff].{4,})$")
    fn_adi_re = re.compile(r"^(\d{1,2})\s+([A-Z\u4e00-\u9fff].{4,})$")
    fn_zh_re = re.compile(r"^(?:注|註)\s*(\d{1,2})?\s*[:：.]\s*(.+)$")

    i = 0
    while i < len(merged_lines):
        rec = merged_lines[i]
        txt = rec["text"].strip()
        fn_num: str | None = None
        body_start = ""

        m_p = fn_paren_re.match(txt)
        m_d = fn_dot_re.match(txt)
        m_z = fn_zh_re.match(txt)
        if m_p and rec["x0"] < 90.0:
            fn_num = m_p.group(1)
            body_start = m_p.group(2).strip()
        elif m_z and rec["x0"] < 100.0:
            fn_num = m_z.group(1) or "1"
            body_start = m_z.group(2).strip()
        elif m_d and rec["x0"] < 95.0 and not SECTION_HEADING_RE.match(txt):
            fn_num = m_d.group(1)
            body_start = m_d.group(2).strip()
        elif rec["is_sup_lead"] and rec["x0"] < 90.0:
            m_a = fn_adi_re.match(txt)
            if m_a:
                fn_num = m_a.group(1)
                body_start = m_a.group(2).strip()

        if fn_num is not None:
            buf = [body_start] if body_start else []
            start_y = rec["y1"]
            j = i + 1
            while j < len(merged_lines):
                nxt = merged_lines[j]
                nxt_txt = nxt["text"].strip()
                if not nxt_txt or BOILERPLATE_RE.search(nxt_txt):
                    break
                if fn_paren_re.match(nxt_txt) or fn_dot_re.match(nxt_txt) or nxt["is_sup_lead"]:
                    break
                if SECTION_HEADING_RE.match(nxt_txt) or TABLE_TITLE_RE.match(nxt_txt) or ALL_CAPS_SECTION_RE.match(nxt_txt):
                    break
                if nxt["y0"] - start_y > 14.0:
                    break
                # Stop if next line looks like a diagram caption or new table header
                if re.match(r"^(?:Figure\s+\d|MIN\s+MAX|PARAMETER|www\.)", nxt_txt, re.IGNORECASE):
                    break
                buf.append(nxt_txt)
                start_y = nxt["y1"]
                j += 1
            full_fn = " ".join(" ".join(buf).split())
            if full_fn:
                # Keep first or append if same key doesn't already exist on same page
                if fn_num not in footnotes:
                    footnotes[fn_num] = full_fn
                else:
                    # Multi-table page (e.g. TPS54302 p.4 or p.5 has multiple (1) footnotes)
                    footnotes[f"{fn_num}@{int(rec['y0'])}"] = full_fn
            i = j
        else:
            i += 1

    # Augment with V1.4.0 table-aware footnote blocks (handles Onsemi '1.Text' and centered Espressif tables)
    try:
        t_boxes = [tuple(t.bbox) for t in table_model.safe_find_tables(page).tables]
    except Exception:
        t_boxes = []
    for blk in table_model.extract_page_footnote_blocks(page, table_bboxes=t_boxes):
        fn_num = blk["footnote_id"]
        full_fn = blk["text"]
        if fn_num not in footnotes:
            footnotes[fn_num] = full_fn
        elif full_fn not in footnotes.values():
            footnotes[f"{fn_num}@{int(blk['bbox'][1])}"] = full_fn

    return footnotes


@dataclass
class WordBox:
    x0: float
    y0: float
    x1: float
    y1: float
    text: str
    block_no: int
    line_no: int

    @property
    def xc(self) -> float:
        return (self.x0 + self.x1) / 2.0

    @property
    def yc(self) -> float:
        return (self.y0 + self.y1) / 2.0


@dataclass
class VisualRow:
    y0: float
    y1: float
    words: list[WordBox]
    superscript_fns: list[tuple[float, str]] = field(default_factory=list)  # (x0, fn_num)

    @property
    def yc(self) -> float:
        return (self.y0 + self.y1) / 2.0

    @property
    def text(self) -> str:
        return " ".join(w.text for w in self.words)


def extract_visual_rows(page: fitz.Page) -> list[VisualRow]:
    """Group page words into horizontally-ordered visual rows using bbox y-coordinates."""
    raw_words = page.get_text("words")
    page_h = page.rect.height
    boxes: list[WordBox] = []
    for x0, y0, x1, y1, txt, bno, lno, _ in raw_words:
        if y0 > page_h - 46.0 and txt.strip().lower() in ("www.ti.com", "submit", "document", "feedback"):
            continue
        boxes.append(WordBox(x0, y0, x1, y1, txt, bno, lno))

    if not boxes:
        return []

    boxes.sort(key=lambda w: (w.yc, w.x0))
    rows: list[VisualRow] = []
    for wb in boxes:
        placed = False
        # Check recent rows for vertical overlap / same visual line
        for row in reversed(rows[-4:]):
            # Tolerance accommodates superscripts and slightly shifted cells
            row_h = max(row.y1 - row.y0, 6.0)
            if abs(wb.yc - row.yc) <= max(4.2, row_h * 0.48):
                row.words.append(wb)
                row.y0 = min(row.y0, wb.y0)
                row.y1 = max(row.y1, wb.y1)
                placed = True
                break
        if not placed:
            rows.append(VisualRow(wb.y0, wb.y1, [wb]))

    # Sort words left-to-right within each row and filter running footers/headers
    cleaned_rows: list[VisualRow] = []
    for row in rows:
        row.words.sort(key=lambda w: w.x0)
        txt = row.text.strip()
        if (row.y0 < 48.0 or row.y0 > page_h - 55.0) and BOILERPLATE_RE.search(txt):
            continue
        cleaned_rows.append(row)

    cleaned_rows.sort(key=lambda r: r.y0)

    # Attach superscript footnote markers to their visual rows
    sup_markers = extract_superscript_markers(page)
    for m in sup_markers:
        for row in cleaned_rows:
            if row.y0 - 3.5 <= m["yc"] <= row.y1 + 2.5:
                for num in m["nums"]:
                    row.superscript_fns.append((m["x0"], num))
                break

    return cleaned_rows


def infer_section_category(heading: str) -> str:
    h = heading.lower()
    if "absolute maximum" in h or "maximum ratings" in h or "limiting value" in h or "绝对最大" in heading or "极限参数" in heading or "极限额定" in heading:
        return "abs_max"
    if "recommended operating" in h or "operating conditions" in h or "推荐工作" in heading or "建议工作" in heading or "工作条件" in heading:
        return "recommended"
    if "timing" in h or "switching characteristic" in h or "dynamic characteristic" in h or "时序" in heading or "开关特性" in heading:
        return "timing"
    if "thermal" in h or "热阻" in heading or "热特性" in heading or "热信息" in heading:
        return "thermal"
    if "esd" in h or "静电" in heading:
        return "esd"
    if "electrical characteristic" in h or "static characteristic" in h or "specification" in h or "电气特性" in heading or "电特性" in heading or "电性能" in heading:
        return "electrical"
    return "other"


@dataclass
class SpecRow:
    page: int
    y0: float
    y1: float
    section: str
    table_id: str
    section_category: str
    param_text: str
    parent_param_text: str
    condition_text: str
    min_vals: list[float]
    typ_vals: list[float]
    max_vals: list[float]
    single_vals: list[float]
    unit: str
    unit_qualifier: str  # "", "min", "typ", "max", "nom", "min/max"
    row_footnotes: set[str]
    header_footnotes: set[str]
    col_footnotes: dict[str, set[str]]  # {"min": {...}, "typ": {...}, "max": {...}, "cond": {...}}
    subgroup_footnotes: set[str]
    raw_line: str
    has_structured_columns: bool
    table_conditions: str = ""
    symbol_text: str = ""
    bbox: tuple[float, float, float, float] = (0.0, 0.0, 0.0, 0.0)
    unit_inherited_from: tuple[int, int] | None = None


def table_2d_to_spec_rows(tbl: table_model.Table2D) -> list[SpecRow]:
    """Convert a 2D bordered table (`Table2D`) into `SpecRow`s with full merged-cell & unit inheritance.

    Guards against semi-bordered TI-style tables where `find_tables()` squished multiple borderless
    columns (e.g. '4.5 28' inside MIN while MAX is empty); those rows are skipped so the spatial
    header-x-band parser handles them cleanly.
    """
    out: list[SpecRow] = []
    roles = tbl.col_roles
    has_mtm = any(r in ("min", "typ", "max") for r in roles)
    has_val = any(r == "value" for r in roles)
    if not (has_mtm or has_val):
        # Also allow thermal/multi-package tables where unit column exists and another column holds numbers
        if "unit" not in roles:
            return out

    active_subgroup = ""
    active_subgroup_fns: set[str] = set()

    for r_idx, row in enumerate(tbl.rows):
        if r_idx in tbl.header_rows:
            continue
        if not row:
            continue

        # Subgroup divider row
        if all(c.cell_kind in ("subgroup", "not_specified", "inherited") for c in row) and any(c.cell_kind == "subgroup" for c in row):
            sg_texts = [c.text for c in row if c.cell_kind == "subgroup" and c.text]
            active_subgroup = " ".join(sg_texts).strip()
            active_subgroup_fns = {fn for c in row for fn in c.superscript_fns}
            continue

        param_parts: list[str] = []
        sym_parts: list[str] = []
        cond_parts: list[str] = []
        min_cell = ""
        typ_cell = ""
        max_cell = ""
        val_parts: list[str] = []
        unit_cell = ""
        unit_inh: tuple[int, int] | None = None
        row_fns: set[str] = set()

        for ci, cell in enumerate(row):
            role = roles[ci] if ci < len(roles) else "other"
            txt = cell.text.strip()
            row_fns.update(cell.superscript_fns)
            if role == "param" and txt:
                param_parts.append(txt)
            elif role == "symbol" and txt and cell.cell_kind not in ("not_specified", "not_applicable"):
                sym_parts.append(txt)
            elif role == "cond" and txt and cell.cell_kind not in ("not_specified", "not_applicable"):
                cond_parts.append(txt)
            elif role == "min":
                min_cell = (min_cell + " " + txt).strip()
            elif role == "typ":
                typ_cell = (typ_cell + " " + txt).strip()
            elif role == "max":
                max_cell = (max_cell + " " + txt).strip()
            elif role == "value" and txt:
                val_parts.append(txt)
            elif role == "unit" and txt and cell.cell_kind not in ("not_specified", "not_applicable"):
                unit_cell = txt
                unit_inh = cell.inherited_from
            elif role == "other" and txt and cell.cell_kind not in ("not_specified", "not_applicable"):
                if not (has_mtm or has_val):
                    val_parts.append(txt)
                else:
                    # Descriptive/package column (e.g. 'SO8N', 'SOT25', 'LQFP48') -> preserve in conditions for disambiguation
                    cond_parts.append(txt)

        # Parse numeric cells
        min_vals: list[float] = []
        typ_vals: list[float] = []
        max_vals: list[float] = []
        single_vals: list[float] = []

        unit_str = unit_cell
        unit_qual = ""
        m_q = UNIT_QUALIFIER_RE.search(unit_cell)
        if m_q:
            unit_qual = m_q.group(1).lower()
            unit_str = UNIT_QUALIFIER_RE.sub("", unit_cell).strip()

        if has_mtm:
            p_min, pair_lo, pair_hi = _parse_numbers_from_cell(min_cell)
            p_typ, _, _ = _parse_numbers_from_cell(typ_cell)
            p_max, _, pair_hi2 = _parse_numbers_from_cell(max_cell)
            # Guard: skip rows where borderless MIN/MAX got squished into one column (e.g. TI '4.5 28' in min while max=='')
            if len(p_min) >= 2 and not p_max and not pair_lo:
                continue
            if len(p_typ) >= 2 and not p_max:
                continue
            min_vals.extend(p_min + pair_lo)
            typ_vals.extend(p_typ)
            max_vals.extend(p_max + pair_hi + pair_hi2)
        else:
            val_joined = " ".join(val_parts).strip()
            if val_joined:
                plain, pair_lo, pair_hi = _parse_numbers_from_cell(val_joined)
                if not unit_str:
                    m_rng = RANGE_TEXT_RE.search(normalize_dashes(val_joined))
                    if m_rng:
                        unit_str = (m_rng.group(4) or m_rng.group(2) or "").strip()
                    else:
                        m_u = re.search(
                            r"[+-]?\d+(?:\.\d+)?\s*(°C/W|°C|[munpkMGµμ]?[VAHFsWΩ]|mA|uA|µA|nA|pA|kHz|MHz|ns|us|ms|dB|ppm|%)",
                            normalize_dashes(val_joined),
                        )
                        if m_u:
                            unit_str = m_u.group(1)
                if unit_qual == "min/max" or (pair_lo and pair_hi):
                    min_vals.extend(pair_lo if pair_lo else plain[:1])
                    max_vals.extend(pair_hi if pair_hi else plain[1:2])
                elif unit_qual == "min":
                    min_vals.extend(plain + pair_lo)
                elif unit_qual == "max":
                    max_vals.extend(plain + pair_hi)
                elif unit_qual in ("typ", "nom"):
                    typ_vals.extend(plain)
                else:
                    single_vals.extend(plain)
                    if pair_lo:
                        min_vals.extend(pair_lo)
                    if pair_hi:
                        max_vals.extend(pair_hi)

        if not (min_vals or typ_vals or max_vals or single_vals):
            continue

        sym_text = " ".join(sym_parts).strip()
        p_text = " ".join(param_parts).strip()
        # Combine symbol + param so symbol-based and name-based scoring both match cleanly
        full_param = f"{sym_text} {p_text}".strip() if (sym_text and sym_text.lower() not in p_text.lower()) else (p_text or sym_text)
        cond_text = " ".join(cond_parts).strip()
        # If param has parenthesized conditions (e.g. Onsemi "Output Voltage | 3.3 V | (Vin = 5.3 V, ...)"), also expose in condition_text
        if not cond_text and "(" in p_text:
            cond_text = p_text

        xs0 = [c.bbox[0] for c in row if c.bbox != (0.0, 0.0, 0.0, 0.0)]
        ys0 = [c.bbox[1] for c in row if c.bbox != (0.0, 0.0, 0.0, 0.0)]
        xs1 = [c.bbox[2] for c in row if c.bbox != (0.0, 0.0, 0.0, 0.0)]
        ys1 = [c.bbox[3] for c in row if c.bbox != (0.0, 0.0, 0.0, 0.0)]
        # Exclude tall vertically-spanning cells from inflating the row's vertical y0/y1 bbox
        non_span_ys0 = [c.bbox[1] for c in row if c.row_span == 1 and c.bbox != (0.0, 0.0, 0.0, 0.0)]
        non_span_ys1 = [c.bbox[3] for c in row if c.row_span == 1 and c.bbox != (0.0, 0.0, 0.0, 0.0)]
        ry0 = min(non_span_ys0) if non_span_ys0 else (min(ys0) if ys0 else 0.0)
        ry1 = max(non_span_ys1) if non_span_ys1 else (max(ys1) if ys1 else 0.0)
        row_bbox = (min(xs0) if xs0 else 0.0, ry0, max(xs1) if xs1 else 0.0, ry1)

        raw_line = " | ".join(c.text for c in row if c.text)
        out.append(
            SpecRow(
                page=row[0].source_page,
                y0=ry0,
                y1=ry1,
                section=tbl.section,
                table_id=tbl.table_id,
                section_category=tbl.section_category,
                param_text=full_param,
                parent_param_text=active_subgroup,
                condition_text=cond_text,
                min_vals=min_vals,
                typ_vals=typ_vals,
                max_vals=max_vals,
                single_vals=single_vals,
                unit=unit_str,
                unit_qualifier=unit_qual,
                row_footnotes=row_fns,
                header_footnotes=set(tbl.header_footnotes),
                col_footnotes={k: set(v) for k, v in tbl.col_footnotes.items()},
                subgroup_footnotes=set(active_subgroup_fns),
                raw_line=raw_line,
                has_structured_columns=True,
                table_conditions=tbl.table_conditions,
                symbol_text=sym_text,
                bbox=row_bbox,
                unit_inherited_from=unit_inh,
            )
        )
    return out


def _detect_spec_header_cols(row: VisualRow) -> dict[str, tuple[float, float]] | None:
    """Detect column header words (MIN, TYP/NOM, MAX, UNIT, PARAMETER, VALUE, RATING, LIMIT).

    Returns mapping col_name -> (x0, x1) if this visual row is a spec table header.
    """
    # A column header row must not be a data row containing numeric measurements or inline 'Min X, Max Y'
    if any(NUM_TOKEN_RE.match(normalize_dashes(w.text).strip(",;()%")) for w in row.words):
        # Allow superscript footnote digits like '2' after 'Parameter1,' (size-separated), so only reject
        # standalone numbers when not preceded by a comma or when decimal/signed or > 15
        for idx, w in enumerate(row.words):
            tok = normalize_dashes(w.text).strip(",;()%")
            if NUM_TOKEN_RE.match(tok):
                val = abs(float(tok))
                prev_ends_comma = idx > 0 and row.words[idx - 1].text.endswith(",")
                if ("." in tok or val > 15 or not prev_ends_comma):
                    return None

    cols: dict[str, tuple[float, float]] = {}
    for w in row.words:
        # Strip trailing superscript footnote tags like MIN(3), MAX(3), TYP(4), Parameter1, Parameter1,2
        base = re.sub(r"(?:[\(\[]\d+(?:,\s*\d+)*[\)\]]|\d+(?:,\s*\d*)*),?$", "", w.text).strip(",.;:")
        up = base.upper()
        if up in ("MIN", "最小值", "最小") and "min" not in cols:
            cols["min"] = (w.x0, w.x1)
        elif up in ("TYP", "NOM", "典型值", "典型") and "typ" not in cols:
            cols["typ"] = (w.x0, w.x1)
        elif up in ("MAX", "最大值", "最大") and "max" not in cols:
            cols["max"] = (w.x0, w.x1)
        elif up in ("UNIT", "UNITS", "单位") and "unit" not in cols:
            cols["unit"] = (w.x0, w.x1)
        elif up in ("PARAMETER", "PARAMETERS", "CHARACTERISTIC", "CHARACTERISTICS", "参数", "项目", "符号") and "param" not in cols:
            cols["param"] = (w.x0, w.x1)
        elif up in ("VALUE", "数值", "额定值") and "value" not in cols:
            cols["value"] = (w.x0, w.x1)
        elif up in ("RATING", "RATINGS", "极限值") and "rating" not in cols:
            cols["rating"] = (w.x0, w.x1)
        elif up in ("CONDITIONS", "CONDITIONS/COMMENTS", "TEST", "测试条件", "条件") and "cond" not in cols:
            cols["cond"] = (w.x0, w.x1)
        elif up in ("LIMIT", "LIMITS", "限值") and "limit" not in cols:
            cols["limit"] = (w.x0, w.x1)
        elif up == "METRIC" and "param" not in cols:
            cols["param"] = (w.x0, w.x1)

    # Valid spec header patterns:
    # 1. Multi-column MIN/TYP/MAX + UNIT (TI style)
    if ("min" in cols or "typ" in cols or "max" in cols) and ("unit" in cols or len({"min", "typ", "max"} & set(cols)) >= 2):
        return cols
    # 2. ADI style: Parameter + Unit + (Limit/Conditions or middle device column)
    if "param" in cols and "unit" in cols:
        if "limit" not in cols and "value" not in cols:
            px1 = cols["param"][1]
            ux0 = cols["unit"][0]
            mid_words = [w for w in row.words if w.x0 > px1 + 15.0 and w.x1 < ux0 - 3.0]
            if mid_words:
                cols["value"] = (min(w.x0 for w in mid_words), max(w.x1 for w in mid_words))
        return cols
    # 3. 2-column Parameter + Rating (ADI Abs Max) or Value + Unit (TI ESD/Thermal)
    if ("param" in cols and "rating" in cols) or ("value" in cols and "unit" in cols):
        return cols
    if "param" in cols and "unit" in cols:
        return cols
    return None


def _build_col_bands(
    cols: dict[str, tuple[float, float]], page_width: float
) -> list[tuple[str, float, float]]:
    """Convert column header x-positions into non-overlapping horizontal x-bands."""
    eff_cols = dict(cols)
    # When a table omits the 'PARAMETER' header word (e.g. TI Abs Max / Rec Op / ESD),
    # prepend an implicit 'param' column for everything to the left of the first data column.
    ordered_init = sorted(eff_cols.items(), key=lambda kv: kv[1][0])
    if "param" not in eff_cols and ordered_init:
        first_x0 = ordered_init[0][1][0]
        if first_x0 > 120.0:
            eff_cols["param"] = (0.0, max(60.0, first_x0 - 36.0))

    ordered = sorted(eff_cols.items(), key=lambda kv: kv[1][0])
    bands: list[tuple[str, float, float]] = []
    for idx, (cname, (x0, x1)) in enumerate(ordered):
        if idx == 0:
            left = 0.0
        else:
            prev_name, (_, prev_x1) = ordered[idx - 1]
            left = (prev_x1 + x0) / 2.0
            if cname in ("min", "typ", "max", "unit", "value") and prev_name in ("cond", "param"):
                left = max(prev_x1 + 4.0, x0 - 22.0)
            elif cname == "cond" and prev_name == "unit":
                left = min(left, x0 - 6.0)
            elif cname == "limit" and prev_name == "param":
                left = min(left, x0 - 6.0)
        if idx == len(ordered) - 1:
            right = page_width + 10.0
        else:
            next_name, (next_x0, _) = ordered[idx + 1]
            right = (x1 + next_x0) / 2.0
            if next_name in ("min", "typ", "max", "unit", "value") and cname in ("cond", "param"):
                right = max(x1 + 4.0, next_x0 - 22.0)
            elif next_name == "cond" and cname == "unit":
                right = min(right, next_x0 - 6.0)
            elif next_name == "limit" and cname == "param":
                right = min(right, next_x0 - 6.0)
        bands.append((cname, left, right))
    # Guarantee contiguous non-overlapping boundaries
    for i in range(len(bands) - 1):
        c1, l1, _ = bands[i]
        c2, l2, _ = bands[i + 1]
        bands[i] = (c1, l1, l2)
    return bands


def _assign_word_to_col(w: WordBox, bands: list[tuple[str, float, float]]) -> str:
    # For numeric values in TI tables, numbers are right-aligned under MIN/TYP/MAX headers
    ref_x = w.xc
    for cname, left, right in bands:
        if left <= ref_x < right:
            return cname
    return bands[-1][0] if bands else "param"


def _parse_numbers_from_cell(text: str) -> tuple[list[float], list[float], list[float]]:
    """Parse numbers from a single cell. Returns (plain_nums, min_from_pair, max_from_pair)."""
    # Strip trailing/attached footnote references like "2.0(1)", "5.5(2)(3)" before numeric parsing
    norm = re.sub(r"(?<=\d)\s*(?:[\(\[]\d{1,2}(?:,\s*\d{1,2})*[\)\]])+", "", normalize_dashes(text)).strip()
    if not norm:
        return [], [], []
    # Check slash pair like "2.7/5.25" or "1.4/2"
    m_sl = SLASH_PAIR_RE.match(norm)
    if m_sl:
        return [], [float(m_sl.group(1))], [float(m_sl.group(2))]
    # Check ± value like "±15" or "±2500"
    m_pm = PM_NUM_RE.match(norm)
    if m_pm:
        v = float(m_pm.group(1))
        return [v, -v], [], []
    # Check range like "-0.3 V to +7 V" or "4.17 - 470"
    m_rng = RANGE_TEXT_RE.search(norm)
    if m_rng and (" to " in norm.lower() or re.search(r"\d\s+-\s+\d", norm)):
        return [], [float(m_rng.group(1))], [float(m_rng.group(3))]
    # Single or multiple plain numbers (ignoring expressions like "0.3*VDD" or "AVDD - 1.1")
    if re.search(r"\b(?:VDD|AVDD|DVDD|GND|VREF|VIN|FS)\b", norm, re.IGNORECASE):
        return [], [], []
    nums: list[float] = []
    for tok in norm.split():
        clean_tok = tok.strip(",;()%")
        if NUM_TOKEN_RE.match(clean_tok):
            nums.append(float(clean_tok))
        elif PM_NUM_RE.match(clean_tok):
            v = float(PM_NUM_RE.match(clean_tok).group(1))
            nums.extend([v, -v])
    return nums, [], []


def extract_spec_rows(
    page: fitz.Page,
    page_num: int,
    inherited_section: str = "",
    inherited_table_id: str = "",
) -> tuple[list[SpecRow], str, str]:
    """Parse specification table rows on a page with full coordinate & footnote binding.

    Returns (spec_rows, last_section_heading, last_table_id) so callers can propagate
    section/table context across multi-page tables.
    """
    rows = extract_visual_rows(page)
    page_w = page.rect.width

    cur_section = inherited_section
    cur_table_id = inherited_table_id
    cur_cat = infer_section_category(cur_section)
    cur_cols: dict[str, tuple[float, float]] | None = None
    cur_bands: list[tuple[str, float, float]] = []
    header_fns: set[str] = set()
    col_fns: dict[str, set[str]] = {"min": set(), "typ": set(), "max": set(), "cond": set()}
    subgroup_fns: set[str] = set()
    parent_param = ""
    header_parent_param = ""
    pending_subtitle_fns: set[str] = set()
    pending_table_conds: list[str] = []
    active_table_conds: str = ""

    spec_rows: list[SpecRow] = []

    for row in rows:
        txt = row.text.strip()
        if not txt:
            continue

        # Stop table parsing when entering footnote definitions at the bottom of a section
        if re.match(r"^(?:[\(\[（]\d{1,2}[\)\]）]|(?:注|註)\s*\d*[:：.])\s*", txt) and row.words[0].x0 < 85.0:
            cur_cols = None
            cur_bands = []
            parent_param = ""
            header_parent_param = ""
            continue

        # Detect Section heading
        m_sec = SECTION_HEADING_RE.match(txt)
        if m_sec and len(txt) < 95:
            cur_section = txt
            cur_cat = infer_section_category(txt)
            cur_cols = None
            cur_bands = []
            header_fns = set()
            col_fns = {"min": set(), "typ": set(), "max": set(), "cond": set()}
            subgroup_fns = set()
            parent_param = ""
            header_parent_param = ""
            pending_subtitle_fns = set()
            pending_table_conds = []
            active_table_conds = ""
            continue

        if ALL_CAPS_SECTION_RE.match(txt):
            cur_section = txt
            cur_cat = infer_section_category(txt)
            cur_cols = None
            cur_bands = []
            header_fns = set()
            col_fns = {"min": set(), "typ": set(), "max": set(), "cond": set()}
            subgroup_fns = set()
            parent_param = ""
            header_parent_param = ""
            pending_subtitle_fns = set()
            pending_table_conds = []
            active_table_conds = ""
            continue

        # Detect Table caption
        m_tbl = TABLE_TITLE_RE.match(txt)
        if m_tbl:
            cur_table_id = " ".join(m_tbl.group(1).split())
            if m_tbl.group(2):
                sub_cat = infer_section_category(m_tbl.group(2))
                if sub_cat != "other":
                    cur_cat = sub_cat
            continue

        # Detect table subtitle conditions ("over operating free-air temperature range (unless otherwise noted)(1)"
        # or "TJ = -40°C to +125°C, VIN = 4.5 V to 28 V" or Chinese "除非另有说明，TA = 25°C")
        if cur_cols is None and (
            "unless otherwise" in txt.lower()
            or "all specifications" in txt.lower()
            or "除非另有说明" in txt
            or "除非特别说明" in txt
            or re.search(r"\b(?:T[AJ]|V(?:IN|DD|CC|OUT|BUS)|AVDD|DVDD|IOUT|CLKIN)\s*=", normalize_dashes(txt), re.IGNORECASE)
        ):
            pending_table_conds.append(txt)
            for _, fn in row.superscript_fns:
                pending_subtitle_fns.add(fn)
            for m in re.finditer(r"[\(\[](\d{1,2})[\)\]]", txt):
                pending_subtitle_fns.add(m.group(1))
            continue

        # Detect table column header row
        detected_cols = _detect_spec_header_cols(row)
        if detected_cols is not None:
            cur_cols = detected_cols
            cur_bands = _build_col_bands(cur_cols, page_w)
            header_fns = set(pending_subtitle_fns)
            active_table_conds = " ; ".join(pending_table_conds).strip()
            pending_subtitle_fns = set()
            pending_table_conds = []
            col_fns = {"min": set(), "typ": set(), "max": set(), "cond": set()}
            subgroup_fns = set()
            parent_param = ""
            header_parent_param = ""

            # Assign header superscript footnotes to global header vs specific columns
            for x0, fn in row.superscript_fns:
                assigned = _assign_word_to_col(WordBox(x0, row.y0, x0 + 2, row.y1, "", 0, 0), cur_bands)
                if assigned in ("min", "typ", "max", "cond"):
                    col_fns[assigned].add(fn)
                else:
                    # Footnotes on 'Parameter', 'AD7798B/AD7799B', or 'Limit' apply to ALL rows
                    header_fns.add(fn)
            continue

        # If inside a structured spec table, parse row cells by column x-band
        if cur_cols is not None and cur_bands:
            buckets: dict[str, list[str]] = {}
            for wb in row.words:
                cname = _assign_word_to_col(wb, cur_bands)
                buckets.setdefault(cname, []).append(wb.text)

            param_cell = " ".join(buckets.get("param", [])).strip()
            cond_cell = " ".join(buckets.get("cond", [])).strip()
            min_cell = " ".join(buckets.get("min", [])).strip()
            typ_cell = " ".join(buckets.get("typ", [])).strip()
            max_cell = " ".join(buckets.get("max", [])).strip()
            val_cell = " ".join(buckets.get("value", []) + buckets.get("limit", []) + buckets.get("rating", [])).strip()
            unit_cell = " ".join(buckets.get("unit", [])).strip()

            # Check if this is an ALL-CAPS sub-group divider row inside the table
            # (e.g. "POWER REQUIREMENTS7", "SYSTEM CALIBRATION2", "INPUT SUPPLY", "OSCILLATOR")
            has_any_val = bool(min_cell or typ_cell or max_cell or val_cell or unit_cell)
            if not has_any_val and param_cell:
                clean_grp = re.sub(r"\d+(?:,\d+)*$", "", param_cell).strip()
                if clean_grp.isupper() and len(clean_grp) >= 3:
                    subgroup_fns = {fn for _, fn in row.superscript_fns}
                    parent_param = ""
                    header_parent_param = ""
                    continue
                # Header-only parent label spanning subsequent sub-rows
                header_parent_param = param_cell
                parent_param = param_cell
                if row.superscript_fns:
                    subgroup_fns = subgroup_fns | {fn for _, fn in row.superscript_fns}
                continue

            # Parse values into min / typ / max / single buckets
            min_vals: list[float] = []
            typ_vals: list[float] = []
            max_vals: list[float] = []
            single_vals: list[float] = []
            unit_str = unit_cell
            unit_qual = ""

            # Check qualifier embedded in Unit cell (ADI style: "ns min", "µA max", "V min/max", "µV typ")
            m_q = UNIT_QUALIFIER_RE.search(unit_cell)
            if m_q:
                unit_qual = m_q.group(1).lower()
                unit_str = UNIT_QUALIFIER_RE.sub("", unit_cell).strip()

            if "min" in cur_cols or "typ" in cur_cols or "max" in cur_cols:
                # Multi-column TI style
                p_min, pair_lo, pair_hi = _parse_numbers_from_cell(min_cell)
                min_vals.extend(p_min + pair_lo)
                p_typ, _, _ = _parse_numbers_from_cell(typ_cell)
                typ_vals.extend(p_typ)
                p_max, _, pair_hi2 = _parse_numbers_from_cell(max_cell)
                max_vals.extend(p_max + pair_hi + pair_hi2)
            elif val_cell:
                # Single-value or Rating column (ADI Table 1/2/3, TI Thermal/ESD)
                plain, pair_lo, pair_hi = _parse_numbers_from_cell(val_cell)
                # Extract inline unit if UNIT column absent (e.g. "-0.3 V to +7 V", "10 mA", "128°C/W")
                if not unit_str:
                    m_rng = RANGE_TEXT_RE.search(normalize_dashes(val_cell))
                    if m_rng:
                        unit_str = (m_rng.group(4) or m_rng.group(2) or "").strip()
                    else:
                        m_u = re.search(r"[+-]?\d+(?:\.\d+)?\s*(°C/W|°C|[munpkMGµμ]?[VAHFsWΩ]|mA|uA|µA|nA|pA|kHz|MHz|ns|us|ms|dB|ppm|%)", normalize_dashes(val_cell))
                        if m_u:
                            unit_str = m_u.group(1)

                if unit_qual == "min/max" or (pair_lo and pair_hi):
                    min_vals.extend(pair_lo if pair_lo else plain[:1])
                    max_vals.extend(pair_hi if pair_hi else plain[1:2])
                elif unit_qual == "min":
                    min_vals.extend(plain + pair_lo)
                elif unit_qual == "max":
                    max_vals.extend(plain + pair_hi)
                elif unit_qual in ("typ", "nom"):
                    typ_vals.extend(plain)
                else:
                    single_vals.extend(plain)
                    if pair_lo:
                        min_vals.extend(pair_lo)
                    if pair_hi:
                        max_vals.extend(pair_hi)

            # Check if this is a continuation line of the previous row's test_conditions (no numeric values)
            if not (min_vals or typ_vals or max_vals or single_vals):
                if spec_rows and (cond_cell or param_cell) and (row.y0 - spec_rows[-1].y1) <= 12.0:
                    if cond_cell:
                        spec_rows[-1].condition_text = (spec_rows[-1].condition_text + " " + cond_cell).strip()
                    if param_cell and not spec_rows[-1].param_text:
                        spec_rows[-1].param_text = param_cell
                    spec_rows[-1].row_footnotes.update(fn for _, fn in row.superscript_fns)
                    spec_rows[-1].y1 = max(spec_rows[-1].y1, row.y1)
                continue

            # Inherit parent_param ONLY when param_cell is empty; otherwise use header_parent_param (never sibling!)
            if param_cell:
                effective_param = param_cell
                effective_parent = header_parent_param
                if not (param_cell.startswith("(") and param_cell.endswith(")")):
                    parent_param = param_cell
            else:
                effective_param = parent_param
                effective_parent = header_parent_param if header_parent_param != parent_param else ""

            row_fns = {fn for _, fn in row.superscript_fns}
            for m in re.finditer(r"[\(\[](\d{1,2})[\)\]]", param_cell + " " + cond_cell):
                row_fns.add(m.group(1))

            spec_rows.append(
                SpecRow(
                    page=page_num,
                    y0=row.y0,
                    y1=row.y1,
                    section=cur_section,
                    table_id=cur_table_id,
                    section_category=cur_cat,
                    param_text=effective_param,
                    parent_param_text=effective_parent,
                    condition_text=cond_cell,
                    min_vals=min_vals,
                    typ_vals=typ_vals,
                    max_vals=max_vals,
                    single_vals=single_vals,
                    unit=unit_str,
                    unit_qualifier=unit_qual,
                    row_footnotes=row_fns,
                    header_footnotes=set(header_fns),
                    col_footnotes={k: set(v) for k, v in col_fns.items()},
                    subgroup_footnotes=set(subgroup_fns),
                    raw_line=txt,
                    has_structured_columns=True,
                    table_conditions=active_table_conds,
                    bbox=(min(w.x0 for w in row.words), row.y0, max(w.x1 for w in row.words), row.y1) if row.words else (0.0, row.y0, page_w, row.y1),
                )
            )
            continue

        # Fallback: unstructured inline prose spec line (e.g. "VIN: Min 4.5 V, Max 28 V (1)" or "VIN to GND: -0.3 V to 32 V")
        norm_txt = normalize_dashes(txt)
        inline_min: list[float] = []
        inline_typ: list[float] = []
        inline_max: list[float] = []
        inline_unit = ""

        for m in re.finditer(r"\b(Min|Typ|Nom|Max)\s+([+-]?\d+(?:\.\d+)?)\s*([A-Za-z°µμΩ/%]+)?", norm_txt, re.IGNORECASE):
            k = m.group(1).lower()
            v = float(m.group(2))
            if m.group(3) and not inline_unit:
                inline_unit = m.group(3).strip(",;.")
            if k == "min":
                inline_min.append(v)
            elif k in ("typ", "nom"):
                inline_typ.append(v)
            elif k == "max":
                inline_max.append(v)

        if not (inline_min or inline_typ or inline_max):
            m_r = re.search(
                r"([+-]?\d+(?:\.\d+)?)\s*([A-Za-z°µμΩ/%]+)?\s+to\s+([+-]?\d+(?:\.\d+)?)\s*([A-Za-z°µμΩ/%]+)?",
                norm_txt,
                re.IGNORECASE,
            )
            if m_r:
                inline_min.append(float(m_r.group(1)))
                inline_max.append(float(m_r.group(3)))
                inline_unit = (m_r.group(4) or m_r.group(2) or "").strip(",;.")

        if inline_min or inline_typ or inline_max:
            row_fns = {fn for _, fn in row.superscript_fns}
            for m in re.finditer(r"[\(\[](\d{1,2})[\)\]]", norm_txt):
                row_fns.add(m.group(1))
            spec_rows.append(
                SpecRow(
                    page=page_num,
                    y0=row.y0,
                    y1=row.y1,
                    section=cur_section,
                    table_id=cur_table_id,
                    section_category=cur_cat,
                    param_text=norm_txt.split(":")[0].strip() if ":" in norm_txt else norm_txt,
                    parent_param_text="",
                    condition_text=norm_txt,
                    min_vals=inline_min,
                    typ_vals=inline_typ,
                    max_vals=inline_max,
                    single_vals=[],
                    unit=inline_unit,
                    unit_qualifier="",
                    row_footnotes=row_fns,
                    header_footnotes=set(pending_subtitle_fns),
                    col_footnotes={"min": set(), "typ": set(), "max": set(), "cond": set()},
                    subgroup_footnotes=set(),
                    raw_line=txt,
                    has_structured_columns=False,
                    bbox=(min(w.x0 for w in row.words), row.y0, max(w.x1 for w in row.words), row.y1) if row.words else (0.0, row.y0, page_w, row.y1),
                )
            )

    # Fuse V1.4.0 2D bordered table rows (handles vertical/horizontal merges, Onsemi packed sub-rows, ST merged units, Espressif CN)
    try:
        tbls_2d, _, _, _ = table_model.extract_page_tables_and_footnotes(
            page,
            page_num,
            inherited_section=inherited_section,
            inherited_table_id=inherited_table_id,
        )
        t2d_spec_rows: list[SpecRow] = []
        for t2d in tbls_2d:
            t2d_spec_rows.extend(table_2d_to_spec_rows(t2d))

        # First enrich any VisualRow SpecRow that is missing its unit (e.g. ST Table 21 fHCLK vertically centered MHz)
        for sr in spec_rows:
            if not sr.unit:
                sr_ymid = 0.5 * (sr.y0 + sr.y1)
                for tsr in t2d_spec_rows:
                    if tsr.unit and abs(sr_ymid - 0.5 * (tsr.y0 + tsr.y1)) <= 6.5:
                        sr.unit = tsr.unit
                        sr.unit_inherited_from = tsr.unit_inherited_from
                        if sr.bbox == (0.0, 0.0, 0.0, 0.0):
                            sr.bbox = tsr.bbox
                        break

        # Append all clean Table2D SpecRows (deduplicating exact identical y-band + unit + values)
        for tsr in t2d_spec_rows:
            tsr_ymid = 0.5 * (tsr.y0 + tsr.y1)
            dup = False
            for sr in spec_rows:
                if (
                    abs(tsr_ymid - 0.5 * (sr.y0 + sr.y1)) <= 4.0
                    and sr.min_vals == tsr.min_vals
                    and sr.typ_vals == tsr.typ_vals
                    and sr.max_vals == tsr.max_vals
                    and sr.single_vals == tsr.single_vals
                    and sr.unit == tsr.unit
                    and normalize_for_match(sr.param_text) == normalize_for_match(tsr.param_text)
                ):
                    dup = True
                    break
            if not dup:
                spec_rows.append(tsr)
    except Exception:
        pass

    return spec_rows, cur_section, cur_table_id


@dataclass
class PinRow:
    page: int
    pin_num: str  # e.g. "1", "2", "DAP", "EPAD"
    name: str
    pin_type: str
    description: str
    y0: float
    y1: float
    has_overline: bool


def extract_pin_rows(page: fitz.Page, page_num: int) -> list[PinRow]:
    """Extract (pin_number, pin_name, pin_type, description) rows using bbox coordinates.

    Handles:
      - TI 'Table X-Y. Pin Functions' where NAME, NO., TYPE, DESCRIPTION are at the same y
        even though PyMuPDF text extraction emits them on separate lines.
      - ADI 'Table 4. Pin Function Descriptions' where Pin No., Mnemonic, Description share y.
      - Inline 'Pin N: NAME ...' lists.
    """
    rows = extract_visual_rows(page)
    overline_hints = detect_overline_hints(page)
    overline_tokens = {normalize_dashes(h["token"]).upper() for h in overline_hints}
    overline_boxes = [h["bbox"] for h in overline_hints]

    def _row_has_overline(name_str: str, row_y0: float, row_y1: float) -> bool:
        norm_name = normalize_dashes(name_str).upper()
        for h in overline_hints:
            htok = normalize_dashes(h["token"]).upper()
            hy0, hy1 = h["bbox"][1], h["bbox"][3]
            if (hy0 <= row_y1 + 4.0 and hy1 >= row_y0 - 4.0) and (
                htok == norm_name or htok in norm_name.split("/") or norm_name in htok.split("/")
            ):
                return True
        # Also accept page-level diagram overline on the exact same pin token
        parts = [p for p in norm_name.split("/") if p]
        return norm_name in overline_tokens or any(p in overline_tokens for p in parts)

    pin_rows: list[PinRow] = []
    # Find pin table header row
    name_col: tuple[float, float] | None = None
    no_col: tuple[float, float] | None = None
    type_col: tuple[float, float] | None = None
    desc_col: tuple[float, float] | None = None
    in_pin_table = False

    for idx, row in enumerate(rows):
        txt = row.text.strip()
        up_txt = txt.upper()

        # Check for TI 2-row header: "PIN / TYPE / DESCRIPTION" followed by "NAME / NO."
        # or single-row header: "Pin No. | Mnemonic | Description"
        # or Chinese header: "引脚号 | 引脚名称 | 类型 | 功能描述"
        has_name_hdr = any(
            w.text.upper().strip(".:") in ("NAME", "MNEMONIC", "SIGNAL", "名称", "引脚名", "引脚名称", "管脚名", "管脚名称", "信号名")
            for w in row.words
        )
        has_no_hdr = any(
            w.text.upper().strip(".:") in ("NO", "PIN", "NUM", "NUMBER", "引脚", "管脚", "引脚号", "管脚号", "序号", "编号")
            or re.match(r"^NO\.$", w.text, re.IGNORECASE)
            for w in row.words
        )
        has_desc_hdr = any(
            w.text.upper().startswith("DESC") or w.text.strip(".:：") in ("描述", "说明", "功能", "功能描述", "功能说明")
            for w in row.words
        )

        if has_name_hdr and (has_no_hdr or has_desc_hdr):
            in_pin_table = True
            name_col = no_col = type_col = desc_col = None
            for w in row.words:
                wu = w.text.upper().strip(".:：")
                if wu in ("NAME", "MNEMONIC", "SIGNAL", "名称", "引脚名", "引脚名称", "管脚名", "管脚名称", "信号名") and name_col is None:
                    name_col = (w.x0, w.x1)
                elif wu in ("NO", "NUM", "NUMBER", "引脚号", "管脚号", "序号", "编号") and no_col is None:
                    no_col = (w.x0, w.x1)
                elif wu in ("PIN", "引脚", "管脚") and no_col is None:
                    no_col = (w.x0, w.x1)
                elif (wu.startswith("TYPE") or wu in ("类型", "属性", "I/O")) and type_col is None:
                    type_col = (w.x0, w.x1)
                elif (wu.startswith("DESC") or wu in ("描述", "说明", "功能", "功能描述", "功能说明")) and desc_col is None:
                    desc_col = (w.x0, w.x1)
            # Look one row up for TYPE / DESCRIPTION if TI split header across 2 rows
            if idx > 0 and (type_col is None or desc_col is None):
                prev = rows[idx - 1]
                if row.y0 - prev.y1 <= 12.0:
                    for w in prev.words:
                        wu = w.text.upper().strip(".:")
                        if wu.startswith("TYPE") and type_col is None:
                            type_col = (w.x0, w.x1)
                        elif wu.startswith("DESC") and desc_col is None:
                            desc_col = (w.x0, w.x1)
            continue

        if in_pin_table and name_col is not None and no_col is not None:
            # Stop at footnotes or major section headings (dot-numbered like "6.1 ..." or ALL-CAPS headings;
            # never break on a bare integer pin row like "11 PSW Low-Side Power Switch")
            if re.match(r"^\(\d{1,2}\)\s+", txt) and row.words[0].x0 < 75.0:
                in_pin_table = False
                continue
            if ALL_CAPS_SECTION_RE.match(txt) or (re.match(r"^\d+\.\d+\s+[A-Z]", txt) and len(txt) < 95):
                in_pin_table = False
                continue

            cols: dict[str, tuple[float, float]] = {"name": name_col, "no": no_col}
            if type_col:
                cols["type"] = type_col
            if desc_col:
                cols["desc"] = desc_col
            else:
                rightmost = max(c[1] for c in cols.values())
                cols["desc"] = (rightmost + 25.0, page.rect.width)

            ordered = sorted(cols.items(), key=lambda kv: kv[1][0])
            bands: list[tuple[str, float, float]] = []
            for bi, (cn, (cx0, cx1)) in enumerate(ordered):
                if bi == 0:
                    left = 0.0
                else:
                    prev_cn, (px0, px1) = ordered[bi - 1]
                    if cn == "desc":
                        # If DESCRIPTION header is centered far right (TI style), start just right of prev col;
                        # if left-aligned near prev col (ADI style), start right at desc_col x0 - 3
                        left = min(px1 + 12.0, cx0 - 3.0) if cx0 - px1 < 45.0 else (px1 + 12.0)
                    else:
                        left = (px1 + cx0) / 2.0
                if bi == len(ordered) - 1:
                    right = page.rect.width + 10.0
                else:
                    next_cn, (nx0, _) = ordered[bi + 1]
                    if next_cn == "desc":
                        right = min(cx1 + 12.0, nx0 - 3.0) if nx0 - cx1 < 45.0 else (cx1 + 12.0)
                    else:
                        right = (cx1 + nx0) / 2.0
                bands.append((cn, left, right))
            for bi in range(len(bands) - 1):
                c1, l1, _ = bands[bi]
                c2, l2, _ = bands[bi + 1]
                bands[bi] = (c1, l1, l2)

            buckets: dict[str, list[str]] = {}
            for wb in row.words:
                assigned = bands[-1][0]
                for cn, lf, rt in bands:
                    if lf <= wb.x0 < rt:
                        assigned = cn
                        break
                buckets.setdefault(assigned, []).append(wb.text)

            raw_name = " ".join(buckets.get("name", [])).strip()
            raw_no = " ".join(buckets.get("no", [])).strip()
            raw_type = " ".join(buckets.get("type", [])).strip()
            raw_desc = " ".join(buckets.get("desc", [])).strip()

            # Strip superscript footnote tags like "DAP(2)" -> "DAP", "VDD_SPI 8" -> "VDD_SPI"
            clean_name = re.sub(r"[\(\[]\d+[\)\]]$", "", normalize_dashes(raw_name)).strip()
            clean_name = re.sub(r"\s+\d{1,2}(?:,\s*\d{1,2})*$", "", clean_name).strip()
            clean_no = normalize_dashes(raw_no).strip().upper()

            if clean_name and clean_no:
                # Handle comma-separated pin numbers (e.g. "1, 2" or "DAP")
                pin_nums = [p.strip() for p in re.split(r"[,/]", clean_no) if p.strip()]
                for pn in pin_nums:
                    if pn.isdigit() or pn in ("DAP", "EP", "EPAD", "PAD", "THERMAL", "NC", "N/A"):
                        pin_rows.append(
                            PinRow(
                                page=page_num,
                                pin_num=pn,
                                name=clean_name,
                                pin_type=raw_type,
                                description=raw_desc,
                                y0=row.y0,
                                y1=row.y1,
                                has_overline=_row_has_overline(clean_name, row.y0, row.y1),
                            )
                        )
            elif pin_rows and raw_desc and (row.y0 - pin_rows[-1].y1) <= 14.0:
                # Continuation line of previous pin's description
                pin_rows[-1].description = (pin_rows[-1].description + " " + raw_desc).strip()
                pin_rows[-1].y1 = max(pin_rows[-1].y1, row.y1)
            continue

        # Fallback: inline "Pin 1: VIN Input supply voltage"
        m_inline = re.match(r"^Pin\s+(\d+|EPAD|DAP)\s*[:\-]\s*([A-Za-z0-9_+/\-()#]+)\s*(.*)$", normalize_dashes(txt), re.IGNORECASE)
        if m_inline:
            pn = m_inline.group(1).upper()
            pname = m_inline.group(2).strip()
            pdesc = m_inline.group(3).strip()
            pin_rows.append(
                PinRow(
                    page=page_num,
                    pin_num=pn,
                    name=pname,
                    pin_type="",
                    description=pdesc,
                    y0=row.y0,
                    y1=row.y1,
                    has_overline=_row_has_overline(pname, row.y0, row.y1),
                )
            )

    return pin_rows


@dataclass
class RegFieldRow:
    msb: int
    lsb: int
    name: str
    access: str  # raw PDF type, e.g. "R", "R/W", "W", "" (if ADI register-level)
    reset_str: str
    description: str
    table_context: str = ""  # nearest preceding register heading or table caption on this page


@dataclass
class RegTableInfo:
    page: int
    reg_name: str
    address_tokens: list[str]
    reg_direction_hint: str  # "RO", "WO", "RW", or ""
    fields: list[RegFieldRow]


def _parse_bit_range(bit_text: str) -> tuple[int, int] | None:
    """Parse bit range like '15:14', '11', 'CR5 to CR3', 'MR15 to MR13', 'SR7', 'IO5, IO4'."""
    s = normalize_dashes(bit_text).strip()
    m_colon = re.match(r"^(\d{1,2})\s*:\s*(\d{1,2})$", s)
    if m_colon:
        a, b = int(m_colon.group(1)), int(m_colon.group(2))
        return (max(a, b), min(a, b))
    m_single = re.match(r"^(\d{1,2})$", s)
    if m_single:
        v = int(m_single.group(1))
        return (v, v)
    m_adi_range = re.match(r"^[A-Z]{1,4}(\d{1,2})\s*(?:to|-|:)\s*[A-Z]{0,4}(\d{1,2})$", s, re.IGNORECASE)
    if m_adi_range:
        a, b = int(m_adi_range.group(1)), int(m_adi_range.group(2))
        return (max(a, b), min(a, b))
    m_adi_single = re.match(r"^[A-Z]{1,4}(\d{1,2})$", s, re.IGNORECASE)
    if m_adi_single:
        v = int(m_adi_single.group(1))
        return (v, v)
    return None


def extract_register_field_tables(page: fitz.Page, page_num: int) -> list[RegFieldRow]:
    """Extract register bitfield table rows (TI, ADI, ST/GD32, and Chinese styles) with table_context."""
    rows = extract_visual_rows(page)
    page_w = page.rect.width
    fields: list[RegFieldRow] = []

    col_bands: list[tuple[str, float, float]] = []
    in_table = False
    cur_reg_ctx = ""

    for row in rows:
        txt = row.text.strip()
        # Track register heading / table caption context ONLY outside active table rows
        # so description prose mentioning another register (e.g. "data register", "STATUS register") never corrupts context!
        if not in_table and (
            TABLE_TITLE_RE.match(txt)
            or ALL_CAPS_SECTION_RE.match(txt)
            or (re.match(r"^\d+\.\d+(?:\.\d+)*\s+[A-Z\u4e00-\u9fff]", txt) and len(txt) < 110)
            or (len(txt) < 95 and re.search(r"\b[A-Z][A-Z0-9_-]{1,28}\s+(?:REGISTER|Field\s+Descriptions)\b", txt, re.IGNORECASE))
            or (len(txt) < 95 and re.search(r"(?:寄存器|地址偏移|偏移地址)", txt))
        ):
            cur_reg_ctx = (
                (cur_reg_ctx + " | " + txt).strip(" |")
                if (len(cur_reg_ctx) < 140 and not TABLE_TITLE_RE.match(txt) and not re.match(r"^\d+\.\d+", txt))
                else txt
            )

        # Detect TI header: Bit | Field | Type | Reset | Description
        # Detect ADI header: Bit Location | Bit Name | Description
        # Detect Chinese header: 位 / 位域 | 名称 / 字段 | 读写 / 属性 | 复位 | 描述
        w_lows = [w.text.lower().strip(".:：") for w in row.words]
        is_ti_hdr = any(t in w_lows for t in ("bit", "bits", "位", "位域")) and any(t in w_lows for t in ("field", "name", "名称", "字段", "符号")) and any(t in w_lows for t in ("type", "access", "r/w", "reset", "default", "读写", "属性", "复位", "复位值", "默认值"))
        is_adi_hdr = "bit" in w_lows and "location" in w_lows and "name" in w_lows
        is_zh_hdr = any(t in w_lows for t in ("位", "位域", "bit", "bits")) and any(t in w_lows for t in ("名称", "字段", "符号", "描述", "说明")) and len(row.words) >= 3

        if is_ti_hdr or is_adi_hdr or is_zh_hdr:
            cols: dict[str, tuple[float, float]] = {}
            for w in row.words:
                wl = w.text.lower().strip(".:：")
                if wl in ("bit", "bits", "位", "位域") and "bit" not in cols:
                    cols["bit"] = (w.x0, w.x1)
                elif wl in ("field", "name", "名称", "字段", "符号") and "field" not in cols:
                    cols["field"] = (w.x0, w.x1)
                elif wl in ("type", "access", "r/w", "rw", "读写", "属性", "访问") and "type" not in cols:
                    cols["type"] = (w.x0, w.x1)
                elif wl in ("reset", "default", "复位", "复位值", "默认值") and "reset" not in cols:
                    cols["reset"] = (w.x0, w.x1)
                elif (wl.startswith("desc") or wl in ("描述", "说明", "功能", "功能描述")) and "desc" not in cols:
                    cols["desc"] = (w.x0, w.x1)
            if "bit" in cols and ("field" in cols or "desc" in cols):
                ordered = sorted(cols.items(), key=lambda kv: kv[1][0])
                col_bands = []
                for bi, (cn, (cx0, cx1)) in enumerate(ordered):
                    left = 0.0 if bi == 0 else (ordered[bi - 1][1][1] + cx0) / 2.0
                    if cn in ("field", "type", "reset", "desc") and bi > 0:
                        left = min(left, cx0 - 8.0)
                    right = page_w + 10.0 if bi == len(ordered) - 1 else (cx1 + ordered[bi + 1][1][0]) / 2.0
                    col_bands.append((cn, left, right))
                for bi in range(len(col_bands) - 1):
                    c1, l1, _ = col_bands[bi]
                    c2, l2, r2 = col_bands[bi + 1]
                    col_bands[bi] = (c1, l1, l2)
                in_table = True
            continue

        if in_table and col_bands:
            # Stop on dot-numbered section headings (e.g. "7.6.27 Address..."), Table captions, or ALL-CAPS headings;
            # never break on a bare bit number row like "11 ERR_WD R 0 ..."
            is_dot_section = bool(re.match(r"^\d+\.\d+(?:\.\d+)*\s+[A-Z\u4e00-\u9fff]", txt)) and len(txt) < 100
            if is_dot_section or TABLE_TITLE_RE.match(txt) or ALL_CAPS_SECTION_RE.match(txt):
                if not re.search(r"(?:\(continued\)|续表|续\))", txt, re.IGNORECASE):
                    in_table = False
                    cur_reg_ctx = txt
                continue

            buckets: dict[str, list[str]] = {}
            for wb in row.words:
                assigned = col_bands[-1][0]
                for cn, lf, rt in col_bands:
                    if lf <= wb.x0 < rt:
                        assigned = cn
                        break
                buckets.setdefault(assigned, []).append(wb.text)

            bit_str = " ".join(buckets.get("bit", [])).strip()
            fld_str = " ".join(buckets.get("field", [])).strip()
            typ_str = " ".join(buckets.get("type", [])).strip()
            rst_str = " ".join(buckets.get("reset", [])).strip()
            dsc_str = " ".join(buckets.get("desc", [])).strip()

            br = _parse_bit_range(bit_str)
            if br is not None and (fld_str or dsc_str):
                msb, lsb = br
                clean_fld = re.sub(r"_\s+", "_", fld_str).strip()
                fields.append(
                    RegFieldRow(
                        msb=msb,
                        lsb=lsb,
                        name=clean_fld,
                        access=typ_str.upper(),
                        reset_str=rst_str,
                        description=dsc_str,
                        table_context=cur_reg_ctx,
                    )
                )
            elif fields and (dsc_str or rst_str):
                if dsc_str:
                    fields[-1].description = (fields[-1].description + " " + dsc_str).strip()
                if rst_str and not bit_str and not fld_str:
                    fields[-1].reset_str = (fields[-1].reset_str + " " + rst_str).strip()

    return fields


def address_matches_page(addr: int, raw_page: str, collapsed_page: str) -> bool:
    """Verify a register address appears on a page in hex, binary, or ADI RS2/RS1/RS0 format."""
    # 1. Standard hex formats: 0x18, 0x08, 18h, 8h
    hex_patterns = [
        rf"(?<![0-9a-f])0x0*{addr:x}(?![0-9a-f])",
        rf"(?<![0-9a-f])0*{addr:x}h(?![a-z0-9])",
    ]
    for pat in hex_patterns:
        if re.search(pat, collapsed_page, re.IGNORECASE):
            return True

    # 2. Binary formats: 0b010, b010, 010b (3-bit or 4-bit)
    for width in (3, 4, 8):
        if addr < (1 << width):
            bits = format(addr, f"0{width}b")
            if re.search(rf"(?<![01a-z])(?:0b|b){bits}(?![01])", collapsed_page, re.IGNORECASE):
                return True
            if re.search(rf"(?<![01]){bits}b(?![a-z0-9])", collapsed_page, re.IGNORECASE):
                return True

    # 3. ADI RS2, RS1, RS0 = b2, b1, b0 (comma or space separated, e.g. "RS2, RS1, RS0 = 0, 1, 0")
    if 0 <= addr <= 7:
        b2, b1, b0 = (addr >> 2) & 1, (addr >> 1) & 1, addr & 1
        adi_pat = rf"rs2\s*,\s*rs1\s*,\s*rs0\s*=\s*{b2}\s*,\s*{b1}\s*,\s*{b0}\b"
        if re.search(adi_pat, collapsed_page, re.IGNORECASE):
            return True
        # Table 10 style: "0  1  0" followed by register name on same/adjacent lines
        tbl_pat = rf"(?:^|\s){b2}\s+{b1}\s+{b0}\s+(?:communication|status|mode|configuration|data|id|io|offset|full-scale)"
        if re.search(tbl_pat, collapsed_page, re.IGNORECASE):
            return True

    return False


STD_PACKAGE_FAMILY_RE = re.compile(
    r"\b(WQFN|VQFN|QFN|WSON|VSON|SON|SOT-?23|SOT-?223|SOT-?89|TSSOP|SSOP|MSOP|SOIC|SOP|"
    r"LQFP|TQFP|QFP|FBGA|TFBGA|BGA|WLCSP|CSP|DFN|UDFN|PDIP|DIP|TO-?\d+)\b",
    re.IGNORECASE,
)


def parse_parametric_opn_scheme(doc: fitz.Document) -> dict[str, Any] | None:
    """Parse parametric Ordering Information scheme pages (e.g. ST STM32, GD32, NXP, Microchip).

    Extracts ordered slot definitions (`name` -> `{code: description}`) from an ordering scheme page
    containing 'Ordering information' / 'Part numbering' + an 'Example' token breakdown and `CODE = meaning` entries.
    """
    scheme_page_idx: int | None = None
    for idx in range(len(doc)):
        txt = normalize_dashes(doc[idx].get_text("text"))
        if re.search(r"(?:ordering\s+information|part\s+numbering|order\s+code|订购信息)", txt, re.IGNORECASE):
            # Look for slot-mapping lines like "J = 8", "6 = 32 Kbytes", "T = LQFP"
            eq_hits = re.findall(r"(?m)^\s*([A-Z0-9_]{1,8})\s*=\s*(.{2,80})$", txt)
            if len(eq_hits) >= 4 and re.search(r"\b(?:example|device\s+family|pin\s+count|package\s+type|flash\s+memory|temperature\s+range)\b", txt, re.IGNORECASE):
                scheme_page_idx = idx
                break
    if scheme_page_idx is None:
        return None

    page = doc[scheme_page_idx]
    lines = [normalize_dashes(ln).strip() for ln in page.get_text("text").splitlines() if ln.strip()]

    # Recognizable slot category headings
    slot_heading_re = re.compile(
        r"^(Device\s+family|Product\s+type|Device\s+subfamily|Subfamily|Family|Core|Series|"
        r"Pin\s+count|Pins?|Flash\s+memory\s+size|Memory\s+size|Flash\s+size|RAM\s+size|"
        r"Package(?:\s+type)?|Temperature\s+range|Temp\.?\s+grade|Grade|Options?|Packing|Reel|Speed|Voltage)$",
        re.IGNORECASE,
    )
    kv_re = re.compile(r"^([A-Za-z0-9_˽]{1,10})\s*=\s*(.+)$")

    slots: list[dict[str, Any]] = []
    cur_slot: dict[str, Any] | None = None

    for ln in lines:
        if slot_heading_re.match(ln):
            cur_slot = {"name": ln, "codes": {}}
            slots.append(cur_slot)
            continue
        m_kv = kv_re.match(ln)
        if m_kv and cur_slot is not None:
            raw_code = m_kv.group(1).strip()
            meaning = m_kv.group(2).strip()
            # Clean placeholder spaces like "˽TR" -> "TR", "˽˽˽" -> ""
            clean_code = raw_code.replace("˽", "").strip()
            if raw_code.lower() in ("other", "xxx", "xyy"):
                cur_slot["allow_optional_any"] = True
                continue
            cur_slot["codes"][clean_code.upper()] = meaning

    # Filter out empty slots
    slots = [s for s in slots if s["codes"] or s.get("allow_optional_any")]
    if len(slots) < 3:
        return None

    return {
        "page": scheme_page_idx + 1,
        "slots": slots,
    }


def decode_opn_against_scheme(
    opn: str,
    scheme: dict[str, Any],
) -> dict[str, Any]:
    """Decode an OPN string greedily across ordered slots of a parsed parametric ordering scheme.

    Returns dict with keys: `matched` (bool), `decoded` (dict slot_name -> {code, meaning}),
    `pin_count` (int|None), `package_hint` (str), `error` (str).
    """
    target = normalize_dashes(opn).strip().upper()
    slots = scheme.get("slots") or []
    pos = 0
    decoded: dict[str, dict[str, str]] = {}
    decoded_pin_count: int | None = None
    decoded_pkg_hint = ""

    for slot in slots:
        sname = slot["name"]
        codes: dict[str, str] = slot.get("codes") or {}
        is_optional = bool(slot.get("allow_optional_any")) or ("" in codes) or ("option" in sname.lower()) or ("packing" in sname.lower())

        if pos >= len(target):
            if is_optional:
                continue
            return {
                "matched": False,
                "decoded": decoded,
                "pin_count": decoded_pin_count,
                "package_hint": decoded_pkg_hint,
                "error": f"OPN '{opn}' ended before required slot '{sname}' (allowed: {sorted(c for c in codes if c)})",
            }

        # Try longest matching code first
        matched_code: str | None = None
        for code in sorted((c for c in codes if c), key=len, reverse=True):
            if target.startswith(code, pos):
                matched_code = code
                break

        if matched_code is not None:
            meaning = codes[matched_code]
            decoded[sname] = {"code": matched_code, "meaning": meaning}
            pos += len(matched_code)
            if "pin" in sname.lower():
                m_p = re.search(r"\b(\d{1,3})\b", meaning)
                if m_p:
                    decoded_pin_count = int(m_p.group(1))
            if "package" in sname.lower():
                decoded_pkg_hint = meaning
        elif is_optional:
            # Consume optional trailing packing/custom suffix if slot allows arbitrary suffix
            rem = target[pos:]
            if rem and slot.get("allow_optional_any") and len(rem) <= 4:
                decoded[sname] = {"code": rem, "meaning": "optional packing/custom suffix"}
                pos = len(target)
        else:
            rem_char = target[pos:pos + 3]
            return {
                "matched": False,
                "decoded": decoded,
                "pin_count": decoded_pin_count,
                "package_hint": decoded_pkg_hint,
                "error": f"OPN '{opn}' has invalid code starting at '{rem_char}' for slot '{sname}' (PDF p.{scheme['page']} allows {sorted(c for c in codes if c)})",
            }

    if pos < len(target):
        rem = target[pos:]
        # Allow standard tape-and-reel trailing suffix TR / T / R if remaining <= 3 chars
        if rem not in ("TR", "T", "R", "T3G", "R2G"):
            return {
                "matched": False,
                "decoded": decoded,
                "pin_count": decoded_pin_count,
                "package_hint": decoded_pkg_hint,
                "error": f"OPN '{opn}' has unrecognized trailing characters '{rem}' after parametric scheme (PDF p.{scheme['page']})",
            }

    return {
        "matched": True,
        "decoded": decoded,
        "pin_count": decoded_pin_count,
        "package_hint": decoded_pkg_hint,
        "error": "",
    }


def verify_opn_and_package_in_doc(
    doc: fitz.Document,
    opn: str,
    package_name: str,
    pin_count: int | None,
) -> tuple[list[str], list[str]]:
    """Verify full OPN and package family/pin-count authenticity across the PDF.

    Supports both verbatim OPN tables (TI/ADI/Onsemi/Espressif) and parametric OPN encoding
    schemes (ST STM32, GD32, NXP). Returns (errors, unverified_notes).
    """
    errors: list[str] = []
    unverified: list[str] = []

    full_texts = [normalize_dashes(doc[i].get_text("text")) for i in range(len(doc))]
    full_joined = "\n".join(full_texts)
    full_upper = full_joined.upper()

    opn_clean = normalize_dashes(str(opn or "")).strip()
    if opn_clean and "NEED_CONTEXT" not in opn_clean.upper():
        opn_pat = re.compile(rf"(?<![A-Z0-9]){re.escape(opn_clean.upper())}(?![A-Z0-9])")
        opn_pages = [i + 1 for i, t in enumerate(full_texts) if opn_pat.search(t.upper())]
        if not opn_pages:
            # First attempt parametric OPN encoding table decoding (V1.4.0 P1)
            scheme = parse_parametric_opn_scheme(doc)
            if scheme is not None:
                dec = decode_opn_against_scheme(opn_clean, scheme)
                if dec["matched"]:
                    # Cross-check decoded pin_count and package type against JSON package metadata!
                    if dec["pin_count"] is not None and pin_count is not None and dec["pin_count"] != pin_count:
                        errors.append(
                            f"[L3:document] Parametric OPN '{opn_clean}' decodes to {dec['pin_count']} pins "
                            f"(PDF p.{scheme['page']}), contradicting package.pin_count={pin_count}."
                        )
                    if dec["package_hint"] and package_name:
                        # Compare core package stem (e.g. "SO˽N" -> "SO", "LQFP" -> "LQFP", "TSSOP" -> "TSSOP")
                        hint_stem = re.sub(r"[˽_\s-].*$", "", dec["package_hint"]).upper()
                        if len(hint_stem) >= 2 and hint_stem not in package_name.upper():
                            errors.append(
                                f"[L3:document] Parametric OPN '{opn_clean}' decodes to package '{dec['package_hint']}' "
                                f"(PDF p.{scheme['page']}), contradicting package.name='{package_name}'."
                            )
                else:
                    errors.append(f"[L3:document] {dec['error']}.")
            else:
                # Fallback heuristic if ordering scheme exists in unstructured format
                has_ordering_scheme = bool(
                    re.search(r"(?:ordering\s+information\s+scheme|order(?:ing)?\s+code|example\s+.*device\s+family)", full_joined, re.IGNORECASE)
                )
                m_fam_pfx = re.match(r"^([A-Z]{2,8}\d{2,5})", opn_clean.upper())
                fam_pfx_in_doc = bool(m_fam_pfx and m_fam_pfx.group(1) in full_upper)
                if has_ordering_scheme and fam_pfx_in_doc:
                    unverified.append(
                        f"OPN '{opn_clean}' is not listed verbatim (datasheet uses a parametric ordering scheme); verify suffix code visually."
                    )
                else:
                    errors.append(
                        f"[L3:document] Full OPN '{opn_clean}' was not found anywhere in the datasheet PDF (possible fabricated or wrong-package part number)."
                    )
        else:
            # If pin_count is specified and OPN appears on an ordering/package page, cross-check pin count token on same row if present
            if pin_count is not None:
                for pno in opn_pages:
                    vrows = extract_visual_rows(doc[pno - 1])
                    for vr in vrows:
                        if opn_pat.search(normalize_dashes(vr.text).upper()):
                            # TI Package Addendum format: "SOT-23-THIN (DDC) | 6" or "WQFN (RGH) | 16"
                            m_pipe = re.search(r"\|\s*(\d{1,3})\b", vr.text)
                            if m_pipe:
                                pdf_pins = int(m_pipe.group(1))
                                if pdf_pins != pin_count:
                                    errors.append(
                                        f"[L3:document] OPN '{opn_clean}' on PDF p.{pno} specifies {pdf_pins} pins, contradicting package.pin_count={pin_count}."
                                    )
                            # ADI Ordering Guide format: "16-Lead TSSOP"
                            m_lead = re.search(r"\b(\d{1,3})-Lead\b", vr.text, re.IGNORECASE)
                            if m_lead:
                                pdf_pins = int(m_lead.group(1))
                                if pdf_pins != pin_count:
                                    errors.append(
                                        f"[L3:document] OPN '{opn_clean}' on PDF p.{pno} specifies {pdf_pins}-Lead, contradicting package.pin_count={pin_count}."
                                    )

    pkg_clean = normalize_dashes(str(package_name or "")).strip()
    if pkg_clean:
        # Check any standard IC package family named in package.name (e.g. QFN, WQFN, TSSOP, SOT-23)
        pkg_families = STD_PACKAGE_FAMILY_RE.findall(pkg_clean)
        for fam in pkg_families:
            fam_norm = re.sub(r"[- ]", "", fam.upper())
            # Match either exact token or hyphen-stripped (SOT-23 / SOT23)
            if fam.upper() not in full_upper and fam_norm not in re.sub(r"[- ]", "", full_upper):
                errors.append(
                    f"[L3:document] Package family '{fam}' from package.name='{pkg_clean}' does not appear anywhere in the datasheet PDF."
                )
        # Check explicit pin count attached to package name (e.g. "QFN48", "QFN-48", "LQFP-48", "SOT-23-6")
        m_pkg_pins = re.search(r"(?:QFN|WSON|TSSOP|SOIC|LQFP|BGA|DIP|DFN|SOP|SOT-?23)[- ]?(\d{1,3})\b", pkg_clean, re.IGNORECASE)
        if m_pkg_pins:
            claimed_p = int(m_pkg_pins.group(1))
            if pin_count is not None and claimed_p != pin_count:
                errors.append(
                    f"[L3:document] package.name '{pkg_clean}' implies {claimed_p} pins, contradicting package.pin_count={pin_count}."
                )
            # Check if that pin count appears near package info in PDF (singular or plural leads/pins, or package code like TSSOP28)
            if not re.search(
                rf"(?:\b{claimed_p}[- ]?(?:pins?|leads?|terminals?)\b|\|\s*{claimed_p}\b|-{claimed_p}\b|\({claimed_p}\)|"
                rf"(?:TSSOP|SOIC|QFN|HVQFN|WSON|LQFP|SOP|DIP|DFN|SSOP|MSOP|VSSOP|BGA)-?{claimed_p}\b)",
                full_joined,
                re.IGNORECASE,
            ):
                errors.append(
                    f"[L3:document] Package '{pkg_clean}' ({claimed_p}-pin) has no supporting {claimed_p}-pin package reference in the datasheet PDF."
                )

    return errors, unverified


def verify_source_ref_in_doc(
    doc: fitz.Document,
    page_num: int,
    source_str: str,
    explicit_table: str = "",
) -> tuple[bool, str]:
    """Verify cited Table/Figure/Section identifier genuinely exists on page_num (or preceding continuation pages).

    Returns (ok, error_message).
    """
    combined = f"{source_str} {explicit_table}".strip()
    if not combined:
        return True, ""

    page_count = len(doc)
    if not (1 <= page_num <= page_count):
        return False, f"cited page {page_num} out of range (1..{page_count})"

    def _page_norm(p: int) -> str:
        return normalize_dashes(doc[p - 1].get_text("text"))

    cur_text = _page_norm(page_num)
    # Continuation window: multi-page tables (e.g. AD7799 Table 1 on p.3-5, FDC2214 Table 5-1 on p.4-5)
    window_pages = [p for p in range(max(1, page_num - 2), page_num + 1)]
    window_text = "\n".join(_page_norm(p) for p in window_pages)

    # Check every explicit Table citation (e.g. "Table 99-88", "Table 4-1", "Table 2", "表 5-1")
    for m in re.finditer(r"(?:\bTable|表)\s*([A-Za-z0-9]+(?:[-.][A-Za-z0-9]+)*)\b", combined, re.IGNORECASE):
        tid = m.group(1)
        pat = re.compile(rf"(?:\bTable|表)\s*{re.escape(tid)}(?![A-Za-z0-9-]|\.\d)", re.IGNORECASE)
        if not pat.search(window_text):
            return False, f"cited 'Table {tid}' not found on PDF p.{page_num} (or preceding continuation pages)"

    # Check explicit Figure citation
    for m in re.finditer(r"(?:\bFig(?:ure)?\.?|图)\s*([A-Za-z0-9]+(?:[-.][A-Za-z0-9]+)*)\b", combined, re.IGNORECASE):
        fid = m.group(1)
        pat = re.compile(rf"(?:\bFig(?:ure)?\.?|图)\s*{re.escape(fid)}(?![A-Za-z0-9-]|\.\d)", re.IGNORECASE)
        if not pat.search(window_text):
            return False, f"cited 'Figure {fid}' not found on PDF p.{page_num} (or preceding pages)"

    # Check explicit Section citation (e.g. "Section 5.1", "Section 7.6.26", "第 5.1 节")
    for m in re.finditer(r"(?:\bSection\s+|第\s*)(\d+(?:\.\d+)*)(?:\s*[章节])?\b", combined, re.IGNORECASE):
        sid = m.group(1)
        pat = re.compile(rf"(?:^|\n|\s){re.escape(sid)}\s+[A-Z\u4e00-\u9fff]", re.MULTILINE)
        if not pat.search(window_text):
            toc = doc.get_toc(simple=True)
            in_toc = any(t[1].strip().startswith(sid + " ") and abs(t[2] - page_num) <= 3 for t in toc)
            if not in_toc:
                return False, f"cited 'Section {sid}' not found on PDF p.{page_num}"

    return True, ""


# ---------------------------------------------------------------------------
# V1.3.0 General Semantic & Structural Verification Helpers
# ---------------------------------------------------------------------------

MONTH_NAME_MAP: dict[str, int] = {
    "jan": 1, "january": 1, "feb": 2, "february": 2, "mar": 3, "march": 3,
    "apr": 4, "april": 4, "may": 5, "jun": 6, "june": 6, "jul": 7, "july": 7,
    "aug": 8, "august": 8, "sep": 9, "sept": 9, "september": 9,
    "oct": 10, "october": 10, "nov": 11, "november": 11, "dec": 12, "december": 12,
}


def parse_year_month(date_str: str) -> tuple[int, int] | None:
    """Parse common datasheet date strings into (year, month)."""
    s = normalize_dashes(str(date_str or "")).strip()
    if not s:
        return None
    # ISO: 2026-03, 2026-03-15, 2026/03, 2026.03
    m = re.search(r"\b((?:19|20)\d{2})[-/.](\d{1,2})(?:[-/.]\d{1,2})?\b", s)
    if m:
        yr, mo = int(m.group(1)), int(m.group(2))
        if 1 <= mo <= 12:
            return yr, mo
    # Chinese: 2024年10月
    m = re.search(r"((?:19|20)\d{2})\s*年\s*(\d{1,2})\s*月", s)
    if m:
        yr, mo = int(m.group(1)), int(m.group(2))
        if 1 <= mo <= 12:
            return yr, mo
    # English month name + year: "MARCH 2026", "August, 2021", "Oct 2024", "May 15, 2016", "15-Mar-2026"
    m = re.search(
        r"\b(jan(?:uary)?|feb(?:ruary)?|mar(?:ch)?|apr(?:il)?|may|jun(?:e)?|jul(?:y)?|"
        r"aug(?:ust)?|sep(?:t|tember)?|oct(?:ober)?|nov(?:ember)?|dec(?:ember)?)\.?,?"
        r"(?:\s+\d{1,2},?)?\s+((?:19|20)\d{2})\b",
        s,
        re.IGNORECASE,
    )
    if m:
        mo = MONTH_NAME_MAP.get(m.group(1).lower())
        if mo:
            return int(m.group(2)), mo
    m = re.search(
        r"\b\d{1,2}[- ](jan(?:uary)?|feb(?:ruary)?|mar(?:ch)?|apr(?:il)?|may|jun(?:e)?|jul(?:y)?|"
        r"aug(?:ust)?|sep(?:t|tember)?|oct(?:ober)?|nov(?:ember)?|dec(?:ember)?)[- ]((?:19|20)\d{2})\b",
        s,
        re.IGNORECASE,
    )
    if m:
        mo = MONTH_NAME_MAP.get(m.group(1).lower())
        if mo:
            return int(m.group(2)), mo
    # MM/YYYY
    m = re.search(r"\b(\d{1,2})/((?:19|20)\d{2})\b", s)
    if m:
        mo, yr = int(m.group(1)), int(m.group(2))
        if 1 <= mo <= 12:
            return yr, mo
    return None


def _extract_rev_core(rev_str: str) -> str:
    """Normalize a revision label like 'Rev. C', 'Revision 2.1', 'Rev. 2 - 2', 'V1.0' -> 'C' / '2.1' / '2-2' / '1.0'."""
    s = normalize_dashes(str(rev_str or "")).strip()
    m = re.match(r"^(?:rev(?:ision)?|ver(?:sion)?|版本|v)\.?\s*[-:]?\s*v?([A-Za-z0-9]+(?:\s*[-.]\s*[A-Za-z0-9]+)*)$", s, re.IGNORECASE)
    if m:
        return re.sub(r"\s*-\s*", "-", m.group(1)).upper()
    return s.upper()


def verify_document_metadata_in_doc(
    doc: fitz.Document,
    doc_id: str,
    revision: str,
    release_date: str,
) -> tuple[list[str], list[str], list[str]]:
    """Verify document revision and release_date authenticity against PDF text & metadata.

    Returns (errors, warnings, unverified).
    """
    errors: list[str] = []
    warnings: list[str] = []
    unverified: list[str] = []

    page_count = len(doc)
    meta = doc.metadata or {}
    meta_blob = " ".join(str(meta.get(k) or "") for k in ("title", "author", "subject", "keywords"))

    # Scan front pages, last pages, and any revision history page
    scan_indices: set[int] = set(range(min(page_count, 4)))
    for idx in range(max(0, page_count - 3), page_count):
        scan_indices.add(idx)
    toc = doc.get_toc(simple=True)
    for _, title, pno in toc:
        if re.search(r"(?:revision\s+history|document\s+history|修订历史|版本历史|版本记录|更改记录)", title, re.IGNORECASE):
            if 1 <= pno <= page_count:
                scan_indices.add(pno - 1)
                if pno < page_count:
                    scan_indices.add(pno)
    # Also scan up to first 60 pages for revision history header if not in TOC
    if len(scan_indices) < 8:
        for idx in range(min(page_count, 60)):
            if idx in scan_indices:
                continue
            t = doc[idx].get_text("text")
            if re.search(r"(?:revision\s+history|修订历史|版本记录)", t, re.IGNORECASE):
                scan_indices.add(idx)

    scanned_texts = [normalize_dashes(doc[i].get_text("text")) for i in sorted(scan_indices)]
    front_text = normalize_dashes(doc[0].get_text("text")) if page_count > 0 else ""
    combined_text = meta_blob + "\n" + "\n".join(scanned_texts)

    # 1. Revision verification
    rev_clean = str(revision or "").strip()
    if rev_clean and not re.match(r"^(?:unknown|n/?a|tbd|\?+)$", rev_clean, re.IGNORECASE):
        core = _extract_rev_core(rev_clean)
        detected_revs: set[str] = set()
        # Explicit Rev / Revision / Version / V1.0 / Rev. 2 - 2 patterns (never cross em-dash into date!)
        for m in re.finditer(
            r"(?:\b(?:rev(?:ision)?|ver(?:sion)?)\.?\s*[-:]?\s*v?|版本\s*v?|\bDS\d+\s+Rev\s+)([A-Z](?![A-Za-z0-9])|[0-9]+(?:\.[0-9]+)*(?:\s*-\s*[0-9]{1,2}(?!\s+[A-Za-z]{3,}))?)\b",
            combined_text,
            re.IGNORECASE,
        ):
            raw_r = re.sub(r"\s*-\s*", "-", m.group(1)).upper()
            detected_revs.add(raw_r)
            if "-" in raw_r:
                detected_revs.add(raw_r.split("-", 1)[0])
        # V1.2 / V2.0 standalone markers in front page or metadata
        for m in re.finditer(r"(?<![A-Za-z0-9])V(\d+\.\d+(?:\.\d+)?)\b", meta_blob + "\n" + front_text):
            detected_revs.add(m.group(1).upper())
        # TI author tag: "[SLVSDG6,C]" or doc_id suffix on front page (e.g. SLVSDG6C -> Rev C)
        for m in re.finditer(r"\[[A-Z]{3,6}\d+\s*,\s*([A-Z0-9.]+)\s*\]", meta_blob):
            detected_revs.add(m.group(1).upper())
        for m in re.finditer(r"\b(?:SLV|SNO|SBO|SCE|SLL|SLO|SLU|SLA|SGL|SZA)[A-Z]{1,3}\d+([A-Z])\b", front_text):
            detected_revs.add(m.group(1).upper())
        # Revision History table rows ("Changes from Revision B ... to Revision C")
        for m in re.finditer(r"Revision\s+([A-Z0-9]+(?:\.[0-9]+)*)", combined_text, re.IGNORECASE):
            detected_revs.add(m.group(1).upper())
        # Check exact literal mention of core if numeric version like "1.2" with "V1.2"
        if detected_revs:
            # Also match 1.0 == 1.00 or 2 == 2.0 when both numeric
            def _rev_eq(a: str, b: str) -> bool:
                if a == b:
                    return True
                try:
                    return abs(float(a) - float(b)) < 1e-9
                except ValueError:
                    return False

            if not any(_rev_eq(core, r) for r in detected_revs):
                errors.append(
                    f"[L3:document] Claimed revision '{rev_clean}' (normalized '{core}') not found in PDF "
                    f"(detected PDF revision(s): {sorted(detected_revs)})."
                )
        else:
            unverified.append(f"Document revision '{rev_clean}' could not be confirmed from PDF text/metadata.")

    # 2. Release date verification
    date_clean = str(release_date or "").strip()
    if date_clean and not re.match(r"^(?:unknown|n/?a|tbd|\?+)$", date_clean, re.IGNORECASE):
        claimed_ym = parse_year_month(date_clean)
        if claimed_ym is not None:
            pdf_yms: set[tuple[int, int]] = set()
            for pat in (
                r"\b(?:jan(?:uary)?|feb(?:ruary)?|mar(?:ch)?|apr(?:il)?|may|jun(?:e)?|jul(?:y)?|"
                r"aug(?:ust)?|sep(?:t|tember)?|oct(?:ober)?|nov(?:ember)?|dec(?:ember)?)\.?,?(?:\s+\d{1,2},?)?\s+(?:19|20)\d{2}\b",
                r"\b\d{1,2}[- ](?:jan(?:uary)?|feb(?:ruary)?|mar(?:ch)?|apr(?:il)?|may|jun(?:e)?|jul(?:y)?|"
                r"aug(?:ust)?|sep(?:t|tember)?|oct(?:ober)?|nov(?:ember)?|dec(?:ember)?)[- ](?:19|20)\d{2}\b",
                r"\b(?:19|20)\d{2}[-/.](?:0?[1-9]|1[0-2])(?:[-/.](?:0?[1-9]|[12]\d|3[01]))?\b",
                r"(?:19|20)\d{2}\s*年\s*\d{1,2}\s*月",
                r"\b(?:0?[1-9]|1[0-2])/(?:19|20)\d{2}\b",
            ):
                for m in re.finditer(pat, combined_text, re.IGNORECASE):
                    ym = parse_year_month(m.group(0))
                    if ym:
                        pdf_yms.add(ym)
            # ADI rev history format: "7/13—Rev. A to Rev. B"
            for m in re.finditer(r"(?:^|\n)\s*(\d{1,2})/(\d{2})\s*[—–\-]\s*Rev", combined_text, re.IGNORECASE):
                mo, yr = int(m.group(1)), int(m.group(2))
                if 1 <= mo <= 12:
                    full_yr = 2000 + yr if yr < 70 else 1900 + yr
                    pdf_yms.add((full_yr, mo))
            # Fallback to PDF metadata dates only if text yielded no dates
            if not pdf_yms:
                for mk in ("modDate", "creationDate"):
                    m_dt = re.match(r"D:(\d{4})(\d{2})", str(meta.get(mk) or ""))
                    if m_dt:
                        pdf_yms.add((int(m_dt.group(1)), int(m_dt.group(2))))

            if pdf_yms:
                if claimed_ym not in pdf_yms:
                    formatted = sorted({f"{y:04d}-{m:02d}" for y, m in pdf_yms})
                    errors.append(
                        f"[L3:document] Claimed release_date '{date_clean}' ({claimed_ym[0]:04d}-{claimed_ym[1]:02d}) "
                        f"not found in PDF (detected PDF date(s): {formatted[:8]})."
                    )
            else:
                unverified.append(f"Document release_date '{date_clean}' could not be confirmed from PDF.")

    return errors, warnings, unverified


def verify_i2c_address_in_doc(
    doc: fitz.Document,
    addr_7bit: int,
    addr_config: list[dict[str, Any]] | None = None,
) -> tuple[str, str]:
    """Verify claimed 7-bit I2C address (and optional strap config) against I2C/ADDR contexts in the PDF.

    Returns (status: 'PASS'|'FAIL'|'UNVERIFIED', detail).
    """
    i2c_ctx_re = re.compile(
        r"(?:i2c|i²c|smbus|slave\s+address|target\s+address|device\s+address|7-?bit\s+address|"
        r"\baddr\b\s*(?:pin|=|is)|从机地址|器件地址|设备地址|7\s*位地址)",
        re.IGNORECASE,
    )
    found_7bit: set[int] = set()
    found_8bit: set[int] = set()
    pages_with_i2c = 0

    for idx in range(len(doc)):
        raw = normalize_dashes(doc[idx].get_text("text"))
        if not i2c_ctx_re.search(raw):
            continue
        pages_with_i2c += 1
        lines = raw.splitlines()
        for li, line in enumerate(lines):
            # Look at 3-line window around any line mentioning address/ADDR/I2C/slave/target
            if not re.search(r"(?:address|addr|i2c|i²c|smbus|slave|target|从机|器件地址|地址)", line, re.IGNORECASE):
                continue
            win = " ".join(lines[max(0, li - 1): min(len(lines), li + 3)])
            # Exclude register address lines ("Address 0x18, STATUS" or "Register 0x1A")
            if re.search(r"(?:register\s+list|field\s+descriptions|table\s+\d+-\d+\.\s+address\s+0x|offset\s*=)", win, re.IGNORECASE):
                continue
            if not re.search(r"(?:i2c|i²c|smbus|slave|target|7-?bit|8-?bit|\baddr\b\s*(?:=|pin|is|low|high|l\b|h\b|gnd|vdd)|从机地址|器件地址)", win, re.IGNORECASE):
                continue

            # Hex 7-bit or 8-bit addresses in I2C context
            for m in re.finditer(r"(?<![0-9a-fA-F])(?:0x([0-9a-fA-F]{2})|([0-9a-fA-F]{2})h\b)", win):
                hex_str = m.group(1) or m.group(2)
                val = int(hex_str, 16)
                local = win[max(0, m.start() - 35): min(len(win), m.end() + 35)].lower()
                if re.search(r"(?:8-?bit|write\s+addr|read\s+addr|8\s*位)", local) and not re.search(r"(?:7-?bit|7\s*位)", local):
                    found_8bit.add(val)
                    found_7bit.add(val >> 1)
                elif 0x08 <= val <= 0x77:
                    found_7bit.add(val)
                elif 0x10 <= val <= 0xEE:
                    found_8bit.add(val)

            # 7-bit binary addresses (e.g., 0b0101010, b0101010, 1010100b, 0101010x)
            for m in re.finditer(r"(?<![01a-zA-Z])(?:0b|b)?([01]{7})(?:[xX]|R/W|b)?(?![01a-zA-Z])", win):
                val = int(m.group(1), 2)
                if 0x08 <= val <= 0x77:
                    found_7bit.add(val)

    if not found_7bit:
        if pages_with_i2c == 0:
            return "FAIL", f"Claimed I2C 7-bit address 0x{addr_7bit:02X}, but no I2C/SMBus interface references found in PDF."
        return "UNVERIFIED", f"Could not parse explicit I2C address values from PDF to confirm 0x{addr_7bit:02X}; verify visually."

    if addr_7bit in found_7bit:
        # Also verify any additional addresses listed in addr_config
        if addr_config:
            bad_cfg: list[str] = []
            for item in addr_config:
                if not isinstance(item, dict) or item.get("addr_7bit") is None:
                    continue
                try:
                    ca = int(str(item["addr_7bit"]).strip(), 0)
                except ValueError:
                    continue
                if ca not in found_7bit:
                    bad_cfg.append(f"0x{ca:02X}")
            if bad_cfg:
                return "FAIL", f"I2C config address(es) {bad_cfg} not found in PDF I2C address set {[f'0x{a:02X}' for a in sorted(found_7bit)]}."
        return "PASS", f"I2C 7-bit address 0x{addr_7bit:02X} confirmed in PDF (detected: {[f'0x{a:02X}' for a in sorted(found_7bit)]})."

    # Helpful diagnostic if 8-bit address was mistakenly given as 7-bit
    if (addr_7bit >> 1) in found_7bit and addr_7bit > 0x10:
        return "FAIL", (
            f"Claimed I2C 7-bit address 0x{addr_7bit:02X} contradicts PDF 7-bit address(es) "
            f"{[f'0x{a:02X}' for a in sorted(found_7bit)]} (looks like an 8-bit shifted address for 0x{addr_7bit >> 1:02X})."
        )
    return "FAIL", (
        f"Claimed I2C 7-bit address 0x{addr_7bit:02X} contradicts PDF I2C address(es) "
        f"{[f'0x{a:02X}' for a in sorted(found_7bit)]}."
    )


def discover_doc_sibling_devices(doc: fitz.Document) -> list[str]:
    """Discover distinct sibling device base numbers in a multi-device datasheet (e.g. FDC2112/FDC2114/FDC2212/FDC2214 or AD7798/AD7799)."""
    candidates: dict[str, int] = {}
    scan_pages = list(range(min(len(doc), 6)))
    # Also scan pages with 'Device Comparison' or 'Ordering'
    for idx in range(len(doc)):
        if idx in scan_pages:
            continue
        t = doc[idx].get_text("text")
        if re.search(r"(?:device\s+comparison|ordering\s+(?:guide|information)|型号对比|选型表|订购信息)", t, re.IGNORECASE):
            scan_pages.append(idx)
            if len(scan_pages) >= 12:
                break

    # Match semiconductor device base tokens: 2-6 uppercase letters + 2-5 digits + optional 0-2 letters
    dev_re = re.compile(r"\b([A-Z]{2,6}\d{2,5}[A-Z]{0,2})\b")
    ignore_prefixes = {"ISO", "IEC", "ESD", "HBM", "CDM", "JEDEC", "QFN", "WQFN", "LQFP", "TSSOP", "SOIC", "SOT", "MSOP", "VSON", "WSON", "BGA", "DFN", "SLVS", "SNOS", "SBOS", "SCES", "SLUS", "SLAS", "REV", "FIG", "TAB", "PAGE", "MIN", "MAX", "TYP", "VDD", "GND", "CLK", "SDA", "SCL", "SPI", "UART", "GPIO", "ADC", "DAC", "PWM", "DMA", "TIM", "USB", "CAN"}

    for idx in scan_pages:
        t = normalize_dashes(doc[idx].get_text("text"))
        # Look for slash/comma-separated sibling device lists (strongest signal of multi-device datasheet)
        for m in re.finditer(r"\b([A-Z]{2,6}\d{2,5})(?:\s*[/,]\s*([A-Z]{2,6}\d{2,5}))+", t):
            for tok in re.findall(r"[A-Z]{2,6}\d{2,5}", m.group(0)):
                pfx = re.match(r"^[A-Z]+", tok).group(0)
                if pfx not in ignore_prefixes:
                    candidates[tok] = candidates.get(tok, 0) + 3
        for m in dev_re.finditer(t):
            tok = m.group(1)
            pfx = re.match(r"^[A-Z]+", tok).group(0)
            if pfx in ignore_prefixes:
                continue
            # Only collect base part numbers (digits at end or short family suffix)
            m_base = re.match(r"^([A-Z]{2,6}\d{2,5})", tok)
            if m_base:
                base = m_base.group(1)
                candidates[base] = candidates.get(base, 0) + 1

    # Keep tokens that share a common alphabetic prefix with at least 1 other sibling device
    by_prefix: dict[str, list[str]] = {}
    for dev, cnt in candidates.items():
        if cnt < 2:
            continue
        pfx = re.match(r"^[A-Z]+", dev).group(0)
        by_prefix.setdefault(pfx, []).append(dev)

    siblings: list[str] = []
    for pfx, devs in by_prefix.items():
        if len(devs) >= 2:
            siblings.extend(sorted(set(devs), key=len, reverse=True))
    return siblings


def resolve_active_device(opn: str, part_family: str, siblings: list[str]) -> str:
    """Resolve the active device base name (from siblings) corresponding to OPN or part_family."""
    for src in (opn, part_family):
        clean = re.sub(r"[^A-Z0-9]", "", str(src or "").upper())
        if not clean:
            continue
        for sib in sorted(siblings, key=len, reverse=True):
            if clean.startswith(sib.upper()):
                return sib.upper()
    return ""


def check_sibling_scope_conflict(text: str, active_device: str, siblings: list[str]) -> str | None:
    """Return a conflict message if text explicitly scopes a feature/row/register to sibling device(s) excluding active_device."""
    if not active_device or len(siblings) < 2 or not text:
        return None
    norm = normalize_dashes(text).upper()
    sib_set = {s.upper() for s in siblings}
    # Check explicit "(DEV1, DEV2 only)" or "(DEV1 / DEV2 only)" or "DEV1:" scoping patterns
    for m in re.finditer(r"\(([^()]{3,80}?)\s+ONLY\)", norm):
        mentioned = {s for s in sib_set if re.search(rf"(?<![A-Z0-9]){re.escape(s)}(?![A-Z0-9])", m.group(1))}
        if mentioned and active_device not in mentioned:
            return f"PDF explicitly restricts this item to {sorted(mentioned)} only, excluding active device '{active_device}'"
    # Check prefix scoping like "AD7799: fADC < 242 Hz" or "FDC2214 only:"
    m_colon = re.match(r"^\s*([A-Z0-9,/ ]{3,50})\s*:", norm)
    if m_colon:
        mentioned = {s for s in sib_set if re.search(rf"(?<![A-Z0-9]){re.escape(s)}(?![A-Z0-9])", m_colon.group(1))}
        if mentioned and active_device not in mentioned:
            return f"PDF row is scoped to {sorted(mentioned)}, excluding active device '{active_device}'"
    return None


def _reg_name_variants(reg_name: str) -> list[str]:
    clean = normalize_dashes(reg_name).strip()
    if not clean:
        return []
    variants = [clean, clean.replace("_", "-"), clean.replace("_", " ")]
    # Also strip trailing '_REG' or ' REGISTER' if user included it
    stripped = re.sub(r"(?:[_\s-]+REG(?:ISTER)?)$", "", clean, flags=re.IGNORECASE).strip()
    if stripped and stripped not in variants:
        variants.extend([stripped, stripped.replace("_", "-"), stripped.replace("_", " ")])
    return list(dict.fromkeys(v for v in variants if v))


def _extract_addrs_from_snippet(snippet: str) -> set[int]:
    """Extract register address integers from a tight register header or table-row snippet."""
    found: set[int] = set()
    s = normalize_dashes(snippet)
    # 1. Explicit hex address/offset ("Address 0x18", "Offset = 18h", "偏移地址: 0x04", "0x1A")
    # Exclude reset values ("Reset = 0x2801", "Power-On/Reset = 0x80")!
    s_no_rst = re.sub(
        r"(?:power-?on/?)?(?:reset|default|复位值?)\s*(?:value)?\s*[:=]?\s*(?:0x[0-9a-fA-FxX_]+|[0-9a-fA-F]+h\b)(?:\s*\([^)]*\))?(?:\s*/\s*0x[0-9a-fA-FxX_]+(?:\s*\([^)]*\))?)*",
        " ",
        s,
        flags=re.IGNORECASE,
    )
    for m in re.finditer(r"(?<![0-9a-fA-F])0x([0-9a-fA-F]{1,8})(?![0-9a-fA-F])", s_no_rst):
        found.add(int(m.group(1), 16))
    for m in re.finditer(r"(?<![0-9a-fA-F])([0-9a-fA-F]{1,4})h(?![a-zA-Z0-9])", s_no_rst):
        found.add(int(m.group(1), 16))
    # 2. ADI RS2, RS1, RS0 = b2, b1, b0
    for m in re.finditer(r"rs2\s*,\s*rs1\s*,\s*rs0\s*=\s*([01])\s*,\s*([01])\s*,\s*([01])\b", s_no_rst, re.IGNORECASE):
        found.add((int(m.group(1)) << 2) | (int(m.group(2)) << 1) | int(m.group(3)))
    # 3. Binary bit-select triplet at start of table row: "0 0 1 Mode register"
    m_tri = re.match(r"^\s*([01])\s+([01])\s+([01])\s+[A-Za-z]", s_no_rst)
    if m_tri:
        found.add((int(m_tri.group(1)) << 2) | (int(m_tri.group(2)) << 1) | int(m_tri.group(3)))
    # 4. Explicit binary address: "Address = 0b001" or "0b0010"
    for m in re.finditer(r"(?:addr(?:ess)?|offset|偏移)\s*[:=]?\s*(?:0b|b)([01]{2,8})\b", s_no_rst, re.IGNORECASE):
        found.add(int(m.group(1), 2))
    return found


def verify_register_binding_on_page(
    doc: fitz.Document,
    page_num: int,
    reg_name: str,
    claimed_addr: int,
    claimed_dir: str = "",
) -> dict[str, Any]:
    """Verify register address & direction are strictly bound to reg_name (heading slice or same-row summary table).

    Never matches an address belonging to a different register on the same page!
    Returns dict: {status: 'PASS'|'FAIL'|'UNVERIFIED', bound_addrs: list[int], bound_dir: str, detail: str}.
    """
    page_count = len(doc)
    variants = _reg_name_variants(reg_name)
    if not variants or not (1 <= page_num <= page_count):
        return {"status": "UNVERIFIED", "bound_addrs": [], "bound_dir": "", "detail": "missing register name or page"}

    name_alts = "|".join(re.escape(v) for v in variants)
    name_pat = re.compile(rf"(?<![A-Za-z0-9_])(?:{name_alts})(?![A-Za-z0-9_])", re.IGNORECASE)

    # Pages to inspect for bound heading/row: primary page_num, and page_num - 1 ONLY when a heading
    # or summary table binds reg_name directly to an address (e.g. FDC2214 STATUS heading p.31 -> table p.32,
    # or AD7799 Table 10 on p.13 -> MODE on p.14).
    candidate_pages = [page_num]
    if page_num > 1:
        candidate_pages.append(page_num - 1)

    primary_bound_addrs: set[int] = set()
    secondary_bound_addrs: set[int] = set()
    bound_dir = ""
    evidence_snippets: list[str] = []

    for pi, pno in enumerate(candidate_pages):
        vrows = extract_visual_rows(doc[pno - 1])
        is_primary = (pi == 0)
        for ri, vr in enumerate(vrows):
            rtxt = normalize_dashes(vr.text).strip()
            if not name_pat.search(rtxt):
                continue

            # Case A: Same visual row contains BOTH reg_name AND address
            # e.g. "7.6.26 Address 0x18, STATUS", "Table 7-36. Address 0x18, STATUS Field Descriptions",
            # "0 0 1 Mode register 16 bits", "0x04 CTRL1 RW 0x00", "STATUS Register (Offset = 18h)"
            is_table_or_hdr = (
                bool(re.search(r"(?:address|offset|register|table|表|寄存器|偏移|0x[0-9a-f]+|[0-9a-f]+h\b)", rtxt, re.IGNORECASE))
                or bool(re.match(r"^[01]\s+[01]\s+[01]\s+", rtxt))
            )
            if is_table_or_hdr:
                # Guard against prose sentences mentioning another register ("see STATUS register, 0x18")
                is_prose_ref = bool(re.search(r"\b(?:see|refer\s+to|described\s+in|when\s+the|set\s+by|cleared\s+when)\b", rtxt, re.IGNORECASE)) and not bool(
                    re.match(r"^(?:\d+\.\d+|Table\s+|表\s*|[01]\s+[01]\s+[01]\s+|0x[0-9a-f]+\s+)", rtxt, re.IGNORECASE)
                )
                if not is_prose_ref:
                    row_addrs = _extract_addrs_from_snippet(rtxt)
                    # Also check the immediate next 1-2 lines if this row is a standalone register heading
                    # (e.g. ADI "MODE REGISTER\nRS2, RS1, RS0 = 0, 0, 1; Power-On/Reset = 0x000A"
                    #  or ST/GD32 "GPIO port mode register (GPIOx_MODER)\nAddress offset: 0x00")
                    is_standalone_heading = (
                        len(rtxt) < 95
                        and (
                            bool(re.search(rf"(?:{name_alts})\s+register\b", rtxt, re.IGNORECASE))
                            or bool(re.search(rf"\((?:{name_alts})\)", rtxt, re.IGNORECASE))
                            or bool(re.match(rf"^(?:\d+(?:\.\d+)*\s+)?(?:{name_alts})(?:\s+register|\s+寄存器|\s*$)", rtxt, re.IGNORECASE))
                            or bool(re.search(r"(?:寄存器|register)\s*$", rtxt, re.IGNORECASE))
                        )
                    )
                    if is_standalone_heading and not row_addrs:
                        next_lines: list[str] = []
                        for off in (1, 2):
                            if ri + off < len(vrows):
                                nt = normalize_dashes(vrows[ri + off].text).strip()
                                # Stop if we hit another register heading
                                if ALL_CAPS_SECTION_RE.match(nt) or re.match(r"^\d+\.\d+(?:\.\d+)*\s+[A-Z]", nt):
                                    break
                                next_lines.append(nt)
                        joined_hdr = rtxt + " " + " ".join(next_lines)
                        row_addrs = _extract_addrs_from_snippet(joined_hdr)
                        if row_addrs:
                            evidence_snippets.append(f"p.{pno}: {joined_hdr[:120]}")
                            # Also extract register-level direction from immediate prose right below heading
                            prose_lines = [normalize_dashes(vrows[k].text).strip() for k in range(ri + 1, min(len(vrows), ri + 6))]
                            prose_blob = " ".join(prose_lines).lower()
                            if not bound_dir:
                                if re.search(r"(?:read-only\s+register|read\s+only\s+register|只读寄存器|只读)", prose_blob):
                                    bound_dir = "RO"
                                elif re.search(r"(?:write-only\s+register|write\s+only\s+register|只写寄存器|只写)", prose_blob):
                                    bound_dir = "WO"
                                elif re.search(r"(?:read/write\s+registers?|read\s+or\s+to\s+which\s+data\s+can\s+be\s+written|读写寄存器|读写)", prose_blob):
                                    bound_dir = "RW"
                    elif row_addrs:
                        evidence_snippets.append(f"p.{pno}: {rtxt[:120]}")
                        # Check same-row direction for shared-address RO/WO registers (e.g. AD7799 Table 10)
                        rl = rtxt.lower()
                        if "during a write" in rl or "write-only" in rl or "只写" in rl:
                            if not bound_dir:
                                bound_dir = "WO"
                        elif "during a read" in rl or "read-only" in rl or "只读" in rl:
                            if not bound_dir:
                                bound_dir = "RO"

                    if row_addrs:
                        if is_primary:
                            primary_bound_addrs.update(row_addrs)
                        else:
                            secondary_bound_addrs.update(row_addrs)

    # Primary page bindings take strict precedence over previous-page bindings
    effective_addrs = primary_bound_addrs if primary_bound_addrs else secondary_bound_addrs
    if not effective_addrs:
        return {
            "status": "UNVERIFIED",
            "bound_addrs": [],
            "bound_dir": bound_dir,
            "detail": f"Could not bind register '{reg_name}' to a specific address on PDF p.{page_num}; verify visually.",
        }

    if claimed_addr in effective_addrs:
        # Also verify direction if both PDF and JSON declare one
        if bound_dir and claimed_dir and bound_dir != claimed_dir:
            return {
                "status": "FAIL",
                "bound_addrs": sorted(effective_addrs),
                "bound_dir": bound_dir,
                "detail": f"Register '{reg_name}' direction '{claimed_dir}' contradicts PDF bound direction '{bound_dir}'.",
            }
        return {
            "status": "PASS",
            "bound_addrs": sorted(effective_addrs),
            "bound_dir": bound_dir,
            "detail": f"Bound '{reg_name}' -> 0x{claimed_addr:02X} ({'; '.join(evidence_snippets[:2])})",
        }

    actual_hex = [f"0x{a:02X}" for a in sorted(effective_addrs)]
    return {
        "status": "FAIL",
        "bound_addrs": sorted(effective_addrs),
        "bound_dir": bound_dir,
        "detail": (
            f"Register '{reg_name}' claims address 0x{claimed_addr:02X}, contradicting PDF bound address(es) "
            f"{actual_hex} ({'; '.join(evidence_snippets[:2])})."
        ),
    }


def extract_required_write_value(desc: str, bit_width: int = 1) -> int | None:
    """Extract an unconditional software mandatory write value from a PDF bitfield description (EN & ZH).

    Ignores conditional/functional descriptions like 'Set to 1 to enable...' or 'b0: ... b1: ...'.
    """
    if not desc:
        return None
    s = normalize_dashes(desc).strip()

    # Helper to parse binary/hex/decimal literal like "b1", "b00'0001", "0b01", "0x1", "1", "0"
    def _parse_lit(raw: str) -> int | None:
        tok = re.sub(r"[\s'’_]", "", raw).strip()
        if not tok:
            return None
        try:
            if tok.lower().startswith("0b"):
                val = int(tok[2:], 2)
            elif tok.lower().startswith("b") and re.match(r"^b[01]+$", tok, re.IGNORECASE):
                val = int(tok[1:], 2)
            elif tok.lower().startswith("0x"):
                val = int(tok, 16)
            elif tok.lower().endswith("b") and re.match(r"^[01]+b$", tok, re.IGNORECASE):
                val = int(tok[:-1], 2)
            elif re.match(r"^[01]+$", tok) and len(tok) == bit_width and bit_width > 1:
                val = int(tok, 2)
            else:
                val = int(tok, 0)
        except ValueError:
            return None
        if 0 <= val < (1 << max(1, bit_width)):
            return val
        return None

    # Pattern 1: Unconditional "Reserved ... Set to <val>" / "Set to <val>." (NOT followed by "to <verb>" / "for <mode>")
    for m in re.finditer(
        r"\bset\s+to\s+(?:a\s+)?(?:logic\s+)?(0x[0-9a-fA-F]+|0b[01'’_\s]+|b[01'’_\s]+|[01]+b|\d+)(?!\s+(?:to\s+[a-z]|for\s+(?:normal|active|sleep|enable|disable|continuous)))",
        s,
        re.IGNORECASE,
    ):
        # Reject conditional clauses like "When ... set to 1" or "if ... set to 1"
        prefix = s[max(0, m.start() - 35): m.start()].lower()
        if re.search(r"\b(?:when|if|unless|is|are|be)\s+(?:this\s+bit\s+is\s+)?$", prefix):
            continue
        # Only trust standalone "Set to X" when description is reserved/unconditional or sentence ends right after
        suffix = s[m.end(): min(len(s), m.end() + 25)].strip().lower()
        is_reserved_ctx = bool(re.search(r"\b(?:reserved|rsvd|always|must|for\s+correct\s+operation|for\s+proper\s+operation)\b", s, re.IGNORECASE))
        if is_reserved_ctx or suffix == "" or suffix.startswith(".") or suffix.startswith(";") or suffix.startswith("for correct") or suffix.startswith("for proper"):
            v = _parse_lit(m.group(1))
            if v is not None:
                return v

    # Pattern 2: Explicit mandatory verb ("must be set/written/programmed/kept/held to/with <val>", "always write <val>")
    for m in re.finditer(
        r"(?:\bmust\s+be\s+(?:set|written|programmed|kept|held)\s+(?:to|as|at|with)\s+(?:a\s+)?(?:logic\s+)?|"
        r"\balways\s+(?:write|set|program)\s+(?:to\s+)?(?:a\s+)?(?:logic\s+)?|"
        r"(?:必须|始终|应)(?:写|置|写入|设置为?|保持为?)\s*)"
        r"(0x[0-9a-fA-F]+|0b[01'’_\s]+|b[01'’_\s]+|[01]+b|\d+)",
        s,
        re.IGNORECASE,
    ):
        # Guard against "A 0 must be written to this bit so that the write occurs" (conditional functional instruction)
        suffix = s[m.end(): min(len(s), m.end() + 35)].lower()
        if re.search(r"\bso\s+that\s+the\s+write\b", suffix):
            continue
        v = _parse_lit(m.group(1))
        if v is not None:
            return v

    # Pattern 3: Chinese "保留，写0" / "保留位，必须写1"
    m_zh = re.search(r"(?:保留|预留)[^。；\n]{0,16}?(?:写|置|设为)\s*(0x[0-9a-fA-F]+|0b[01]+|[01]+)", s)
    if m_zh:
        v = _parse_lit(m_zh.group(1))
        if v is not None:
            return v

    return None


def has_read_clear_semantics(desc: str, access_str: str = "") -> bool:
    """Detect whether a PDF register bitfield has clear-on-read side-effect semantics (EN & ZH)."""
    acc = str(access_str or "").strip().upper()
    if acc in ("RC", "R/C", "R/WC", "COR", "R-C", "RC_W0", "RC_W1", "读清"):
        return True
    if not desc:
        return False
    s = normalize_dashes(desc)
    return bool(
        re.search(
            r"(?:clear(?:ed|s)?\s+(?:on|upon|by|when|after)\s+(?:a\s+|the\s+)?read|"
            r"reset(?:s)?\s+(?:on|upon|by|after)\s+(?:a\s+)?read|"
            r"since\s+the\s+last\s+read\s+of\b|"
            r"maintained\s+until\s+.{0,80}\bis\s+read|"
            r"latched\s+.{0,60}until\s+.{0,60}\bread\b|"
            r"read[\s-]+(?:to[\s-]+)?clear|"
            r"reading\s+(?:this|the)\s+(?:bit|field|register)\s+clears|"
            r"读清|读取清除|读后清零|读取后清零|读后清除|读取后自动清零)",
            s,
            re.IGNORECASE,
        )
    )


def _norm_cond_var(var: str) -> str:
    v = re.sub(r"[\s_]", "", normalize_dashes(var)).upper()
    aliases = {
        "TEMP": "TA",
        "TAMB": "TA",
        "TJUNC": "TJ",
        "VI": "VIN",
        "VO": "VOUT",
        "IO": "IOUT",
    }
    return aliases.get(v, v)


def extract_structured_conditions(text: str) -> list[dict[str, Any]]:
    """Parse structured test conditions like 'VIN = 12V, VOUT = 5V, L = 10uH, TA = -40 C to +125 C, fADC < 242 Hz'."""
    if not text:
        return []
    s = normalize_dashes(text)
    results: list[dict[str, Any]] = []

    # Pattern: VAR OP VAL1 [UNIT1] [(to|or) VAL2 [UNIT2]]
    cond_re = re.compile(
        r"(?<![A-Za-z0-9_])([A-Za-z][A-Za-z0-9_()/-]{0,14})\s*"
        r"(<=|>=|≤|≥|!=|≠|=|<|>)\s*"
        r"([+-]?\d+(?:\.\d+)?)\s*"
        r"(°C/W|°C|degC|C(?![A-Za-z])|[munpkMGµμ]?(?:V|A|Hz|s|F|H|W|Ω|ohm|SPS|bps)|%|dB|ppm|bits?)?"
        r"(?:\s*(to|or)\s*([+-]?\d+(?:\.\d+)?)\s*"
        r"(°C/W|°C|degC|C(?![A-Za-z])|[munpkMGµμ]?(?:V|A|Hz|s|F|H|W|Ω|ohm|SPS|bps)|%|dB|ppm|bits?)?)?",
        re.IGNORECASE,
    )
    op_map = {"≤": "<=", "≥": ">=", "≠": "!="}

    for m in cond_re.finditer(s):
        raw_var = m.group(1)
        # Skip noise words or footnote markers
        if raw_var.upper() in ("TABLE", "FIG", "FIGURE", "NOTE", "PIN", "BIT", "BITS", "MIN", "TYP", "MAX"):
            continue
        var = _norm_cond_var(raw_var)
        op = op_map.get(m.group(2), m.group(2))
        val1 = float(m.group(3))
        unit1 = (m.group(4) or "").strip()
        joiner = (m.group(5) or "").lower().strip()
        val2 = float(m.group(6)) if m.group(6) is not None else None
        unit2 = (m.group(7) or "").strip()
        if not unit1 and unit2:
            unit1 = unit2
        if not unit2 and unit1:
            unit2 = unit1
        results.append(
            {
                "raw": m.group(0).strip(),
                "var": var,
                "op": op,
                "val1": val1,
                "unit1": unit1,
                "joiner": joiner,  # "", "to", "or"
                "val2": val2,
                "unit2": unit2,
            }
        )
    return results


def extract_quantities_and_expressions(text: str) -> dict[str, list[dict[str, Any]]]:
    """Extract structured algebraic expressions (e.g. 'AVDD - 1.6 V'), numeric+unit quantities ('5 ns', '10%'),
    and explicit inequalities ('<', '<=', '>', '>=') from prose/footnote text."""
    s = normalize_dashes(text)
    exprs: list[dict[str, Any]] = []
    quantities: list[dict[str, Any]] = []
    inequalities: list[dict[str, Any]] = []

    # 1. Algebraic expressions: IDENT (+|-) NUM UNIT? (e.g. "AVDD - 1.6 V", "VDD + 0.3 V", "GND - 0.3V")
    expr_re = re.compile(
        r"(?<![A-Za-z0-9_])([A-Za-z][A-Za-z0-9_]{1,12})\s*([+-])\s*(\d+(?:\.\d+)?)\s*"
        r"(°C/W|°C|degC|[munpkMGµμ]?(?:V|A|Hz|s|F|H|W|Ω|ohm)|%)?(?![A-Za-z])",
        re.IGNORECASE,
    )
    expr_spans: list[tuple[int, int]] = []
    for m in expr_re.finditer(s):
        ident = m.group(1).upper()
        # Exclude hyphenated English words like "low-1" or "SOT-23" or "Table-1"
        if ident in ("SOT", "QFN", "WQFN", "TSSOP", "LQFP", "SOIC", "MSOP", "TABLE", "FIG", "FIGURE", "REV", "SECTION", "PIN", "BIT", "CH", "RU", "TO"):
            continue
        # Require either an electrical unit or an electrical rail/symbol identifier (AVDD/DVDD/VDD/VCC/VIN/VOUT/GND/VREF/VCOM/etc.)
        unit = (m.group(4) or "").strip()
        if not unit and not re.match(r"^(?:A?VDD|D?VDD|VCC|VSS|GND|VIN|VOUT|VREF|VBUS|VSW|VFB|VCOM|T[AJ])$", ident):
            continue
        exprs.append(
            {
                "raw": m.group(0).strip(),
                "ident": ident,
                "sign": m.group(2),
                "val": float(m.group(3)),
                "unit": unit,
            }
        )
        expr_spans.append((m.start(), m.end()))

    # 2. Numeric + Unit quantities: e.g. "5 ns", "1.6 V", "-40°C", "+105 C", "19.6 Hz", "10%", "18uH", "33pF", "40MHz"
    qty_re = re.compile(
        r"(?<![A-Za-z0-9_.])([+-]?\d+(?:\.\d+)?)\s*"
        r"(°C/W|°C|degC|C(?![A-Za-z0-9])|"
        r"(?:f|p|n|u|µ|μ|m|k|K|M|G)?(?:Vrms|Vpp|V|A|Hz|sec|s|F|H|W|Ω|ohm|ohms|SPS|bps|dBm|dB|ppm|mm|cm|mil)|%)(?![A-Za-z])"
    )
    for m in qty_re.finditer(s):
        # Skip if strictly inside an algebraic expression already captured (still keep for cross-match if helpful,
        # but don't mistake "- 1.6 V" in "AVDD - 1.6 V" as a negative quantity "-1.6 V")
        in_expr = any(es <= m.start() and m.end() <= ee for es, ee in expr_spans)
        if in_expr:
            continue
        val = float(m.group(1))
        unit = m.group(2).strip()
        quantities.append({"raw": m.group(0).strip(), "val": val, "unit": unit})

    # 3. Explicit symbolic inequalities: "<=", ">=", "<", ">" next to numbers or expressions
    for m in re.finditer(r"(<=|>=|≤|≥|<|>)\s*([A-Za-z0-9_.+-]+(?:\s*[+-]\s*\d+(?:\.\d+)?\s*[A-Za-z°µμΩ%]*)?)", s):
        op = {"≤": "<=", "≥": ">="}.get(m.group(1), m.group(1))
        inequalities.append({"op": op, "rhs": m.group(2).strip(), "raw": m.group(0).strip()})

    return {"expressions": exprs, "quantities": quantities, "inequalities": inequalities}


