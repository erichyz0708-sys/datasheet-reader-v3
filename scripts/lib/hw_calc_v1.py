#!/usr/bin/env python3
"""Deterministic hardware engineering calculations for datasheet review and design.

Avoids LLM mental-math mistakes for feedback dividers, buck inductors, thermal
junction temperature, RC filters, I2C 7-bit/8-bit addresses, and register bitfields.
"""

from __future__ import annotations

import argparse
import json
import math
import sys
from typing import Any

# Standard E24 mantissas for nearest practical resistor suggestions
E24_SERIES = [
    1.0, 1.1, 1.2, 1.3, 1.5, 1.6, 1.8, 2.0, 2.2, 2.4, 2.7, 3.0,
    3.3, 3.6, 3.9, 4.3, 4.7, 5.1, 5.6, 6.2, 6.8, 7.5, 8.2, 9.1,
]


def nearest_e24(ohms: float) -> float:
    if ohms <= 0:
        raise ValueError("Resistance must be positive.")
    exp = math.floor(math.log10(ohms))
    candidates = []
    for e in (exp - 1, exp, exp + 1):
        scale = 10.0 ** e
        for m in E24_SERIES:
            candidates.append(m * scale)
    return min(candidates, key=lambda c: abs(c - ohms))


def cmd_fb_divider(args: argparse.Namespace) -> dict[str, Any]:
    """Feedback divider: Vout = Vref * (1 + R1 / R2), where R1 is top and R2 is bottom."""
    vref = args.vref
    if vref <= 0:
        raise ValueError("vref must be positive.")

    if args.r1 is not None and args.r2 is not None:
        if args.r1 < 0 or args.r2 <= 0:
            raise ValueError("r1 must be >= 0 and r2 must be > 0.")
        vout = vref * (1.0 + args.r1 / args.r2)
        i_div_ua = (vout / (args.r1 + args.r2)) * 1e6
        return {
            "mode": "solve_vout",
            "formula": "Vout = Vref * (1 + R1 / R2)",
            "vref_V": vref,
            "r1_ohm": args.r1,
            "r2_ohm": args.r2,
            "vout_V": round(vout, 6),
            "divider_current_uA": round(i_div_ua, 3),
        }

    if args.vout is not None and args.r2 is not None:
        if args.vout < vref or args.r2 <= 0:
            raise ValueError("vout must be >= vref and r2 must be > 0.")
        r1_exact = args.r2 * (args.vout / vref - 1.0)
        r1_e24 = nearest_e24(r1_exact) if r1_exact > 0 else 0.0
        vout_e24 = vref * (1.0 + r1_e24 / args.r2)
        err_pct = ((vout_e24 - args.vout) / args.vout) * 100.0
        return {
            "mode": "solve_r1",
            "formula": "R1 = R2 * (Vout / Vref - 1)",
            "vref_V": vref,
            "target_vout_V": args.vout,
            "r2_ohm": args.r2,
            "r1_exact_ohm": round(r1_exact, 3),
            "r1_nearest_e24_ohm": round(r1_e24, 3),
            "vout_with_e24_V": round(vout_e24, 6),
            "e24_error_pct": round(err_pct, 4),
            "divider_current_uA": round((vout_e24 / (r1_e24 + args.r2)) * 1e6, 3),
        }

    raise ValueError("Provide either (--r1 and --r2) to solve Vout, or (--vout and --r2) to solve R1.")


