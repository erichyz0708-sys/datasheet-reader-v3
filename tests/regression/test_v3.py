#!/usr/bin/env python3
"""V3 regression tests.  Run:  python -B tests/regression/test_v3.py

1. scripts/lib/* are byte-identical to the V1.4 originals (when V1 is present).
2. V3 pdf_inspect passthrough commands produce exactly the V1 output.
3. New batch commands (scan / find / render --spec) work.
4. hw_calc numbers, and the two removed rule-of-thumb outputs stay removed.
5. structure_check catches duplicates / overlaps / reset mismatch.
6. Skill integrity: referenced files exist; knowledge files do not name the
   comparison-test chips (keeps the A/B experiment clean).
"""

from __future__ import annotations

import hashlib
import json
import re
import subprocess
import sys
import tempfile
import unittest
from pathlib import Path

import fitz

ROOT = Path(__file__).resolve().parents[2]
SCRIPTS = ROOT / "scripts"
LIB = SCRIPTS / "lib"
V1_SCRIPTS = ROOT.parent / "datasheet-reader" / "scripts"
CORPUS = [
    ROOT.parent / "benchmarks" / "holdout-pdfs" / "MPS_MP1584EN.pdf",
    ROOT.parent / "golden-test-pdfs" / "TI_TPS54302.pdf",
    ROOT.parent / "blind-test-pdfs" / "ST_STM32G030x6_x8.pdf",
]
TEST_CHIPS = ["MP1584", "IRLZ44", "CH32V203", "CH32V20"]


def run(script: Path, *args: str) -> subprocess.CompletedProcess[str]:
    return subprocess.run([sys.executable, "-B", str(script), *args], capture_output=True, text=True, encoding="utf-8")


def js(script: Path, *args: str) -> dict:
    r = run(script, *args)
    if r.returncode not in (0, 2):
        raise AssertionError(f"{script.name} {args} failed: {r.stderr}")
    return json.loads(r.stdout)


def sha(p: Path) -> str:
    return hashlib.sha256(p.read_bytes()).hexdigest()


def build_pdf(path: Path) -> None:
    doc = fitz.open()
    p1 = doc.new_page()
    p1.insert_text((72, 72), "XR9000 Buck Converter   Rev. B   March 2021   SLVS999B", fontsize=11)
    p1.insert_text((72, 100), "Ordering Information: XR9000DDCR SOT-23-6", fontsize=10)
    p2 = doc.new_page()
    p2.insert_text((72, 72), "Absolute Maximum Ratings", fontsize=12)
    p2.insert_text((72, 100), "VIN  -0.3  30  V", fontsize=10)
    p2.insert_text((72, 116), "EN   -0.3  6   V (1)", fontsize=10)
    p2.insert_text((72, 140), "Recommended Operating Conditions", fontsize=12)
    p2.insert_text((72, 700), "(1) EN may be connected to VIN through a resistor.", fontsize=8)
    p3 = doc.new_page()
    p3.insert_text((72, 72), "Pin Functions", fontsize=12)
    p3.insert_text((72, 100), "1 BST   2 GND   3 FB   4 EN   5 VIN   6 SW", fontsize=10)
    p3.insert_text((72, 140), "Typical Application", fontsize=12)
    doc.save(path)


class LibIdentity(unittest.TestCase):
    def test_lib_matches_v1(self):
        if not V1_SCRIPTS.exists():
            self.skipTest("V1 not present")
        pairs = {
            "pdf_inspect_v1.py": "pdf_inspect.py",
            "pdf_layout.py": "pdf_layout.py",
            "table_model.py": "table_model.py",
            "hw_calc_v1.py": "hw_calc.py",
        }
        for mine, orig in pairs.items():
            self.assertEqual(sha(LIB / mine), sha(V1_SCRIPTS / orig), mine)


