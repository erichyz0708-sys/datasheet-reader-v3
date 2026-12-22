#!/usr/bin/env python3
"""datasheet-reader V3 structure checks (use on demand, not by default).

Mechanical checks the model should not do by eye:

  pins  <pins.json>   duplicate pin numbers / names, pin count vs package
  regs  <regs.json>   bitfield overlap, gaps, width overflow, reset-value consistency

Input is a small hand-written JSON, not the V1/V2 evidence bundle.

pins.json:
  {"package_pins": 48, "pins": [{"number": "1", "name": "VBAT"}, ...]}
  A name may legitimately repeat (VDD, VSS, GND, NC). List such names in
  "allow_repeat": ["VDD", "VSS"]  (defaults cover common supply/NC names).

regs.json:
  {"registers": [{"name": "CTRL", "width": 8, "reset": "0x00",
                  "fields": [{"name": "EN", "msb": 0, "lsb": 0, "reset": "0"}, ...]}]}
"""

from __future__ import annotations

import argparse
import json
import re
import sys
from collections import Counter
from pathlib import Path
from typing import Any

DEFAULT_REPEAT = {"VDD", "VSS", "GND", "AGND", "PGND", "DGND", "NC", "DNC", "VCC", "VIN", "PAD", "EP", "EPAD", "SW", "LX", "PGND/EP"}


def _int(v: Any) -> int | None:
    if v is None or v == "":
        return None
    if isinstance(v, int):
        return v
    s = str(v).strip().lower().replace("_", "")
    if s.startswith("0b"):
        return int(s[2:], 2)
    if re.fullmatch(r"[01]+b", s):
        return int(s[:-1], 2)
    return int(s, 0)


PAD_IDS = {"EP", "EPAD", "DAP", "TAB", "PAD", "THERMAL_PAD"}


def _pin_id(value: Any) -> str:
    text = str(value if value is not None else "").strip().upper()
    match = re.fullmatch(r"([A-Z]*)([0-9]+)", text)
    if match:
        return match[1] + str(int(match[2]))
    return text


def check_pins(data: dict[str, Any]) -> dict[str, Any]:
    pins = data.get("pins", [])
    if not pins:
        return {"pin_count": 0, "terminal_count": 0, "pad_count": 0,
                "issues": ["no pins to check"], "ok": False}
    allow = {n.upper() for n in data.get("allow_repeat", [])} | DEFAULT_REPEAT
    issues: list[str] = []
    nums = Counter(_pin_id(p.get("number")) for p in pins)
    for number, count in nums.items():
        if not number or number == "0":
            issues.append(f"invalid pin number {number!r}")
        if count > 1:
            issues.append(f"pin number {number} appears {count} times")
    names = Counter(str(p.get("name") or "").strip().upper() for p in pins)
    for name, count in names.items():
        if not name:
            issues.append("missing pin name")
        elif count > 1 and name not in allow and re.sub(r"\d+$", "", name) not in allow:
            issues.append(f"pin name {name} appears {count} times (check if intentional)")
    # Only unnumbered pad labels are extra. A numbered pad is a regular terminal.
    terminals = set(nums) - PAD_IDS
    pkg = data.get("package_pins")
    if pkg is not None:
        size = int(pkg)
        if size <= 0:
            issues.append("package_pins must be positive")
        elif all(n.isdigit() for n in terminals):
            numeric = {int(n) for n in terminals}
            missing = sorted(set(range(1, size + 1)) - numeric)
            extra = sorted(n for n in numeric if n > size)
            if missing:
                issues.append(f"missing pin numbers vs package ({size}): {missing[:30]}")
            if extra:
                issues.append(f"pin numbers beyond package size: {extra}")
        elif not all(re.fullmatch(r"[A-Z]+[1-9][0-9]*", n) for n in terminals):
            issues.append("mixed or invalid terminal identifiers")
        elif len(terminals) != size:
            issues.append(f"expected {size} distinct balls, found {len(terminals)}")
    return {"pin_count": len(pins), "terminal_count": len(terminals),
            "pad_count": sum(nums[n] for n in PAD_IDS), "issues": issues, "ok": not issues}


def _reset(value: Any, width: int) -> tuple[int, int]:
    """Return reset value and mask of known bits for decimal, hex and binary literals."""
    text = str(value).strip().lower().replace("_", "")
    if value is None or text in {"", "x", "?", "unknown"}:
        return 0, 0
    limit = (1 << width) - 1
    if text.startswith(("0x", "0b")) and re.search(r"[x?]", text[2:]):
        base = 16 if text.startswith("0x") else 2
        digits = text[2:]
        zero = re.sub("[x?]", "0", digits)
        ones = re.sub("[x?]", "f" if base == 16 else "1", digits)
        result = int(zero, base)
        known = limit & ~(result ^ int(ones, base))
    else:
        result, known = _int(value), limit
    if result is None or not 0 <= result <= limit:
        raise ValueError(f"reset {value} does not fit {width} bits")
    return result, known


def check_regs(data: dict[str, Any]) -> dict[str, Any]:
    out = []
    for reg in data.get("registers", []):
        name = reg.get("name", "?")
        width = int(reg.get("width", 8))
        if width <= 0:
            raise ValueError("register width must be positive")
        issues: list[str] = []
        owner: dict[int, str] = {}
        compared = 0
        try:
            reset, known = _reset(reg.get("reset"), width)
        except ValueError as exc:
            issues.append(str(exc))
            reset, known = 0, 0
        for f in reg.get("fields", []):
            msb, lsb = int(f["msb"]), int(f["lsb"])
            if not 0 <= lsb <= msb < width:
                issues.append(f"{f.get('name')}: invalid bit range [{msb}:{lsb}] for width {width}")
                continue
            for bit in range(lsb, msb + 1):
                if bit in owner:
                    issues.append(f"bit {bit} claimed by {owner[bit]} and {f.get('name')}")
                owner[bit] = f.get("name", "?")
            try:
                field, mask = _reset(f.get("reset"), msb - lsb + 1)
            except ValueError as exc:
                issues.append(f"{f.get('name')}: {exc}")
                continue
            shared = known & (mask << lsb)
            compared |= shared
            if (reset ^ (field << lsb)) & shared:
                issues.append(f"{f.get('name')}: reset differs from register at [{msb}:{lsb}]")
        gaps = [b for b in range(width) if b not in owner]
        if gaps:
            issues.append(f"undocumented bits (not even 'Reserved'): {gaps}")
        out.append({"register": name, "issues": issues, "ok": not issues,
                    "reset_compared_mask": hex(compared)})
    return {"registers": out, "ok": bool(out) and all(r["ok"] for r in out),
            "issues": [] if out else ["no registers to check"]}


def main(argv: list[str] | None = None) -> int:
    for s in (sys.stdout, sys.stderr):
        try:
            s.reconfigure(encoding="utf-8", errors="replace")
        except Exception:
            pass
    p = argparse.ArgumentParser(description="Pin / register structure checks.")
    p.add_argument("kind", choices=["pins", "regs"])
    p.add_argument("json_file")
    a = p.parse_args(argv)
    try:
        data = json.loads(Path(a.json_file).read_text(encoding="utf-8"))
        res = check_pins(data) if a.kind == "pins" else check_regs(data)
    except (OSError, ValueError, KeyError, TypeError, AttributeError) as exc:
        sys.stderr.write(f"Error: {exc}\n")
        return 1
    sys.stdout.write(json.dumps(res, ensure_ascii=False, indent=2) + "\n")
    return 0 if res["ok"] else 2


if __name__ == "__main__":
    raise SystemExit(main())
