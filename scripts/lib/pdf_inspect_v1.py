#!/usr/bin/env python3
"""Deterministic PDF datasheet inspector, extractor, and visual page renderer.

Uses PyMuPDF (fitz) for fast outline/search/layout-aware text extraction and
high-DPI PNG rendering, plus pdfplumber (when installed) for structured tables.
Also emits heuristic warnings for low-text/scanned pages and vector overlines
above short uppercase tokens (common active-low pin markers like /CS or nRST).
"""

from __future__ import annotations

import argparse
import hashlib
import json
import re
import sys
from pathlib import Path
from typing import Any

try:
    import fitz  # PyMuPDF
except ImportError as exc:  # pragma: no cover
    sys.stderr.write(
        "Error: PyMuPDF (fitz) is required. Install with: pip install pymupdf\n"
    )
    raise SystemExit(2) from exc

try:
    import pdfplumber
except ImportError:  # pragma: no cover
    pdfplumber = None

try:
    import pdf_layout
    import table_model
except ImportError:  # pragma: no cover
    sys.path.insert(0, str(Path(__file__).resolve().parent))
    import pdf_layout
    import table_model


DOC_ID_PATTERNS = [
    re.compile(r"\b((?:SLV|SNO|SBO|SCE|SLL|SLO|SLU|SLA|SGL|SZA)[A-Z]{1,3}\d+[A-Z]?)\b"),
    re.compile(r"\b(DS\d{4,6}|RM\d{4,6}|AN\d{4,6}|ES\d{4,6})\b"),
    re.compile(r"\b(Rev(?:ision)?\.?\s+(?:[A-Z](?=\b|\s)|[0-9]+(?:\.[0-9]+)*))\b", re.IGNORECASE),
    re.compile(r"\b(Document\s+(?:No\.?|Number|ID)[:\s]+[A-Z0-9._-]+)\b", re.IGNORECASE),
]

DATE_PATTERNS = [
    re.compile(
        r"\b(?:January|February|March|April|May|June|July|August|September|October|November|December|"
        r"Jan|Feb|Mar|Apr|Jun|Jul|Aug|Sep|Sept|Oct|Nov|Dec)\.?\s+\d{1,2},?\s+(?:19|20)\d{2}\b",
        re.IGNORECASE,
    ),
    re.compile(
        r"\b\d{1,2}[- ](?:January|February|March|April|May|June|July|August|September|October|November|December|"
        r"Jan|Feb|Mar|Apr|Jun|Jul|Aug|Sep|Sept|Oct|Nov|Dec)[- ](?:19|20)\d{2}\b",
        re.IGNORECASE,
    ),
    re.compile(
        r"\b(?:January|February|March|April|May|June|July|August|September|October|November|December|"
        r"Jan|Feb|Mar|Apr|Jun|Jul|Aug|Sep|Sept|Oct|Nov|Dec)\.?\s+(?:19|20)\d{2}\b",
        re.IGNORECASE,
    ),
    re.compile(r"\b(?:19|20)\d{2}[-/.](?:0[1-9]|1[0-2])(?:[-/.](?:0[1-9]|[12]\d|3[01]))?\b"),
    re.compile(r"\b(?:19|20)\d{2}\s*年\s*\d{1,2}\s*月(?:\s*\d{1,2}\s*日)?"),
]

# ADI-style revision history dates: "7/13—Rev. A to Rev. B" -> "2013-07"
REV_HISTORY_MONTH_YEAR_RE = re.compile(
    r"(?:^|\n)\s*(\d{1,2})/(\d{2})\s*[—–\-]\s*Rev(?:ision)?\.?\s*[A-Z0-9.]+",
    re.IGNORECASE,
)

ORDERING_HINT_RE = re.compile(
    r"(ordering\s+information|ordering\s+guide|device\s+comparison|package\s+information|"
    r"part\s+number|orderable|marking\s+information|订购信息|封装信息)",
    re.IGNORECASE,
)

HEADING_LINE_RE = re.compile(
    r"^(\d+(?:\.\d+){0,2})\s+([A-Z\u4e00-\u9fff][A-Za-z0-9\u4e00-\u9fff /&(),._-]{1,80})$"
)
ALL_CAPS_HEADING_RE = pdf_layout.ALL_CAPS_SECTION_RE