def cmd_buck_inductor(args: argparse.Namespace) -> dict[str, Any]:
    """Buck converter inductor sizing: L = Vout * (1 - D) / (Fsw * dIL), D = Vout / Vin."""
    vin, vout, fsw_hz, iout = args.vin, args.vout, args.fsw_khz * 1e3, args.iout
    if not (0 < vout < vin):
        raise ValueError("Buck converter requires 0 < Vout < Vin.")
    if fsw_hz <= 0 or iout <= 0:
        raise ValueError("fsw_khz and iout must be positive.")

    duty = vout / vin
    if args.l_uh is not None:
        if args.l_uh <= 0:
            raise ValueError("l_uh must be positive.")
        l_h = args.l_uh * 1e-6
        delta_il = (vout * (1.0 - duty)) / (fsw_hz * l_h)
        ripple_ratio = delta_il / iout
        i_peak = iout + delta_il / 2.0
        i_rms = math.sqrt(iout ** 2 + (delta_il ** 2) / 12.0)
        return {
            "mode": "verify_inductor",
            "formula": "dIL = Vout * (1 - Vout/Vin) / (Fsw * L)",
            "duty_cycle": round(duty, 5),
            "l_uH": args.l_uh,
            "delta_iL_A": round(delta_il, 5),
            "ripple_ratio": round(ripple_ratio, 4),
            "i_peak_A": round(i_peak, 5),
            "i_rms_A": round(i_rms, 5),
            "recommended_isat_min_A": round(i_peak * 1.25, 5),
        }

    if not (0.05 <= args.ripple_ratio <= 1.0):
        raise ValueError("ripple_ratio should typically be in [0.05, 1.0] (e.g. 0.3 for 30%).")
    delta_il = iout * args.ripple_ratio
    l_h = (vout * (1.0 - duty)) / (fsw_hz * delta_il)
    i_peak = iout + delta_il / 2.0
    i_rms = math.sqrt(iout ** 2 + (delta_il ** 2) / 12.0)
    return {
        "mode": "size_inductor",
        "formula": "L = Vout * (1 - Vout/Vin) / (Fsw * Iout * ripple_ratio)",
        "duty_cycle": round(duty, 5),
        "target_ripple_ratio": args.ripple_ratio,
        "target_delta_iL_A": round(delta_il, 5),
        "inductance_uH": round(l_h * 1e6, 4),
        "i_peak_A": round(i_peak, 5),
        "i_rms_A": round(i_rms, 5),
        "recommended_isat_min_A": round(i_peak * 1.25, 5),
    }


def cmd_thermal(args: argparse.Namespace) -> dict[str, Any]:
    """Junction temperature calculation: Tj = Ta + Pd * RthetaJA."""
    if args.theta_ja <= 0:
        raise ValueError("theta_ja must be positive.")
    if args.pd is not None:
        pd = args.pd
    elif args.vin is not None and args.vout is not None and args.iout is not None:
        if args.vin < args.vout or args.iout < 0:
            raise ValueError("For LDO power loss, require Vin >= Vout and Iout >= 0.")
        pd = (args.vin - args.vout) * args.iout + args.vin * (args.iq_ma * 1e-3)
    else:
        raise ValueError("Provide either --pd (watts) or LDO parameters (--vin, --vout, --iout).")

    tj = args.ta + pd * args.theta_ja
    margin = args.tj_max - tj
    pd_max = max(0.0, (args.tj_max - args.ta) / args.theta_ja)
    status = "PASS" if margin >= 15.0 else ("MARGINAL" if margin >= 0.0 else "FAIL_OVER_TJ_MAX")
    return {
        "formula": "Tj = Ta + Pd * RthetaJA",
        "ta_C": args.ta,
        "pd_W": round(pd, 5),
        "theta_ja_C_per_W": args.theta_ja,
        "tj_C": round(tj, 3),
        "tj_max_C": args.tj_max,
        "margin_C": round(margin, 3),
        "pd_max_at_ta_W": round(pd_max, 5),
        "status": status,
    }


