#!/usr/bin/env python3
"""datasheet-reader V3 deterministic hardware calculator.

Reuses the V1.4 formulas (scripts/lib/hw_calc_v1.py, byte-identical) and adds a few
checks that come up in daily review. Two V1 outputs were removed on purpose because
they encoded rules of thumb as if they were engineering limits:

  * buck-inductor  `recommended_isat_min_A = 1.25 * Ipeak`   -> removed
  * thermal        `PASS/MARGINAL` based on a fixed 15 C margin -> removed

V3 reports raw numbers, the formula, and the assumptions. Whether a margin is enough
is decided from the datasheet limits and the user's own design policy.
"""

from __future__ import annotations

import argparse
import json
import math
import sys
from fractions import Fraction
from itertools import product
from pathlib import Path
from typing import Any

sys.path.insert(0, str(Path(__file__).resolve().parent / "lib"))
from units import bind_negative_values, parse_inputs
import hw_calc_v1 as v1  # noqa: E402

NO_RULE_OF_THUMB = "No built-in margin rule. Compare against datasheet limits and your own design policy."


def _q(x: float) -> Fraction:
    """Keep decimal inputs exact through subtraction, ratios and limit checks."""
    return Fraction(str(x))


def _check_tolerance(pct: float) -> None:
    if not 0 <= pct < 100:
        raise ValueError("Tolerance must be in [0, 100) percent.")


# ---------------------------------------------------------------- V1 wrappers
def cmd_fb_divider(a: argparse.Namespace) -> dict[str, Any]:
    _check_tolerance(a.vref_tol_pct or 0)
    _check_tolerance(a.r_tol_pct or 0)
    res = v1.cmd_fb_divider(a)
    if a.vref_tol_pct or a.r_tol_pct:
        vt, rt = _q(a.vref_tol_pct or 0) / 100, _q(a.r_tol_pct or 0) / 100
        r1 = a.r1 if a.r1 is not None else res["r1_nearest_e24_ohm"]
        ratio = _q(r1) / _q(a.r2)
        lo = _q(a.vref) * (1 - vt) * (1 + ratio * (1 - rt) / (1 + rt))
        hi = _q(a.vref) * (1 + vt) * (1 + ratio * (1 + rt) / (1 - rt))
        res["vout_range_V"] = [float(lo), float(hi)]
        basis = "supplied R1" if a.r1 is not None else "nearest E24 R1"
        res["tolerance_assumption"] = (
            f"{basis} = {r1} ohm, Vref ±{a.vref_tol_pct or 0}%, "
            f"resistors ±{a.r_tol_pct or 0}% worst-case stack"
        )
    res["check_also"] = "FB leakage current vs divider current; datasheet limit on R2 / feed-forward cap."
    return res


def cmd_buck_inductor(a: argparse.Namespace) -> dict[str, Any]:
    res = v1.cmd_buck_inductor(a)
    res.pop("recommended_isat_min_A", None)
    # V1 rounds ripple current. Use the unrounded value at the CCM boundary.
    current = _q(a.iout)
    if a.l_uh is not None:
        vin, vout = _q(a.vin), _q(a.vout)
        ripple = 1000 * vout * (1 - vout / vin) / (_q(a.fsw_khz) * _q(a.l_uh))
        res["delta_iL_A"] = float(ripple)
    else:
        ripple = current * _q(a.ripple_ratio)
        res["target_delta_iL_A"] = float(ripple)
    valley = current - ripple / 2
    res["i_peak_A"] = float(current + ripple / 2)
    res["i_valley_A"] = float(valley)
    res["positive_valley"] = valley > 0
    res["assumptions"] = [
        "Ideal CCM, D = Vout/Vin (losses ignored).",
        "Use Vin_max for worst-case ripple.",
        "Compare peak current with Isat and peak limits, valley current with valley limits.",
        NO_RULE_OF_THUMB,
    ]
    if valley <= 0:
        res["assumptions"].append(
            "At or below the CCM boundary. Unless forced PWM allows reverse current, "
            "recalculate peak and RMS current for the actual conduction mode."
        )
    return res