class PdfInspect(unittest.TestCase):
    @classmethod
    def setUpClass(cls):
        cls.tmp = tempfile.TemporaryDirectory()
        cls.pdf = Path(cls.tmp.name) / "synthetic.pdf"
        build_pdf(cls.pdf)
        cls.pdfs = [cls.pdf] + [p for p in CORPUS if p.exists()]

    @classmethod
    def tearDownClass(cls):
        cls.tmp.cleanup()

    def _parity(self, *args: str):
        legacy = ["--legacy-tables"] if args[0] == "extract" else []
        a = run(SCRIPTS / "pdf_inspect.py", *args, *legacy)
        b = run(LIB / "pdf_inspect_v1.py", *args)
        self.assertEqual(a.returncode, b.returncode, args)
        self.assertEqual(a.stdout, b.stdout, args)

    def test_passthrough_parity(self):
        for pdf in self.pdfs:
            with self.subTest(pdf=pdf.name):
                self._parity("summary", str(pdf))
                self._parity("search", str(pdf), "-p", "absolute maximum|EN\\b", "-i")
                self._parity("extract", str(pdf), "--pages", "1-2", "--tables")
                self._parity("extract", str(pdf), "--pages", "2", "--tables", "--format", "md")

    def test_render_plain_parity(self):
        with tempfile.TemporaryDirectory() as d1, tempfile.TemporaryDirectory() as d2:
            a = js(SCRIPTS / "pdf_inspect.py", "render", str(self.pdf), "--pages", "2", "--out-dir", d1)
            b = js(LIB / "pdf_inspect_v1.py", "render", str(self.pdf), "--pages", "2", "--out-dir", d2)
            self.assertEqual(Path(a["images"][0]["path"]).read_bytes(), Path(b["images"][0]["path"]).read_bytes())

    def test_scan(self):
        r = js(SCRIPTS / "pdf_inspect.py", "scan", str(self.pdf))
        self.assertEqual(r["page_count"], 3)
        self.assertIn(2, r["section_map"]["abs_max"])
        self.assertIn(3, r["section_map"]["pin_functions"])
        self.assertIn(3, r["section_map"]["typical_application"])
        self.assertTrue(any("SLVS999B" in x or "Rev. B" in x for x in r["identifiers"]))

    def test_find_multi(self):
        r = js(SCRIPTS / "pdf_inspect.py", "find", str(self.pdf), "-i", "-p", "absolute maximum", "-p", "\\bEN\\b")
        self.assertEqual(r["results"][0]["pages"], [2])
        self.assertEqual(sorted(r["results"][1]["pages"]), [2, 3])

    def test_render_spec(self):
        with tempfile.TemporaryDirectory() as d:
            r = js(SCRIPTS / "pdf_inspect.py", "render", str(self.pdf), "--spec", "1;2:0,0,1,0.5@150;2:0,0.5,1,1", "--out-dir", d)
            self.assertEqual(r["rendered_count"], 3)
            paths = [i["path"] for i in r["images"]]
            self.assertEqual(len(set(paths)), 3)
            self.assertTrue(all(Path(p).exists() for p in paths))

    def test_scan_real_corpus(self):
        if not self.pdfs[1:]:
            self.skipTest("Optional local PDF corpus not present")
        for pdf in self.pdfs[1:]:
            with self.subTest(pdf=pdf.name):
                r = js(SCRIPTS / "pdf_inspect.py", "scan", str(pdf))
                self.assertIn("abs_max", r["section_map"])
                self.assertIn("electrical", r["section_map"])