def cmd_rc_filter(args: argparse.Namespace) -> dict[str, Any]:
    """First-order RC low-pass filter: fc = 1 / (2 * pi * R * C)."""
    if args.r_ohm <= 0 or args.c_nf <= 0:
        raise ValueError("r_ohm and c_nf must be positive.")
    c_f = args.c_nf * 1e-9
    tau_s = args.r_ohm * c_f
    fc_hz = 1.0 / (2.0 * math.pi * tau_s)
    return {
        "formula": "fc = 1 / (2 * pi * R * C)",
        "r_ohm": args.r_ohm,
        "c_nF": args.c_nf,
        "tau_us": round(tau_s * 1e6, 5),
        "fc_Hz": round(fc_hz, 4),
        "fc_kHz": round(fc_hz / 1e3, 6),
    }


def cmd_i2c_addr(args: argparse.Namespace) -> dict[str, Any]:
    """Convert between 7-bit I2C address and 8-bit Write/Read bus bytes."""
    if args.addr7 is not None:
        a7 = int(args.addr7, 0)
        if not (0x00 <= a7 <= 0x7F):
            raise ValueError(f"7-bit I2C address must be in 0x00..0x7F, got 0x{a7:X}")
        w8 = a7 << 1
        r8 = w8 | 1
    elif args.addr8 is not None:
        a8 = int(args.addr8, 0)
        if not (0x00 <= a8 <= 0xFF):
            raise ValueError(f"8-bit I2C byte must be in 0x00..0xFF, got 0x{a8:X}")
        a7 = a8 >> 1
        w8 = a8 & 0xFE
        r8 = w8 | 1
    else:
        raise ValueError("Provide either --addr7 or --addr8.")

    reserved_note = ""
    if a7 <= 0x07 or a7 >= 0x78:
        reserved_note = "Note: falls within I2C specification reserved address space (0x00-0x07 or 0x78-0x7F)."

    return {
        "addr_7bit_hex": f"0x{a7:02X}",
        "addr_7bit_bin": f"0b{a7:07b}",
        "write_8bit_hex": f"0x{w8:02X}",
        "read_8bit_hex": f"0x{r8:02X}",
        "note": reserved_note,
    }


def cmd_reg_bits(args: argparse.Namespace) -> dict[str, Any]:
    """Extract a bitfield [msb:lsb] from a register value or compute mask."""
    if args.lsb < 0 or args.msb < args.lsb or args.msb >= args.width:
        raise ValueError(f"Invalid bitfield [{args.msb}:{args.lsb}] for {args.width}-bit register.")
    bit_width = args.msb - args.lsb + 1
    unshifted_mask = (1 << bit_width) - 1
    mask = unshifted_mask << args.lsb
    res: dict[str, Any] = {
        "width": args.width,
        "msb": args.msb,
        "lsb": args.lsb,
        "bit_width": bit_width,
        "mask_hex": f"0x{mask:0{max(2, args.width // 4)}X}",
        "mask_bin": f"0b{mask:0{args.width}b}",
    }
    if args.value is not None:
        val = int(args.value, 0)
        extracted = (val >> args.lsb) & unshifted_mask
        res["register_value_hex"] = f"0x{val:X}"
        res["extracted_dec"] = extracted
        res["extracted_hex"] = f"0x{extracted:X}"
        res["extracted_bin"] = f"0b{extracted:0{bit_width}b}"
    return res