def cmd_thermal(a: argparse.Namespace) -> dict[str, Any]:
    # V1 rounds Tj before returning it, which can hide a small overtemperature.
    if a.theta_ja <= 0 or a.iq_ma < 0:
        raise ValueError("Require theta_ja > 0 and iq_ma >= 0.")
    if a.pd is not None:
        if a.pd < 0:
            raise ValueError("Dissipated power must be nonnegative.")
        pd = _q(a.pd)
    elif None not in (a.vin, a.vout, a.iout):
        if not a.vin >= a.vout >= 0 or a.iout < 0:
            raise ValueError("For LDO require Vin >= Vout >= 0 and Iout >= 0.")
        pd = (_q(a.vin) - _q(a.vout)) * _q(a.iout) + _q(a.vin) * _q(a.iq_ma) / 1000
    else:
        raise ValueError("Provide --pd or all of --vin, --vout and --iout.")
    ta, theta, limit = map(_q, (a.ta, a.theta_ja, a.tj_max))
    tj = ta + pd * theta
    res = {
        "formula": "Tj = Ta + Pd * RthetaJA",
        "ta_C": a.ta,
        "pd_W": float(pd),
        "theta_ja_C_per_W": a.theta_ja,
        "tj_C": float(tj),
        "tj_max_C": a.tj_max,
        "margin_C": float(limit - tj),
        "pd_max_at_ta_W": float(max(0, (limit - ta) / theta)),
        "over_tj_max": tj > limit,
    }
    res["assumptions"] = [
        "RθJA depends on the board; datasheet RθJA is usually a JEDEC test board, not yours.",
        "Pd must be the worst case (max Vin, max load, hot Rds(on) if relevant).",
        NO_RULE_OF_THUMB,
    ]
    return res


# ---------------------------------------------------------------- new checks
def cmd_buck_duty(a: argparse.Namespace) -> dict[str, Any]:
    if not (0 < a.vout < a.vin_min <= a.vin_max) or a.fsw_khz <= 0:
        raise ValueError("Require 0 < Vout < Vin_min <= Vin_max and fsw > 0.")
    if a.dmax is not None and not 0 < a.dmax <= 1:
        raise ValueError("dmax must be in (0, 1].")
    if any(t is not None and t < 0 for t in (a.ton_min_ns, a.toff_min_ns)):
        raise ValueError("Minimum times must be nonnegative.")
    effective = _q(a.vout) + _q(a.vdrop)
    if a.vdrop < 0 or effective > _q(a.vin_min):
        raise ValueError("Require Vdrop >= 0 and Vout + Vdrop <= Vin_min.")
    t_ns = 1_000_000 / _q(a.fsw_khz)
    d_min = effective / _q(a.vin_max)
    d_max = effective / _q(a.vin_min)
    ton_need = d_min * t_ns
    toff_need = (1 - d_max) * t_ns
    res: dict[str, Any] = {
        "formula": "D ≈ (Vout + Vdrop) / Vin ; ton = D / fsw ; toff = (1 - D) / fsw",
        "period_ns": float(t_ns),
        "duty_at_vin_max": float(d_min),
        "duty_at_vin_min": float(d_max),
        "ton_needed_at_vin_max_ns": float(ton_need),
        "toff_available_at_vin_min_ns": float(toff_need),
    }
    if a.ton_min_ns is not None:
        res["ton_min_ok"] = ton_need >= _q(a.ton_min_ns)
        res["ton_margin_ns"] = float(ton_need - _q(a.ton_min_ns))
    if a.toff_min_ns is not None:
        res["toff_min_ok"] = toff_need >= _q(a.toff_min_ns)
        res["toff_margin_ns"] = float(toff_need - _q(a.toff_min_ns))
    if a.dmax is not None:
        res["dmax_ok"] = d_max <= _q(a.dmax)
    res["assumptions"] = [
        "Vdrop lumps switch/inductor DCR drop; 0 means ideal.",
        "Use guaranteed (max) ton_min / toff_min from the datasheet, not typical.",
        "Some parts fold back frequency instead of skipping pulses; read the datasheet behaviour.",
    ]
    return res