class HwCalc(unittest.TestCase):
    H = SCRIPTS / "hw_calc.py"

    def test_fb_divider_range(self):
        r = js(self.H, "fb-divider", "--vref", "0.8", "--r1", "52.3e3", "--r2", "10e3", "--vref-tol-pct", "2", "--r-tol-pct", "1")
        self.assertAlmostEqual(r["vout_V"], 0.8 * (1 + 5.23), places=4)
        lo, hi = r["vout_range_V"]
        self.assertLess(lo, r["vout_V"])
        self.assertGreater(hi, r["vout_V"])

    def test_buck_inductor_no_rule_of_thumb(self):
        r = js(self.H, "buck-inductor", "--vin", "24", "--vout", "5", "--fsw-khz", "500", "--iout", "2", "--l-uh", "10")
        self.assertNotIn("recommended_isat_min_A", r)
        self.assertAlmostEqual(r["delta_iL_A"], 5 * (1 - 5 / 24) / (500e3 * 10e-6), places=4)

    def test_thermal_no_status(self):
        r = js(self.H, "thermal", "--ta", "60", "--theta-ja", "100", "--pd", "0.5", "--tj-max", "125")
        self.assertNotIn("status", r)
        self.assertEqual(r["tj_C"], 110.0)
        self.assertFalse(r["over_tj_max"])

    def test_en_divider(self):
        direct = js(self.H, "en-divider", "--vin-min", "10", "--vin-max", "24", "--r-top", "0", "--v-en-abs-max", "6")
        self.assertEqual(direct["v_en_max_at_vin_max_V"], 24)
        self.assertFalse(direct["within_en_abs_max"])
        div = js(self.H, "en-divider", "--vin-min", "10", "--vin-max", "24", "--r-top", "100e3", "--r-bot", "20e3",
                 "--tol-pct", "1", "--v-on-max", "1.4", "--v-en-abs-max", "6")
        self.assertTrue(div["turns_on_at_vin_min"])
        self.assertTrue(div["within_en_abs_max"])
        self.assertAlmostEqual(div["v_en_max_at_vin_max_V"], 24 * 20.2 / (99 + 20.2), places=3)

    def test_buck_duty(self):
        r = js(self.H, "buck-duty", "--vin-min", "12", "--vin-max", "28", "--vout", "1.2", "--fsw-khz", "1500", "--ton-min-ns", "100")
        self.assertAlmostEqual(r["ton_needed_at_vin_max_ns"], 1.2 / 28 / 1.5e6 * 1e9, places=1)
        self.assertFalse(r["ton_min_ok"])

    def test_mosfet_and_ldo(self):
        m = js(self.H, "mosfet-cond", "--id-rms", "5", "--rds-mohm", "25", "--rds-hot-factor", "1.5", "--theta", "62", "--ta", "40")
        self.assertAlmostEqual(m["p_total_W"], 25 * 0.025 * 1.5, places=4)
        self.assertAlmostEqual(m["tj_C"], 40 + 0.9375 * 62, places=2)
        l = js(self.H, "ldo-headroom", "--vin-min", "4.5", "--vout-max", "3.36", "--vdo-max", "1.3")
        self.assertFalse(l["dropout_ok"])

    def test_v1_passthrough_cmds(self):
        self.assertEqual(js(self.H, "i2c-addr", "--addr7", "0x20")["write_8bit_hex"], "0x40")
        self.assertEqual(js(self.H, "reg-bits", "--msb", "5", "--lsb", "3", "--value", "0x28")["extracted_dec"], 5)

    def test_en_pullup_source_sink_and_zero(self):
        for current, lo, hi in [(10, 4.9, 5.1), (-10, 2.9, 3.1), (0, 4, 4)]:
            with self.subTest(current=current):
                r = js(self.H, "en-divider", "--vin-min", "4", "--vin-max", "4",
                       "--r-top", "100000", "--tol-pct", "10", "--i-en-ua", str(current),
                       "--v-en-abs-max", "5", "--v-en-rec-max", "4.95", "--v-on-max", "5")
                self.assertEqual(r["v_en_min_at_vin_min_V"], lo)
                self.assertEqual(r["v_en_max_at_vin_max_V"], hi)
                self.assertEqual(r["within_en_abs_max"], hi <= 5)
                self.assertEqual(r["within_en_recommended_max"], hi <= 4.95)
                self.assertEqual(r["turns_on_at_vin_min"], lo >= 5)

    def test_feedback_sizing_honors_tolerance_on_selected_part(self):
        r = js(self.H, "fb-divider", "--vref", "0.8", "--vout", "3.3", "--r2", "10000",
               "--r-tol-pct", "1", "--vref-tol-pct", "2")
        self.assertEqual(r["r1_nearest_e24_ohm"], 30000)
        lo, hi = r["vout_range_V"]
        self.assertAlmostEqual(lo, 0.784 * (1 + 29700 / 10100))
        self.assertAlmostEqual(hi, 0.816 * (1 + 30300 / 9900))
        self.assertIn("E24", r["tolerance_assumption"])

    def test_buck_valley_and_ccm_boundary(self):
        for current, valley in [("1", 0.75), ("0.25", 0), ("0.1", -0.15)]:
            with self.subTest(current=current):
                r = js(self.H, "buck-inductor", "--vin", "10", "--vout", "5",
                       "--iout", current, "--fsw-khz", "500", "--l-uh", "10")
                self.assertAlmostEqual(r["i_valley_A"], valley)
                self.assertEqual(r["positive_valley"], valley > 0)

    def test_mosfet_cond_loss_increases_with_current(self):
        results = [js(self.H, "mosfet-cond", "--id-rms", amps, "--rds-mohm", "25",
                      "--theta", "40", "--ta", "25", "--tj-max", "125")
                   for amps in ("10", "10.00001")]
        at_limit, over = results
        self.assertEqual(at_limit["tj_C"], 125)
        self.assertFalse(at_limit["over_tj_max"])
        self.assertGreater(over["tj_C"], 125)
        self.assertTrue(over["over_tj_max"])

    def test_en_divider_bias_reverses_resistor_extremes(self):
        # At high source current, increasing the top resistor raises VEN.
        r = js(self.H, "en-divider", "--vin-min", "1", "--vin-max", "1",
               "--r-top", "100000", "--r-bot", "100000", "--tol-pct", "10",
               "--i-en-ua", "20", "--v-en-abs-max", "1.58")
        self.assertAlmostEqual(r["v_en_min_at_vin_min_V"], 1.4)
        self.assertAlmostEqual(r["v_en_max_at_vin_max_V"], 1.6)
        self.assertFalse(r["within_en_abs_max"])

    def test_ldo_boundary_and_real_shortfall(self):
        for vin, vout, ok in [("3.3", "3.1", True), ("3.5", "3.3", True),
                              ("3.299999", "3.1", False), ("3.300001", "3.1", True)]:
            with self.subTest(vin=vin):
                r = js(self.H, "ldo-headroom", "--vin-min", vin, "--vout-max", vout,
                       "--vdo-max", "0.2")
                self.assertEqual(r["dropout_ok"], ok)
                self.assertEqual(r["margin_V"] >= 0, ok)

    def test_buck_exact_off_time(self):
        for off, ok in [("200", True), ("200.00001", False)]:
            r = js(self.H, "buck-duty", "--vin-min", "5", "--vin-max", "5",
                   "--vout", "4", "--fsw-khz", "1000", "--toff-min-ns", off)
            self.assertEqual(r["toff_min_ok"], ok)
            self.assertEqual(r["toff_margin_ns"] >= 0, ok)

    def test_thermal_compare_before_rounding(self):
        for load in [("--pd", "1.000004"), ("--vin", "4", "--vout", "3", "--iout", "1.000004")]:
            r = js(self.H, "thermal", "--ta", "25", "--theta-ja", "100", "--tj-max", "125", *load)
            self.assertTrue(r["over_tj_max"])
            self.assertGreater(r["tj_C"], 125)
            self.assertLess(r["margin_C"], 0)

    def test_invalid_electrical_inputs_are_rejected(self):
        for args in [
            "en-divider --vin-min 5 --vin-max 4 --r-top 1000",
            "en-divider --vin-min 4 --vin-max 4 --r-top -1",
            "en-divider --vin-min 4 --vin-max 4 --r-top 100 --r-bot 0 --v-on-typ 1",
            "en-divider --vin-min 4 --vin-max 4 --r-top 100 --tol-pct 100",
            "fb-divider --vref 1 --r1 1 --r2 1 --r-tol-pct 100",
            "ldo-headroom --vin-min 3 --vout-max 3 --vdo-max -0.2",
            "buck-duty --vin-min 5 --vin-max 5 --vout 4 --fsw-khz 500 --vdrop 2",
            "thermal --ta 25 --theta-ja 50 --pd -1",
            "mosfet-cond --id-rms 2 --rds-mohm -5",
            "rc-filter --r-ohm nan --c-nf 1",
        ]:
            with self.subTest(args=args):
                result = run(self.H, *args.split())
                self.assertNotEqual(result.returncode, 0)
                self.assertNotIn("Traceback", result.stderr)
                self.assertFalse(result.stdout)