def parse_page_spec(spec: str, page_count: int) -> list[int]:
    """Parse 1-based page specification like '1,3-5,10' into sorted unique 1-based pages."""
    pages: set[int] = set()
    for chunk in spec.split(","):
        token = chunk.strip()
        if not token:
            continue
        if "-" in token:
            parts = token.split("-", 1)
            if len(parts) != 2 or not parts[0].strip().isdigit() or not parts[1].strip().isdigit():
                raise ValueError(f"Invalid page range: {token!r}")
            start, end = int(parts[0].strip()), int(parts[1].strip())
            if start > end:
                raise ValueError(f"Descending page range not allowed: {token!r}")
            for p in range(start, end + 1):
                if 1 <= p <= page_count:
                    pages.add(p)
                else:
                    raise ValueError(f"Page {p} out of range (1..{page_count})")
        else:
            if not token.isdigit():
                raise ValueError(f"Invalid page number: {token!r}")
            p = int(token)
            if 1 <= p <= page_count:
                pages.add(p)
            else:
                raise ValueError(f"Page {p} out of range (1..{page_count})")
    if not pages:
        raise ValueError("No valid pages specified.")
    return sorted(pages)


def parse_crop_spec(spec: str | None) -> tuple[float, float, float, float] | None:
    """Parse normalized crop box 'x0,y0,x1,y1' in [0.0, 1.0]."""
    if not spec:
        return None
    parts = [p.strip() for p in spec.split(",")]
    if len(parts) != 4:
        raise ValueError("Crop must have 4 comma-separated floats: x0,y0,x1,y1 (0..1)")
    vals = tuple(float(p) for p in parts)
    x0, y0, x1, y1 = vals
    if not (0.0 <= x0 < x1 <= 1.0 and 0.0 <= y0 < y1 <= 1.0):
        raise ValueError("Crop values must satisfy 0 <= x0 < x1 <= 1 and 0 <= y0 < y1 <= 1")
    return vals


def extract_toc(doc: fitz.Document, fallback_scan_limit: int = 80) -> dict[str, Any]:
    """Extract PDF bookmarks; fall back to numbered heading scan if bookmarks are absent."""
    raw_toc = doc.get_toc(simple=True)
    if raw_toc:
        entries = [
            {"level": level, "title": title.strip(), "page": page}
            for level, title, page in raw_toc
        ]
        return {"source": "bookmarks", "count": len(entries), "entries": entries}

    # Heuristic fallback for datasheets without PDF outline bookmarks
    entries = []
    scan_pages = min(len(doc), fallback_scan_limit)
    for idx in range(scan_pages):
        text = doc[idx].get_text("text")
        for line in text.splitlines():
            clean = " ".join(line.split())
            m = HEADING_LINE_RE.match(clean)
            if m:
                num, title = m.group(1), m.group(2)
                level = num.count(".") + 1
                entries.append({"level": level, "title": f"{num} {title}", "page": idx + 1})
            elif ALL_CAPS_HEADING_RE.match(clean):
                entries.append({"level": 1, "title": clean, "page": idx + 1})
    return {
        "source": "heuristic_headings",
        "scanned_pages": scan_pages,
        "count": len(entries),
        "entries": entries[:150],
    }


def detect_overline_hints(page: fitz.Page) -> list[dict[str, Any]]:
    """Delegate to pdf_layout's colinear-merged geometric overline detector."""
    return pdf_layout.detect_overline_hints(page)


def detect_page_warnings(page: fitz.Page, text: str, overline_hints: list[dict[str, Any]]) -> list[str]:
    warnings: list[str] = []
    stripped = text.strip()
    images = page.get_images(full=False)
    if len(stripped) < 40 and images:
        warnings.append(
            "Low extractable text with embedded image(s): likely scanned or diagram-only page; render to PNG for visual inspection."
        )
    elif len(stripped) < 20:
        warnings.append("Very little text extracted on this page; verify visually via render.")
    if overline_hints:
        sample = ", ".join(h["token"] for h in overline_hints[:8])
        warnings.append(
            f"Detected {len(overline_hints)} potential vector overline(s) above tokens ({sample}); render page to verify active-low polarity."
        )
    if re.search(r"\b(typical\s+characteristics|pin\s+configuration|ball\s+map|timing\s+diagram|package\s+outline|mechanical\s+data)\b", stripped, re.IGNORECASE):
        warnings.append(
            "Page appears to contain diagrams/pinout/timing/curves; cross-check visually with `render`."
        )
    return warnings