def cmd_en_divider(a: argparse.Namespace) -> dict[str, Any]:
    """EN node voltage with resistor tolerance and an optional internal current source.

    Positive --i-en-ua = current flowing INTO the EN node from the chip (pull-up source);
    negative = pull-down / sink. Rtop = 0 means EN tied directly to Vin.
    """
    _check_tolerance(a.tol_pct)
    if a.vin_min > a.vin_max or a.r_top < 0 or (a.r_bot is not None and a.r_bot <= 0):
        raise ValueError("Require Vin_min <= Vin_max, Rtop >= 0 and Rbot > 0 if present.")
    t = _q(a.tol_pct) / 100
    i = _q(a.i_en_ua) / 1_000_000
    top = _q(a.r_top)
    bottom = None if a.r_bot is None else _q(a.r_bot)

    # Bias current can reverse the worst-case resistor direction. For fixed
    # other inputs VEN is monotone in each variable, so corners are sufficient.
    factors = (1 - t, 1 + t)
    tops = [top * k for k in factors]
    bottoms = [None] if bottom is None else [bottom * k for k in factors]
    corners = [
        (vin + i * rt) if rb is None else (vin + i * rt) * rb / (rt + rb)
        for vin, rt, rb in product((_q(a.vin_min), _q(a.vin_max)), tops, bottoms)
    ]
    lo, hi = min(corners), max(corners)
    res: dict[str, Any] = {
        "formula": ("V_EN = Vin + I_EN*Rt" if bottom is None
                    else "V_EN = Vin*Rb/(Rt+Rb) + I_EN*(Rt||Rb)"),
        "v_en_min_at_vin_min_V": float(lo),
        "v_en_max_at_vin_max_V": float(hi),
    }
    if a.v_on_max is not None:
        res["turns_on_at_vin_min"] = lo >= _q(a.v_on_max)
        res["on_margin_V"] = float(lo - _q(a.v_on_max))
    if a.v_en_abs_max is not None:
        res["within_en_abs_max"] = hi <= _q(a.v_en_abs_max)
        res["abs_max_margin_V"] = float(_q(a.v_en_abs_max) - hi)
    if a.v_en_rec_max is not None:
        res["within_en_recommended_max"] = hi <= _q(a.v_en_rec_max)
    if a.v_on_typ is not None:
        gain = 1 if bottom is None else 1 + top / bottom
        res["vin_turn_on_typ_V"] = float(_q(a.v_on_typ) * gain - i * top)
    res["assumptions"] = [
        "I_EN is fixed. Repeat at both bias-current limits if available. No clamp is modeled.",
        "v_on_max = guaranteed max rising EN threshold (use the max, not typ).",
        "Check internal clamp/zener notes: some EN pins allow Vin through a resistor because of a clamp.",
        "Check whether EN may be powered while VIN is off.",
    ]
    return res


