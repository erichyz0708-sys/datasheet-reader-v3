#!/usr/bin/env python3
"""datasheet-reader V3 PDF entry point.

Thin wrapper around the V1.4 inspector (scripts/lib/pdf_inspect_v1.py, kept
byte-identical). Summary, search and plain render retain the original interface. V3 adds batch commands that cut tool round trips:

  scan    one call: doc identity + compact TOC + page map of the usual sections
  find    several regex patterns in a single pass over the PDF
  render  --spec "3;8:0,0.4,1,0.9;12@300"  renders several pages/crops at once
"""

from __future__ import annotations

import argparse
import json
import re
import sys
import tempfile
from pathlib import Path
from typing import Any

LIB_DIR = Path(__file__).resolve().parent / "lib"
sys.path.insert(0, str(LIB_DIR))

import pdf_inspect_v1 as v1  # noqa: E402
import table_model  # noqa: E402

fitz = v1.fitz

# Topic -> regex. English + Chinese headings that matter for hardware review.
SECTION_TOPICS: dict[str, str] = {
    "ordering": r"ordering\s+information|orderable|part\s+number|device\s+comparison|订购信息|订货信息|型号|选型",
    "pin_functions": r"pin\s+(configuration|functions?|description|assignment)|pinout|引脚(定义|描述|功能|排列|配置)|管脚",
    "abs_max": r"absolute\s+maximum|绝对最大|极限参数|最大额定",
    "recommended": r"recommended\s+operating|operating\s+conditions|推荐工作|建议工作|工作条件",
    "electrical": r"electrical\s+characteristics|DC\s+characteristics|电气特性|电特性",
    "thermal": r"thermal\s+(information|resistance|characteristics)|R\s?θ\s?JA|RθJA|RthJA|热阻",
    "typical_application": r"typical\s+application|application\s+(information|circuit)|design\s+example|典型应用|应用电路|应用信息",
    "layout": r"layout\s+(guidelines?|example|considerations?)|PCB\s+layout|布局|布线",
    "timing": r"timing\s+(diagram|characteristics|requirements)|时序",
    "register": r"register\s+(map|summary|description)|寄存器",
    "soa_curves": r"safe\s+operating\s+area|typical\s+(performance\s+)?characteristics|安全工作区|典型特性",
    "package": r"package\s+(outline|information|dimensions)|mechanical\s+data|封装(尺寸|信息)",
    "errata_revision": r"revision\s+history|errata|修订(历史|记录)|勘误",
}


PACKAGE = re.compile(
    r"(?<![A-Z0-9])(?:(?:[VLHTWUXF]{0,3}|PQ|MQ)(?:QFN|QFP|DFN|BGA|CSP|SOP|SON)|SOIC|SOT|(?-i:TO)(?=-?\d)|DIP|TSSOP|MSOP)"
    r"(?:[- ]?\d{1,3}(?:-\d{1,3})?[A-Z]?)?(?![A-Z0-9])", re.I)
CONDITION = re.compile(
    r"unless|specified|conditions?|[<>≤≥=±]|test temperature|除非|条件|另有|另行|如无|典型值", re.I)


def _visual_reasons(page, text):
    reasons = []
    if any("symbol" in font[3].lower() for font in page.get_fonts()) or re.search(
            r"[\x00-\x08\x0b\x0c\x0e-\x1f\ue000-\uf8ff\ufffd]", text):
        reasons.append("symbol_or_encoding_risk")
    if len(text.strip()) < 40:
        reasons.append("little_text")
    rect = page.rect
    area = rect.get_area()
    if area and any((fitz.Rect(img["bbox"]) * page.rotation_matrix & rect).get_area() >= area * 0.35
                    for img in page.get_image_info()):
        reasons.append("large_image")
    if not reasons:
        # Many short vector paths may form a schematic even when headers contain text.
        count = 0
        for path in page.get_cdrawings():
            bounds = path.get("rect")
            if not bounds:
                continue
            center_y = (bounds[1] + bounds[3]) / 2
            if not 0.10 * page.cropbox.height < center_y < 0.90 * page.cropbox.height:
                continue  # running logos can contain hundreds of small paths
            count += len(path.get("items", []))
            if count >= 60:
                reasons.append("dense_vectors")
                break
    return reasons


def _nearby_lines(page, bbox):
    """Keep adjacent, horizontally overlapping lines as hints, not inferred ratings."""
    x0, top, x1, _ = bbox
    if top <= page.bbox[1] or x0 >= x1:
        return []
    # A small horizontal allowance keeps the first glyph when the grid is inset.
    region = page.within_bbox((x0 - 4, max(page.bbox[1], top - 75), x1 + 4, top), strict=False)
    lines = [line.strip() for line in region.extract_text(y_tolerance=4).splitlines() if line.strip()][-4:]
    return lines if any(CONDITION.search(line) for line in lines) else []


