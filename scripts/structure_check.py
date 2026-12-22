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


def check_pins(data: dict[str, Any]) -> dict[str, Any]:
    pins = data.get("pins", [])
    allow = {n.upper() for n in data.get("allow_repeat", [])} | DEFAULT_REPEAT
    issues: list[str] = []
    nums = Counter(str(p.get("number")).strip() for p in pins)
    for n, c in nums.items():
        if c > 1:
            issues.append(f"pin number {n} appears {c} times")
    names = Counter(str(p.get("name", "")).strip().upper() for p in pins)
    for n, c in names.items():
        base = re.sub(r"\d+$", "", n)
        if c > 1 and n not in allow and base not in allow:
            issues.append(f"pin name {n} appears {c} times (check if intentional)")
    pkg = data.get("package_pins")
    if pkg is not None:
        numeric = sorted(int(n) for n in nums if n.isdigit())
        missing = sorted(set(range(1, int(pkg) + 1)) - set(numeric))
        extra = [n for n in numeric if n > int(pkg)]
        if missing:
            issues.append(f"missing pin numbers vs package ({pkg}): {missing[:30]}")
        if extra:
            issues.append(f"pin numbers beyond package size: {extra}")
    return {"pin_count": len(pins), "issues": issues, "ok": not issues}


def check_regs(data: dict[str, Any]) -> dict[str, Any]:
    out = []
    for reg in data.get("registers", []):
        name = reg.get("name", "?")
        width = int(reg.get("width", 8))
        issues: list[str] = []
        owner: dict[int, str] = {}
        derived_reset = 0
        reset_known = True
        for f in reg.get("fields", []):
            msb, lsb = int(f["msb"]), int(f["lsb"])
            if msb < lsb:
                msb, lsb = lsb, msb
                issues.append(f"{f.get('name')}: msb<lsb given, swapped")
            if msb >= width:
                issues.append(f"{f.get('name')}: bit {msb} exceeds width {width}")
            for b in range(lsb, msb + 1):
                if b in owner:
                    issues.append(f"bit {b} claimed by {owner[b]} and {f.get('name')}")
                owner[b] = f.get("name", "?")
            fr = _int(f.get("reset"))
            if fr is None:
                reset_known = False
            else:
                if fr >= (1 << (msb - lsb + 1)):
                    issues.append(f"{f.get('name')}: reset {f.get('reset')} does not fit [{msb}:{lsb}]")
                derived_reset |= (fr & ((1 << (msb - lsb + 1)) - 1)) << lsb
        gaps = [b for b in range(width) if b not in owner]
        if gaps:
            issues.append(f"undocumented bits (not even 'Reserved'): {gaps}")
        reg_reset = _int(reg.get("reset"))
        if reg_reset is not None and reset_known and not gaps and reg_reset != derived_reset:
            issues.append(f"register reset 0x{reg_reset:X} != fields combined 0x{derived_reset:X}")
        out.append({"register": name, "issues": issues, "ok": not issues})
    return {"registers": out, "ok": all(r["ok"] for r in out)}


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
    except (OSError, ValueError, KeyError) as exc:
        sys.stderr.write(f"Error: {exc}\n")
        return 1
    sys.stdout.write(json.dumps(res, ensure_ascii=False, indent=2) + "\n")
    return 0 if res["ok"] else 2


if __name__ == "__main__":
    raise SystemExit(main())
