#!/usr/bin/env python3
"""datasheet-reader V3 PDF entry point.

Thin wrapper around the V1.4 inspector (scripts/lib/pdf_inspect_v1.py, kept
byte-identical). The original commands `summary / search / extract / render`
are passed through unchanged. V3 adds batch commands that cut tool round trips:

  scan    one call: doc identity + compact TOC + page map of the usual sections
  find    several regex patterns in a single pass over the PDF
  render  --spec "3;8:0,0.4,1,0.9;12@300"  renders several pages/crops at once
"""

from __future__ import annotations

import argparse
import json
import re
import sys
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


def _page_texts(doc: "fitz.Document") -> list[str]:
    return [doc[i].get_text("text") for i in range(len(doc))]


def cmd_scan(args: argparse.Namespace) -> dict[str, Any]:
    summary = v1.cmd_summary(argparse.Namespace(pdf=args.pdf, scan_pages=args.scan_pages))
    pdf_path = Path(args.pdf).resolve()
    with fitz.open(pdf_path) as doc:
        texts = _page_texts(doc)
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
        "ordering_pages": summary["ordering_info_candidate_pages"][:8],
        "low_text_pages": low_text_pages[:40],
        "toc_source": toc.get("source"),
        "toc": toc_entries,
        "section_map": section_map,
        "first_page_text": texts[0][: args.first_page_chars] if texts else "",
        "note": "section_map lists pages whose text matches each topic; headings in running "
        "headers can create false hits. low_text_pages are likely scanned/figure-only: render them.",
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
    images = []
    for n, (pages, crop, dpi) in enumerate(_parse_render_spec(args.spec, args.dpi), 1):
        res = v1.cmd_render(
            argparse.Namespace(pdf=args.pdf, pages=pages, dpi=dpi, crop=crop, out_dir=args.out_dir)
        )
        for img in res["images"]:
            if crop:  # avoid collisions when the same page is cropped several times
                src = Path(img["path"])
                dst = src.with_name(f"{src.stem}{n}{src.suffix}")
                src.replace(dst)
                img["path"] = str(dst)
                img["crop"] = crop
            images.append(img)
    return {"file": str(Path(args.pdf).resolve()), "rendered_count": len(images), "images": images}


def build_parser() -> argparse.ArgumentParser:
    parser = v1.build_parser()
    sub = next(a for a in parser._actions if isinstance(a, argparse._SubParsersAction))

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
    except (FileNotFoundError, ValueError, RuntimeError) as exc:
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