def cmd_mosfet_cond(a: argparse.Namespace) -> dict[str, Any]:
    if a.id_rms < 0 or a.rds_mohm <= 0 or a.rds_hot_factor <= 0 or a.p_extra < 0:
        raise ValueError("Require Irms and extra power >= 0, Rds and hot factor > 0.")
    if a.theta is not None and a.theta <= 0:
        raise ValueError("Thermal resistance must be positive.")
    r_hot = _q(a.rds_mohm) * _q(a.rds_hot_factor)
    conduction = _q(a.id_rms) ** 2 * r_hot / 1000
    p = conduction + _q(a.p_extra)
    res: dict[str, Any] = {
        "formula": "P = Irms^2 * Rds(on) * k_hot + P_extra ; Tj = Ta + P * Rθ",
        "rds_hot_mohm": float(r_hot),
        "p_cond_W": float(conduction),
        "p_total_W": float(p),
    }
    if a.theta is not None:
        tj = _q(a.ta) + p * _q(a.theta)
        res["tj_C"] = float(tj)
        res["over_tj_max"] = tj > _q(a.tj_max)
        res["tj_max_C"] = a.tj_max
    res["assumptions"] = [
        "rds_mohm must be specified at YOUR gate drive Vgs; if your Vgs is below the lowest "
        "Vgs in the Rds(on) table, Rds(on) is not guaranteed — do not extrapolate.",
        "rds_hot_factor comes from the normalized Rds(on) vs Tj curve (curve read = estimate).",
        "theta = junction-to-ambient for your mounting (TO-220 without heatsink: use RθJA).",
        "Switching loss not included; pass it via --p-extra if relevant.",
    ]
    return res


def cmd_ldo_headroom(a: argparse.Namespace) -> dict[str, Any]:
    if min(a.vin_min, a.vout_max, a.vdo_max) < 0:
        raise ValueError("Use nonnegative voltage magnitudes for LDO headroom.")
    head = _q(a.vin_min) - _q(a.vout_max)
    margin = head - _q(a.vdo_max)
    res = {
        "formula": "headroom = Vin_min - Vout_max ; need headroom >= Vdo_max (at your Iout, Tj)",
        "headroom_V": float(head),
        "vdo_max_V": a.vdo_max,
        "dropout_ok": margin >= 0,
        "margin_V": float(margin),
        "assumptions": ["vdo_max must be the guaranteed max at the actual load current and temperature."],
    }
    return res