def cmd_summary(args: argparse.Namespace) -> dict[str, Any]:
    pdf_path = Path(args.pdf).resolve()
    with fitz.open(pdf_path) as doc:
        page_count = len(doc)
        meta = doc.metadata or {}
        head_pages = min(page_count, args.scan_pages)
        doc_ids: list[str] = []
        dates: list[str] = []
        ordering_pages: list[int] = []
        low_text_pages: list[int] = []

        for idx in range(head_pages):
            text = doc[idx].get_text("text")
            if len(text.strip()) < 40 and doc[idx].get_images(full=False):
                low_text_pages.append(idx + 1)
            for pat in DOC_ID_PATTERNS:
                for m in pat.findall(text):
                    val = m.strip()
                    if val not in doc_ids:
                        doc_ids.append(val)
            for pat in DATE_PATTERNS:
                for m in pat.findall(text):
                    val = m.strip()
                    if val not in dates:
                        dates.append(val)
            for m in REV_HISTORY_MONTH_YEAR_RE.finditer(text):
                mo, yr = int(m.group(1)), int(m.group(2))
                if 1 <= mo <= 12:
                    full_yr = 2000 + yr if yr < 70 else 1900 + yr
                    iso = f"{full_yr:04d}-{mo:02d}"
                    if iso not in dates:
                        dates.append(iso)

        # Fallback to PDF metadata modification/creation date if no date text found
        if not dates:
            for meta_key in ("modDate", "creationDate"):
                m_pdf_dt = re.match(r"D:(\d{4})(\d{2})(\d{2})", str(meta.get(meta_key) or ""))
                if m_pdf_dt:
                    dates.append(f"{m_pdf_dt.group(1)}-{m_pdf_dt.group(2)}-{m_pdf_dt.group(3)}")
                    break

        # Scan full document for ordering/package section hints
        for idx in range(page_count):
            text = doc[idx].get_text("text")
            if ORDERING_HINT_RE.search(text):
                ordering_pages.append(idx + 1)

        toc = extract_toc(doc)
        h = hashlib.sha256()
        with pdf_path.open("rb") as fh:
            for chunk in iter(lambda: fh.read(65536), b""):
                h.update(chunk)

        return {
            "file": str(pdf_path),
            "sha256": h.hexdigest(),
            "page_count": page_count,
            "metadata": {
                "title": meta.get("title") or "",
                "author": meta.get("author") or "",
                "subject": meta.get("subject") or "",
                "creationDate": meta.get("creationDate") or "",
                "modDate": meta.get("modDate") or "",
            },
            "detected_identifiers": doc_ids[:15],
            "detected_dates": dates[:10],
            "ordering_info_candidate_pages": ordering_pages[:15],
            "low_text_or_scanned_pages_in_head": low_text_pages,
            "toc": toc,
            "has_pdfplumber": pdfplumber is not None,
        }


def find_section_for_page(toc_entries: list[dict[str, Any]], page: int) -> str:
    current = ""
    for entry in toc_entries:
        if entry["page"] <= page:
            current = entry["title"]
        else:
            break
    return current


def cmd_search(args: argparse.Namespace) -> dict[str, Any]:
    pdf_path = Path(args.pdf).resolve()
    flags = re.IGNORECASE if args.ignore_case else 0
    pattern = re.compile(args.pattern, flags)

    with fitz.open(pdf_path) as doc:
        toc_entries = extract_toc(doc)["entries"]
        hits: list[dict[str, Any]] = []
        matched_pages: set[int] = set()

        for idx in range(len(doc)):
            page_num = idx + 1
            lines = doc[idx].get_text("text").splitlines()
            for line_idx, line in enumerate(lines):
                if pattern.search(line):
                    matched_pages.add(page_num)
                    if len(hits) < args.max_hits:
                        start = max(0, line_idx - args.context)
                        end = min(len(lines), line_idx + args.context + 1)
                        snippet = "\n".join(l.strip() for l in lines[start:end] if l.strip())
                        hits.append(
                            {
                                "page": page_num,
                                "section_hint": find_section_for_page(toc_entries, page_num),
                                "line": line.strip(),
                                "snippet": snippet,
                            }
                        )

        return {
            "file": str(pdf_path),
            "pattern": args.pattern,
            "total_matched_pages": len(matched_pages),
            "matched_pages": sorted(matched_pages),
            "returned_hits": len(hits),
            "hits": hits,
        }


def extract_tables_for_pages(pdf_path: Path, pages: list[int]) -> dict[int, list[list[list[str]]]]:
    result: dict[int, list[list[list[str]]]] = {}
    if pdfplumber is None:
        return result
    with pdfplumber.open(pdf_path) as pdf:
        for p in pages:
            page = pdf.pages[p - 1]
            raw_tables = page.extract_tables() or []
            cleaned_tables = []
            for tbl in raw_tables:
                cleaned_rows = []
                for row in tbl:
                    cleaned_rows.append(
                        [" ".join((cell or "").split()) for cell in row]
                    )
                if len(cleaned_rows) >= 2 and max(len(r) for r in cleaned_rows) >= 2:
                    if any(any(cell for cell in row) for row in cleaned_rows):
                        cleaned_tables.append(cleaned_rows)
            result[p] = cleaned_tables
    return result


