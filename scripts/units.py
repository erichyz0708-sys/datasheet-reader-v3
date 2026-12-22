"""Parse CLI quantities in their legacy units, echo them in base units."""

from __future__ import annotations

import argparse
import math
import re
from decimal import Decimal, DecimalException

PREFIX = {"p": -12, "n": -9, "u": -6, "m": -3, "": 0, "k": 3, "M": 6, "G": 9}
NUMBER = re.compile(r"([+-]?(?:\d+(?:\.\d*)?|\.\d+)(?:[eE][+-]?\d+)?)\s*(\S*)")
ALIASES = str.maketrans({"µ": "u", "μ": "u", "Ω": "ohm", "Ω": "ohm", "−": "-"})
# Option name -> base unit, exponent of the unit used by the original CLI.
UNITS = {
    **{k: ("V", 0) for k in ("vin", "vin_min", "vin_max", "vout", "vout_max", "vref",
                              "vdrop", "vdo_max", "v_on_max", "v_on_typ", "v_en_abs_max", "v_en_rec_max")},
    **{k: ("ohm", 0) for k in ("r1", "r2", "r_top", "r_bot", "r_ohm")},
    "rds_mohm": ("ohm", -3), "fsw_khz": ("Hz", 3), "l_uh": ("H", -6), "c_nf": ("F", -9),
    "ton_min_ns": ("s", -9), "toff_min_ns": ("s", -9),
    "iout": ("A", 0), "id_rms": ("A", 0), "iq_ma": ("A", -3), "i_en_ua": ("A", -6),
    "pd": ("W", 0), "p_extra": ("W", 0), "ta": ("C", 0), "tj_max": ("C", 0),
    "theta": ("C/W", 0), "theta_ja": ("C/W", 0),
    "tol_pct": ("%", 0), "r_tol_pct": ("%", 0), "vref_tol_pct": ("%", 0),
}
BASE_SHORTHAND = {"ohm", "V", "A", "Hz", "F", "H"}


def quantity(raw: str, key: str) -> float:
    unit, default = UNITS[key]
    match = NUMBER.fullmatch(raw.strip().translate(ALIASES).replace("°C", "C"))
    if not match:
        raise ValueError(f"Expected a finite number with optional {unit} unit.")
    digits, suffix = match.groups()
    exponent = default
    if suffix:
        if suffix == unit:
            exponent = 0
        elif unit in BASE_SHORTHAND and suffix.endswith(unit) and suffix[:-len(unit)] in PREFIX:
            exponent = PREFIX[suffix[:-len(unit)]]
        elif default == 0 and unit in BASE_SHORTHAND and suffix in PREFIX:
            exponent = PREFIX[suffix]
        else:
            raise ValueError(f"Invalid or ambiguous unit {suffix!r}. Include the full {unit} unit.")
    try:
        value = Decimal(digits)
        converted = float(value.scaleb(exponent - default))
        if not math.isfinite(converted) or (value and converted == 0):
            raise ValueError("Quantity out of range.")
        return converted
    except DecimalException as exc:
        raise ValueError("Quantity out of range.") from exc


def parse_inputs(args: argparse.Namespace) -> dict:
    """Normalize supplied quantities and defaults before calling the V1/V3 calculators."""
    parsed = {}
    for key, raw in vars(args).items():
        if key in {"command", "func"} or raw is None:
            continue
        if key not in UNITS:
            parsed[key] = raw
            continue
        try:
            value = quantity(str(raw), key)
        except ValueError as exc:
            raise ValueError(f"--{key.replace('_', '-')}: {exc}") from exc
        setattr(args, key, value)
        unit, exponent = UNITS[key]
        stem = key.rsplit("_", 1)[0] if exponent else key
        label = key if key == "r_ohm" or unit == "%" else f"{stem}_{unit.replace('/', '_per_')}"
        parsed[label] = float(Decimal(str(value)).scaleb(exponent))
    return parsed


def bind_negative_values(argv: list[str]) -> list[str]:
    # argparse otherwise treats "-10uA" or "-1e-6" as another flag.
    out = []
    for token in argv:
        if (out and out[-1].startswith("--") and "=" not in out[-1]
                and re.match(r"^-[\d.]", token)):
            out[-1] += "=" + token
        else:
            out.append(token)
    return out