# ---------------------------------------------------------------- CLI
def build_parser() -> argparse.ArgumentParser:
    p = argparse.ArgumentParser(description="datasheet-reader V3 hardware calculator.")
    s = p.add_subparsers(dest="command", required=True)

    fb = s.add_parser("fb-divider", help="Vout = Vref*(1+R1/R2); solve Vout or R1; optional tolerance range.")
    fb.add_argument("--vref", type=str, required=True)
    fb.add_argument("--vout", type=str)
    fb.add_argument("--r1", type=str, help="Top resistor (ohm).")
    fb.add_argument("--r2", type=str, required=True, help="Bottom resistor (ohm).")
    fb.add_argument("--vref-tol-pct", type=str)
    fb.add_argument("--r-tol-pct", type=str)
    fb.set_defaults(func=cmd_fb_divider)

    bi = s.add_parser("buck-inductor", help="Buck L sizing or ripple/peak check.")
    bi.add_argument("--vin", type=str, required=True)
    bi.add_argument("--vout", type=str, required=True)
    bi.add_argument("--fsw-khz", type=str, required=True)
    bi.add_argument("--iout", type=str, required=True)
    bi.add_argument("--ripple-ratio", type=float, default=0.3)
    bi.add_argument("--l-uh", type=str)
    bi.set_defaults(func=cmd_buck_inductor)

    bd = s.add_parser("buck-duty", help="Min on-time at Vin_max, min off-time / Dmax at Vin_min.")
    bd.add_argument("--vin-min", type=str, required=True)
    bd.add_argument("--vin-max", type=str, required=True)
    bd.add_argument("--vout", type=str, required=True)
    bd.add_argument("--fsw-khz", type=str, required=True)
    bd.add_argument("--vdrop", type=str, default=0.0)
    bd.add_argument("--ton-min-ns", type=str)
    bd.add_argument("--toff-min-ns", type=str)
    bd.add_argument("--dmax", type=float, help="Max duty as fraction, e.g. 0.95.")
    bd.set_defaults(func=cmd_buck_duty)

    th = s.add_parser("thermal", help="Tj = Ta + Pd*RθJA (Pd direct or LDO Vin/Vout/Iout).")
    th.add_argument("--ta", type=str, required=True)
    th.add_argument("--theta-ja", type=str, required=True)
    th.add_argument("--tj-max", type=str, default=125.0)
    th.add_argument("--pd", type=str)
    th.add_argument("--vin", type=str)
    th.add_argument("--vout", type=str)
    th.add_argument("--iout", type=str)
    th.add_argument("--iq-ma", type=str, default=0.0)
    th.set_defaults(func=cmd_thermal)

    en = s.add_parser("en-divider", help="EN voltage range vs threshold and EN abs max.")
    en.add_argument("--vin-min", type=str, required=True)
    en.add_argument("--vin-max", type=str, required=True)
    en.add_argument("--r-top", type=str, required=True, help="Ohm; 0 = EN tied directly to Vin.")
    en.add_argument("--r-bot", type=str, help="Ohm; omit for pull-up only.")
    en.add_argument("--tol-pct", type=str, default=1.0)
    en.add_argument("--i-en-ua", type=str, default=0.0, help="+ into EN (pull-up source), - sink.")
    en.add_argument("--v-on-max", type=str, help="Guaranteed max EN rising threshold.")
    en.add_argument("--v-on-typ", type=str, help="Typ EN threshold, for Vin turn-on estimate.")
    en.add_argument("--v-en-abs-max", type=str)
    en.add_argument("--v-en-rec-max", type=str)
    en.set_defaults(func=cmd_en_divider)

    mo = s.add_parser("mosfet-cond", help="MOSFET conduction loss and Tj.")
    mo.add_argument("--id-rms", type=str, required=True)
    mo.add_argument("--rds-mohm", type=str, required=True, help="Rds(on) at your Vgs (25C, max column).")
    mo.add_argument("--rds-hot-factor", type=float, default=1.0)
    mo.add_argument("--p-extra", type=str, default=0.0)
    mo.add_argument("--theta", type=str, help="Junction-to-ambient C/W for your mounting.")
    mo.add_argument("--ta", type=str, default=25.0)
    mo.add_argument("--tj-max", type=str, default=150.0)
    mo.set_defaults(func=cmd_mosfet_cond)

    ld = s.add_parser("ldo-headroom", help="Vin_min - Vout_max vs guaranteed dropout.")
    ld.add_argument("--vin-min", type=str, required=True)
    ld.add_argument("--vout-max", type=str, required=True)
    ld.add_argument("--vdo-max", type=str, required=True)
    ld.set_defaults(func=cmd_ldo_headroom)

    rc = s.add_parser("rc-filter", help="fc = 1/(2πRC).")
    rc.add_argument("--r-ohm", type=str, required=True)
    rc.add_argument("--c-nf", type=str, required=True)
    rc.set_defaults(func=v1.cmd_rc_filter)

    i2 = s.add_parser("i2c-addr", help="7-bit <-> 8-bit I2C address.")
    i2.add_argument("--addr7")
    i2.add_argument("--addr8")
    i2.set_defaults(func=v1.cmd_i2c_addr)

    rb = s.add_parser("reg-bits", help="Bitfield mask / decode.")
    rb.add_argument("--width", type=int, default=8, choices=[8, 16, 24, 32, 64])
    rb.add_argument("--msb", type=int, required=True)
    rb.add_argument("--lsb", type=int, required=True)
    rb.add_argument("--value")
    rb.set_defaults(func=v1.cmd_reg_bits)
    return p


def main(argv: list[str] | None = None) -> int:
    v1._configure_stdio_utf8()
    args = build_parser().parse_args(bind_negative_values(sys.argv[1:] if argv is None else argv))
    try:
        parsed = parse_inputs(args)
        for key, value in vars(args).items():
            if isinstance(value, float) and not math.isfinite(value):
                raise ValueError(f"{key} must be finite.")
        res = args.func(args)
        res["parsed_inputs"] = parsed
        output = json.dumps(res, ensure_ascii=False, indent=2, allow_nan=False)
    except (ValueError, ArithmeticError) as exc:
        sys.stderr.write(f"Error: {exc}\n")
        return 1
    sys.stdout.write(output + "\n")
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