def table_to_markdown(table: list[list[str]]) -> str:
    if not table:
        return ""
    col_count = max(len(r) for r in table)
    norm = [r + [""] * (col_count - len(r)) for r in table]
    header = "| " + " | ".join(c.replace("|", "\\|") for c in norm[0]) + " |"
    sep = "| " + " | ".join(["---"] * col_count) + " |"
    body = [
        "| " + " | ".join(c.replace("|", "\\|") for c in row) + " |"
        for row in norm[1:]
    ]
    return "\n".join([header, sep, *body])


def cmd_extract(args: argparse.Namespace) -> dict[str, Any] | str:
    pdf_path = Path(args.pdf).resolve()
    with fitz.open(pdf_path) as doc:
        pages = parse_page_spec(args.pages, len(doc))
        toc_entries = extract_toc(doc)["entries"]
        tables_by_page = extract_tables_for_pages(pdf_path, pages) if args.tables else {}

        extracted_pages: list[dict[str, Any]] = []
        for p in pages:
            page = doc[p - 1]
            text = page.get_text("text", sort=args.sort_reading_order)
            overline_hints = detect_overline_hints(page)
            warnings = detect_page_warnings(page, text, overline_hints)
            # Extract both TI-style '(1)' footnotes and ADI-style superscript-numbered footnotes
            fn_dict = pdf_layout.extract_page_footnotes(page)
            footnote_lines: list[str] = [
                f"({k.split('@')[0]}) {v}" for k, v in fn_dict.items()
            ]
            if not footnote_lines:
                raw_lines = text.splitlines()
                fn_start_re = re.compile(r"^(?:\(\d+\)|\[\d+\]|Note\s*\d*[:.]|\*+\s)", re.IGNORECASE)
                i = 0
                while i < len(raw_lines):
                    stripped_line = raw_lines[i].strip()
                    if fn_start_re.match(stripped_line):
                        buf = [stripped_line]
                        j = i + 1
                        while j < len(raw_lines):
                            nxt = raw_lines[j]
                            nxt_s = nxt.strip()
                            if not nxt_s or fn_start_re.match(nxt_s) or re.match(r"^(?:Copyright|Submit Document|Product Folder|Rev\.)", nxt_s):
                                break
                            if nxt.startswith((" ", "\t")) or len(buf) < 4:
                                buf.append(nxt_s)
                                j += 1
                            else:
                                break
                        footnote_lines.append(" ".join(buf))
                        i = j
                    else:
                        i += 1
            extracted_pages.append(
                {
                    "page": p,
                    "section_hint": find_section_for_page(toc_entries, p),
                    "warnings": warnings,
                    "overline_hints": overline_hints,
                    "footnote_candidates": footnote_lines[:20],
                    "text": text,
                    "tables": tables_by_page.get(p, []),
                }
            )

    if args.format == "md":
        chunks: list[str] = [f"# Extracted Datasheet Pages: {pdf_path.name}\n"]
        for item in extracted_pages:
            sec = f" — {item['section_hint']}" if item["section_hint"] else ""
            chunks.append(f"## Page {item['page']}{sec}\n")
            if item["warnings"]:
                chunks.append("> **Warnings**:")
                for w in item["warnings"]:
                    chunks.append(f"> - {w}")
                chunks.append("")
            if item["footnote_candidates"]:
                chunks.append("**Detected Footnote/Note Candidates:**")
                for fn in item["footnote_candidates"]:
                    chunks.append(f"- {fn}")
                chunks.append("")
            chunks.append("### Text\n")
            chunks.append(item["text"].strip())
            chunks.append("")
            if item["tables"]:
                chunks.append(f"### Tables ({len(item['tables'])})\n")
                for idx, tbl in enumerate(item["tables"], 1):
                    chunks.append(f"#### Table {idx} (Page {item['page']})\n")
                    chunks.append(table_to_markdown(tbl))
                    chunks.append("")
        return "\n".join(chunks)

    return {
        "file": str(pdf_path),
        "pages": extracted_pages,
    }