def cmd_extract(args):
    if not args.tables or args.legacy_tables or v1.pdfplumber is None:
        return v1.cmd_extract(args)
    raw = v1.cmd_extract(argparse.Namespace(**{**vars(args), "tables": False, "format": "json"}))
    with v1.pdfplumber.open(args.pdf) as pdf:
        for item in raw["pages"]:
            page = pdf.pages[item["page"] - 1]
            item["table_contexts"] = []
            if re.search(r"\bcontinued\b|续表|[（(]续[)）]", item["text"], re.I):
                item["warnings"].append("Possible continuation. Check the preceding page for table conditions.")
            if any("symbol" in c["fontname"].lower() for c in page.chars):
                item["warnings"].append("Symbol font present. Verify printed unit glyphs on the rendered page.")
            for table in page.find_tables():
                rows = [[" ".join((cell or "").split()) for cell in row] for row in table.extract()]
                if len(rows) < 2 or max(map(len, rows)) < 2 or not any(map(any, rows)):
                    continue
                item["tables"].append(rows)
                item["table_contexts"].append({
                    "table_index": len(item["tables"]), "bbox": list(table.bbox),
                    "preceding_lines": _nearby_lines(page, table.bbox),
                })
    if args.format != "md":
        return raw
    chunks = [f"# Extracted Datasheet Pages: {Path(args.pdf).name}"]
    for page in raw["pages"]:
        chunks.append(f"## Page {page['page']} — {page['section_hint']}")
        chunks.extend(f"> {warning}" for warning in page["warnings"])
        if page["footnote_candidates"]:
            chunks.append("**Detected Footnote/Note Candidates:**")
            chunks.extend("- " + note for note in page["footnote_candidates"])
        chunks.extend(["### Text", page["text"].strip()])
        for ctx, table in zip(page["table_contexts"], page["tables"]):
            chunks.append(f"#### Table {ctx['table_index']} (Page {page['page']})")
            chunks.extend("> Nearby text: " + line for line in ctx["preceding_lines"])
            chunks.append(v1.table_to_markdown(table))
    return "\n\n".join(chunks)


def cmd_scan(args: argparse.Namespace) -> dict[str, Any]:
    summary = v1.cmd_summary(argparse.Namespace(pdf=args.pdf, scan_pages=args.scan_pages))
    pdf_path = Path(args.pdf).resolve()
    with fitz.open(pdf_path) as doc:
        texts = []
        visual = {}
        packages = {}
        for number, page in enumerate(doc, 1):
            text = page.get_text("text")
            texts.append(text)
            reasons = _visual_reasons(page, text)
            if reasons:
                visual[number] = reasons
            for match in PACKAGE.finditer(text):
                name = match[0].upper().replace(" ", "-")
                pages = packages.setdefault(name, [])
                if len(pages) < args.max_pages_per_topic and (not pages or pages[-1] != number):
                    pages.append(number)
    section_map: dict[str, list[int]] = {}
    for topic, pat in SECTION_TOPICS.items():
        rx = re.compile(pat, re.IGNORECASE)
        pages = [i + 1 for i, t in enumerate(texts) if rx.search(t)]
        if pages:
            section_map[topic] = pages[: args.max_pages_per_topic]
    low_text_pages = [
        i + 1 for i, t in enumerate(texts) if len(t.strip()) < 40
    ]
    toc = summary["toc"]
    toc_entries = [
        {"l": e["level"], "t": e["title"][:80], "p": e["page"]}
        for e in toc.get("entries", [])
        if e["level"] <= args.toc_depth
    ][: args.toc_max]
    return {
        "file": summary["file"],
        "page_count": summary["page_count"],
        "title": summary["metadata"].get("title", ""),
        "identifiers": summary["detected_identifiers"][:8],
        "dates": summary["detected_dates"][:5],
        "ordering_pages": sorted(set(summary["ordering_info_candidate_pages"] + section_map.get("ordering", [])))[:args.max_pages_per_topic],
        "packages": packages,
        "render_pages": list(visual),
        "render_reasons": visual,
        "low_text_pages": low_text_pages[:40],
        "toc_source": toc.get("source"),
        "toc": toc_entries,
        "section_map": section_map,
        "first_page_text": texts[0][: args.first_page_chars] if texts else "",
        "note": "section_map lists pages whose text matches each topic; headings in running "
        "headers can create false hits. packages and render_pages are candidates. Confirm variant and diagram on the page.",
    }


def cmd_find(args: argparse.Namespace) -> dict[str, Any]:
    flags = re.IGNORECASE if args.ignore_case else 0
    patterns = [(p, re.compile(p, flags)) for p in args.pattern]
    pdf_path = Path(args.pdf).resolve()
    with fitz.open(pdf_path) as doc:
        toc_entries = v1.extract_toc(doc)["entries"]
        page_lines = [doc[i].get_text("text").splitlines() for i in range(len(doc))]
    results = []
    for raw, rx in patterns:
        pages: set[int] = set()
        hits = []
        for idx, lines in enumerate(page_lines):
            for li, line in enumerate(lines):
                if not rx.search(line):
                    continue
                pages.add(idx + 1)
                if len(hits) < args.max_hits:
                    s, e = max(0, li - args.context), min(len(lines), li + args.context + 1)
                    hits.append(
                        {
                            "page": idx + 1,
                            "section": v1.find_section_for_page(toc_entries, idx + 1)[:60],
                            "snippet": " | ".join(x.strip() for x in lines[s:e] if x.strip())[:300],
                        }
                    )
        results.append({"pattern": raw, "pages": sorted(pages), "hits": hits})
    return {"file": str(pdf_path), "results": results}