class StructureCheck(unittest.TestCase):
    S = SCRIPTS / "structure_check.py"

    def _run(self, kind: str, data: dict) -> dict:
        with tempfile.TemporaryDirectory() as folder:
            src = Path(folder) / "input.json"
            src.write_text(json.dumps(data), encoding="utf-8")
            return js(self.S, kind, str(src))

    def test_pins(self):
        ok = self._run("pins", {"package_pins": 4, "pins": [{"number": i, "name": n} for i, n in
                                                           [(1, "VDD"), (2, "PA0"), (3, "VDD"), (4, "VSS")]]})
        self.assertTrue(ok["ok"], ok)
        bad = self._run("pins", {"package_pins": 4, "pins": [{"number": 1, "name": "PA0"}, {"number": 1, "name": "PA1"},
                                                            {"number": 3, "name": "PA1"}]})
        self.assertFalse(bad["ok"])
        self.assertEqual(len(bad["issues"]), 3)

    def test_regs(self):
        good = {"registers": [{"name": "CTRL", "width": 8, "reset": "0x05", "fields": [
            {"name": "EN", "msb": 0, "lsb": 0, "reset": "1"}, {"name": "MODE", "msb": 2, "lsb": 1, "reset": "0b10"},
            {"name": "RSVD", "msb": 7, "lsb": 3, "reset": "0"}]}]}
        self.assertTrue(self._run("regs", good)["ok"])
        bad = {"registers": [{"name": "CTRL", "width": 8, "reset": "0xFF", "fields": [
            {"name": "A", "msb": 3, "lsb": 0, "reset": "0"}, {"name": "B", "msb": 4, "lsb": 3, "reset": "0"}]}]}
        issues = self._run("regs", bad)["registers"][0]["issues"]
        self.assertTrue(any("claimed by" in i for i in issues))
        self.assertTrue(any("undocumented" in i for i in issues))


class Integrity(unittest.TestCase):
    def test_referenced_files_exist(self):
        text = (ROOT / "SKILL.md").read_text(encoding="utf-8")
        for ref in set(re.findall(r"`((?:knowledge|references|scripts)/[\w./-]+\.(?:md|py))`", text)):
            self.assertTrue((ROOT / ref).exists(), ref)

    def test_knowledge_has_no_test_chip_names(self):
        for f in list((ROOT / "knowledge").glob("*.md")) + list((ROOT / "references").glob("*.md")) + [ROOT / "SKILL.md"]:
            t = f.read_text(encoding="utf-8").upper()
            for chip in TEST_CHIPS:
                self.assertNotIn(chip, t, f"{f.name} mentions test chip {chip}")

    def test_six_knowledge_files(self):
        names = {p.stem for p in (ROOT / "knowledge").glob("*.md")}
        self.assertEqual(names, {"buck", "ldo", "mosfet", "opamp", "mcu", "digital-interface"})


if __name__ == "__main__":
    unittest.main(verbosity=1)