def cmd_render(args: argparse.Namespace) -> dict[str, Any]:
    pdf_path = Path(args.pdf).resolve()
    out_dir = Path(args.out_dir).resolve()
    out_dir.mkdir(parents=True, exist_ok=True)
    crop = parse_crop_spec(args.crop)

    rendered: list[dict[str, Any]] = []
    with fitz.open(pdf_path) as doc:
        pages = parse_page_spec(args.pages, len(doc))
        scale = args.dpi / 72.0
        matrix = fitz.Matrix(scale, scale)
        stem = re.sub(r"[^A-Za-z0-9._-]+", "_", pdf_path.stem)

        for p in pages:
            page = doc[p - 1]
            clip = None
            suffix = ""
            if crop is not None:
                rect = page.rect
                x0, y0, x1, y1 = crop
                clip = fitz.Rect(
                    rect.x0 + rect.width * x0,
                    rect.y0 + rect.height * y0,
                    rect.x0 + rect.width * x1,
                    rect.y0 + rect.height * y1,
                )
                suffix = "_crop"
            pix = page.get_pixmap(matrix=matrix, clip=clip, alpha=False)
            out_file = out_dir / f"{stem}_p{p:04d}{suffix}.png"
            pix.save(str(out_file))
            rendered.append(
                {
                    "page": p,
                    "dpi": args.dpi,
                    "width": pix.width,
                    "height": pix.height,
                    "path": str(out_file),
                }
            )

    return {
        "file": str(pdf_path),
        "rendered_count": len(rendered),
        "images": rendered,
    }


def build_parser() -> argparse.ArgumentParser:
    parser = argparse.ArgumentParser(
        description="Deterministic semiconductor datasheet PDF inspector and renderer."
    )
    sub = parser.add_subparsers(dest="command", required=True)

    p_sum = sub.add_parser("summary", help="Inspect metadata, doc ID/revision, ordering pages, and TOC.")
    p_sum.add_argument("pdf", help="Path to datasheet PDF.")
    p_sum.add_argument("--scan-pages", type=int, default=5, help="Number of leading pages to scan for rev/date (default: 5).")
    p_sum.set_defaults(func=cmd_summary)

    p_search = sub.add_parser("search", help="Regex search across PDF pages with section hints.")
    p_search.add_argument("pdf", help="Path to datasheet PDF.")
    p_search.add_argument("--pattern", "-p", required=True, help="Regular expression pattern to search.")
    p_search.add_argument("--ignore-case", "-i", action="store_true", help="Case-insensitive regex search.")
    p_search.add_argument("--context", "-c", type=int, default=1, help="Context lines around match (default: 1).")
    p_search.add_argument("--max-hits", type=int, default=40, help="Maximum hits to return (default: 40).")
    p_search.set_defaults(func=cmd_search)

    p_ext = sub.add_parser("extract", help="Extract text, tables, footnotes, and overline warnings from specific pages.")
    p_ext.add_argument("pdf", help="Path to datasheet PDF.")
    p_ext.add_argument("--pages", required=True, help="1-based page list/ranges, e.g. '1,4-6,12'.")
    p_ext.add_argument("--tables", action="store_true", help="Also extract structured tables via pdfplumber.")
    p_ext.add_argument("--sort-reading-order", action="store_true", default=False, help="Force strict top-to-bottom y-sort (default: False to preserve multi-column flow).")
    p_ext.add_argument("--no-sort-reading-order", dest="sort_reading_order", action="store_false", help="Use native PDF block flow (default).")
    p_ext.add_argument("--format", choices=["json", "md"], default="json", help="Output format (default: json).")
    p_ext.add_argument("--out", help="Optional output file path (writes UTF-8 instead of stdout).")
    p_ext.set_defaults(func=cmd_extract)

    p_ren = sub.add_parser("render", help="Render selected PDF pages to high-DPI PNGs for visual verification.")
    p_ren.add_argument("pdf", help="Path to datasheet PDF.")
    p_ren.add_argument("--pages", required=True, help="1-based page list/ranges, e.g. '3,8-9'.")
    p_ren.add_argument("--dpi", type=int, default=220, help="Render DPI (default: 220; use 300 for dense BGA/timing diagrams).")
    p_ren.add_argument("--crop", help="Optional normalized crop region 'x0,y0,x1,y1' in 0..1.")
    p_ren.add_argument("--out-dir", required=True, help="Directory to write rendered PNG files.")
    p_ren.set_defaults(func=cmd_render)

    return parser


def main(argv: list[str] | None = None) -> int:
    table_model.configure_stdio_utf8()
    parser = build_parser()
    args = parser.parse_args(argv)
    try:
        result = args.func(args)
    except (FileNotFoundError, ValueError, RuntimeError) as exc:
        sys.stderr.write(f"Error: {exc}\n")
        return 1

    output_text = result if isinstance(result, str) else json.dumps(result, ensure_ascii=False, indent=2)
    out_path = getattr(args, "out", None)
    if out_path:
        Path(out_path).write_text(output_text, encoding="utf-8")
    else:
        sys.stdout.write(output_text + "\n")
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