def build_parser() -> argparse.ArgumentParser:
    parser = argparse.ArgumentParser(description="Deterministic hardware engineering calculator.")
    sub = parser.add_subparsers(dest="command", required=True)

    p_fb = sub.add_parser("fb-divider", help="Feedback resistor divider Vout or R1 calculation.")
    p_fb.add_argument("--vref", type=float, required=True, help="Reference voltage Vref in Volts.")
    p_fb.add_argument("--vout", type=float, help="Target output voltage in Volts (when solving R1).")
    p_fb.add_argument("--r1", type=float, help="Top feedback resistor in Ohms.")
    p_fb.add_argument("--r2", type=float, required=True, help="Bottom feedback resistor in Ohms.")
    p_fb.set_defaults(func=cmd_fb_divider)

    p_buck = sub.add_parser("buck-inductor", help="Buck converter inductor sizing or ripple verification.")
    p_buck.add_argument("--vin", type=float, required=True, help="Input voltage Vin (V).")
    p_buck.add_argument("--vout", type=float, required=True, help="Output voltage Vout (V).")
    p_buck.add_argument("--fsw-khz", type=float, required=True, help="Switching frequency (kHz).")
    p_buck.add_argument("--iout", type=float, required=True, help="Output load current (A).")
    p_buck.add_argument("--ripple-ratio", type=float, default=0.3, help="Target dIL/Iout ratio (default: 0.3).")
    p_buck.add_argument("--l-uh", type=float, help="Existing inductor value in uH (switches to verification mode).")
    p_buck.set_defaults(func=cmd_buck_inductor)

    p_th = sub.add_parser("thermal", help="Junction temperature Tj = Ta + Pd * RthetaJA.")
    p_th.add_argument("--ta", type=float, required=True, help="Ambient temperature Ta (deg C).")
    p_th.add_argument("--theta-ja", type=float, required=True, help="Thermal resistance RthetaJA (deg C/W).")
    p_th.add_argument("--tj-max", type=float, default=125.0, help="Max allowed Tj (deg C, default: 125).")
    p_th.add_argument("--pd", type=float, help="Power dissipation Pd (W). Omit if using LDO --vin/--vout/--iout.")
    p_th.add_argument("--vin", type=float, help="LDO input voltage (V).")
    p_th.add_argument("--vout", type=float, help="LDO output voltage (V).")
    p_th.add_argument("--iout", type=float, help="LDO load current (A).")
    p_th.add_argument("--iq-ma", type=float, default=0.0, help="LDO quiescent current Iq (mA, default: 0).")
    p_th.set_defaults(func=cmd_thermal)

    p_rc = sub.add_parser("rc-filter", help="First-order RC low-pass filter cutoff frequency.")
    p_rc.add_argument("--r-ohm", type=float, required=True, help="Resistance in Ohms.")
    p_rc.add_argument("--c-nf", type=float, required=True, help="Capacitance in nanoFarads (nF).")
    p_rc.set_defaults(func=cmd_rc_filter)

    p_i2c = sub.add_parser("i2c-addr", help="Convert between 7-bit I2C address and 8-bit W/R addresses.")
    p_i2c.add_argument("--addr7", help="7-bit I2C address (e.g. 0x48).")
    p_i2c.add_argument("--addr8", help="8-bit I2C address byte (e.g. 0x90 or 0x91).")
    p_i2c.set_defaults(func=cmd_i2c_addr)

    p_reg = sub.add_parser("reg-bits", help="Compute bitfield mask and extract value from register.")
    p_reg.add_argument("--width", type=int, default=8, choices=[8, 16, 24, 32, 64], help="Register bit width (default: 8).")
    p_reg.add_argument("--msb", type=int, required=True, help="Most significant bit index (inclusive).")
    p_reg.add_argument("--lsb", type=int, required=True, help="Least significant bit index (inclusive).")
    p_reg.add_argument("--value", help="Optional register value (hex/dec/bin) to decode.")
    p_reg.set_defaults(func=cmd_reg_bits)

    return parser


def _configure_stdio_utf8() -> None:
    for stream_name in ("stdout", "stderr"):
        stream = getattr(sys, stream_name, None)
        if stream is not None and hasattr(stream, "reconfigure"):
            try:
                stream.reconfigure(encoding="utf-8", errors="replace")
            except Exception:
                pass


def main(argv: list[str] | None = None) -> int:
    _configure_stdio_utf8()
    parser = build_parser()
    args = parser.parse_args(argv)
    try:
        res = args.func(args)
    except ValueError as exc:
        sys.stderr.write(f"Error: {exc}\n")
        return 1
    sys.stdout.write(json.dumps(res, ensure_ascii=False, indent=2) + "\n")
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