def _parse_render_spec(spec: str, default_dpi: int) -> list[tuple[str, str | None, int]]:
    """'3;8:0,0.4,1,0.9;12@300' -> [(pages, crop, dpi), ...]."""
    items = []
    for chunk in spec.split(";"):
        chunk = chunk.strip()
        if not chunk:
            continue
        dpi = default_dpi
        if "@" in chunk:
            chunk, dpi_s = chunk.rsplit("@", 1)
            dpi = int(dpi_s)
        crop = None
        if ":" in chunk:
            chunk, crop = chunk.split(":", 1)
        items.append((chunk.strip(), crop, dpi))
    if not items:
        raise ValueError("Empty --spec")
    return items


def cmd_render(args: argparse.Namespace) -> dict[str, Any]:
    if not args.spec:
        if not args.pages:
            raise ValueError("render needs --pages or --spec")
        return v1.cmd_render(args)
    if args.pages or args.crop:
        raise ValueError("Use --spec alone or --pages with optional --crop.")
    images = []
    dest = Path(args.out_dir).resolve()
    dest.mkdir(parents=True, exist_ok=True)
    specs = _parse_render_spec(args.spec, args.dpi)
    with tempfile.TemporaryDirectory(dir=dest) as tmp:
        for n, (pages, crop, dpi) in enumerate(specs, 1):
            if dpi <= 0:
                raise ValueError("DPI must be positive.")
            res = v1.cmd_render(argparse.Namespace(pdf=args.pdf, pages=pages, dpi=dpi,
                                                    crop=crop, out_dir=tmp))
            for img in res["images"]:
                src = Path(img["path"])
                dst = dest / f"{src.stem}_{n:02d}_{dpi}dpi.png"
                src.replace(dst)
                img.update(path=str(dst), spec_index=n, crop=crop)
                images.append(img)
    return {"file": str(Path(args.pdf).resolve()), "rendered_count": len(images), "images": images}


def build_parser() -> argparse.ArgumentParser:
    parser = v1.build_parser()
    sub = next(a for a in parser._actions if isinstance(a, argparse._SubParsersAction))

    ext = sub.choices["extract"]
    ext.add_argument("--legacy-tables", action="store_true", help="Use original table output without context.")
    ext.set_defaults(func=cmd_extract)

    # Extend V1 render with --spec (V1 behaviour unchanged when --spec is absent).
    p_ren = sub.choices["render"]
    for action in p_ren._actions:
        if action.dest == "pages":
            action.required = False
    p_ren.add_argument("--spec", help="Batch: 'PAGES[:x0,y0,x1,y1][@DPI];...' e.g. '3;8:0,0.4,1,0.9@300'.")
    p_ren.set_defaults(func=cmd_render)

    p_scan = sub.add_parser("scan", help="One-call overview: identity, compact TOC, section page map.")
    p_scan.add_argument("pdf")
    p_scan.add_argument("--scan-pages", type=int, default=5)
    p_scan.add_argument("--toc-depth", type=int, default=2)
    p_scan.add_argument("--toc-max", type=int, default=60)
    p_scan.add_argument("--max-pages-per-topic", type=int, default=8)
    p_scan.add_argument("--first-page-chars", type=int, default=1500)
    p_scan.set_defaults(func=cmd_scan)

    p_find = sub.add_parser("find", help="Several regex patterns in one pass (repeat -p).")
    p_find.add_argument("pdf")
    p_find.add_argument("--pattern", "-p", action="append", required=True)
    p_find.add_argument("--ignore-case", "-i", action="store_true")
    p_find.add_argument("--context", "-c", type=int, default=1)
    p_find.add_argument("--max-hits", type=int, default=6, help="Hits kept per pattern (default 6).")
    p_find.set_defaults(func=cmd_find)
    return parser


def main(argv: list[str] | None = None) -> int:
    table_model.configure_stdio_utf8()
    args = build_parser().parse_args(argv)
    try:
        result = args.func(args)
    except (FileNotFoundError, ValueError, RuntimeError, re.error) as exc:
        sys.stderr.write(f"Error: {exc}\n")
        return 1
    text = result if isinstance(result, str) else json.dumps(result, ensure_ascii=False, indent=2)
    out_path = getattr(args, "out", None)
    if out_path:
        Path(out_path).write_text(text, encoding="utf-8")
    else:
        sys.stdout.write(text + "\n")
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
