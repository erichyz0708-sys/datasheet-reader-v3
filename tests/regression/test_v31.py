"""Self-contained V3.1 checks. No local corpus or network required."""
import tempfile
import unittest
from pathlib import Path

import fitz

import test_v3
from test_v3 import SCRIPTS, js, run

HW = SCRIPTS / "hw_calc.py"
PDF = SCRIPTS / "pdf_inspect.py"


class Units(unittest.TestCase):
    def test_scaled_and_unicode(self):
        for amp in ("10", "10uA", "10μA", "10µA", "0.01mA", "1e-5A"):
            with self.subTest(amp=amp):
                r = js(HW, "en-divider", "--vin-min", "4V", "--vin-max", "4000mV",
                       "--r-top", "100k", "--i-en-ua", amp, "--tol-pct", "0%")
                self.assertEqual(r["parsed_inputs"]["i_en_A"], 1e-5)
                self.assertEqual(r["parsed_inputs"]["r_top_ohm"], 100000)
                self.assertEqual(r["v_en_max_at_vin_max_V"], 5)

    def test_scale_and_sign(self):
        r = js(HW, "en-divider", "--vin-min", "4", "--vin-max", "4",
               "--r-top", "100ohm", "--i-en-ua", "-10mA", "--tol-pct", "0")
        self.assertEqual(r["parsed_inputs"]["i_en_A"], -0.01)
        self.assertEqual(r["v_en_min_at_vin_min_V"], 3)
        for raw, ohms in [("1mΩ", 0.001), ("1MΩ", 1e6), ("1Mohm", 1e6)]:
            with self.subTest(raw=raw):
                r = js(HW, "rc-filter", "--r-ohm", raw, "--c-nf", "1µF")
                self.assertEqual(r["parsed_inputs"]["r_ohm"], ohms)
                self.assertEqual(r["parsed_inputs"]["c_F"], 1e-6)

    def test_buck_units_match_legacy(self):
        base = ("buck-inductor", "--vin", "24", "--vout", "5", "--iout", "2")
        old = js(HW, *base, "--fsw-khz", "500", "--l-uh", "4.7")
        for freq in ("500kHz", "0.5MHz", "500000Hz"):
            r = js(HW, *base, "--fsw-khz", freq, "--l-uh", "4.7uH")
            self.assertEqual(r, old)
            self.assertEqual(r["parsed_inputs"]["fsw_Hz"], 500000)
            self.assertEqual(r["parsed_inputs"]["l_H"], 4.7e-6)

    def test_refuse_bad_dimensions(self):
        for arg in ("--i-en-ua 10m", "--i-en-ua 5mV", "--r-bot 100MHz",
                    "--r-bot 1KΩ", "--v-on-max 2mA", "--i-en-ua 1e999A"):
            with self.subTest(arg=arg):
                proc = run(HW, "en-divider", "--vin-min", "4", "--vin-max", "4",
                           "--r-top", "100", *arg.split())
                self.assertNotEqual(proc.returncode, 0)
                self.assertFalse(proc.stdout)
                self.assertNotIn("Traceback", proc.stderr)


class Structure(unittest.TestCase):
    def check(self, kind, data):
        return test_v3.StructureCheck._run(self, kind, data)

    S = SCRIPTS / "structure_check.py"

    def test_empty(self):
        for key in ("pins", "regs"):
            self.assertFalse(self.check(key, {})["ok"])

    def test_pin_aliases_and_pad(self):
        for nums, ok in [(["01", 1], False), (["a01", "A1"], False),
                         (["A01", "AB04", "DAP"], True), (["01", "2", "TAB"], True),
                         ([1, 2, "01"], False), ([1, 2, "EPAD"], True),
                         (["A1", "B2", "B3"], False), ([1, 2, 0], False)]:
            with self.subTest(nums=nums):
                data = {"package_pins": 2, "pins": [
                    {"number": n, "name": f"P{i}"} for i, n in enumerate(nums)]}
                self.assertEqual(self.check("pins", data)["ok"], ok)

    def test_partial_reset(self):
        for value, ok in [("0x00", False), ("0xX0", False), ("0xX1", True),
                          ("0bXXXXXXX1", True), ("0x100", False)]:
            reg = {"name": "R", "width": 8, "reset": value, "fields": [
                {"name": "A", "msb": 0, "lsb": 0, "reset": 1},
                {"name": "B", "msb": 7, "lsb": 1}]}
            with self.subTest(value=value):
                self.assertEqual(self.check("regs", {"registers": [reg]})["ok"], ok)


class Pages(unittest.TestCase):
    def setUp(self):
        tmp = tempfile.TemporaryDirectory()
        self.addCleanup(tmp.cleanup)
        self.folder = Path(tmp.name)
        self.pdf = self.folder / "fixture.pdf"
        with fitz.open() as doc:
            p = doc.new_page(width=400, height=500)
            p.insert_text((10, 20), "Company copyright header with more than fifty characters", fontsize=10)
            pix = fitz.Pixmap(fitz.csRGB, fitz.IRect(0, 0, 40, 40), False)
            pix.clear_with(127)
            p.insert_image((10, 50, 390, 480), pixmap=pix)
            p = doc.new_page(width=400, height=500)
            p.insert_text((10, 20), "Ordering information: XR1234 QFN-16 and SOIC-8", fontsize=10)
            p.insert_text((10, 35), "TO-220 from 4.5 V to 28V", fontsize=9)
            p.insert_text((10, 62), "Unless specified, VIN = 12 V", fontsize=9)
            p.insert_text((215, 62), "Other column: VIN = 24 V", fontsize=9)
            for x in (10, 100, 190):
                p.draw_line((x, 70), (x, 130))
            for y in (70, 100, 130):
                p.draw_line((10, y), (190, y))
            for x, y, text in [(15, 90, "Parameter"), (105, 90, "Max"), (15, 120, "EN"), (105, 120, "5 V")]:
                p.insert_text((x, y), text)
            p = doc.new_page(width=400, height=500)
            p.insert_text((10, 20), "This is a vector figure with a long running header only.")
            for i in range(80):
                p.draw_line((15, 45 + i*5), (365, 55 + i*5))
            p = doc.new_page(width=400, height=500)
            p.insert_text((10, 50), "Electrical characteristics (continued) - verify units")
            # Symbol m and W glyphs can appear as plain ASCII in extracted text.
            p.insert_text((10, 80), "mW", fontname="symb")
            doc.save(self.pdf)

    def test_visual_candidates(self):
        r = js(PDF, "scan", str(self.pdf))
        self.assertNotIn(1, r["low_text_pages"])
        self.assertIn(1, r["render_pages"])
        self.assertIn(3, r["render_pages"])
        self.assertIn(2, r["packages"]["QFN-16"])
        self.assertIn(2, r["packages"]["SOIC-8"])
        self.assertIn(2, r["packages"]["TO-220"])
        self.assertNotIn("TO-28V", r["packages"])

    def test_table_context(self):
        args = ("extract", str(self.pdf), "--pages", "2", "--tables")
        ctx = js(PDF, *args)["pages"][0]["table_contexts"][0]
        self.assertIn("VIN = 12 V", str(ctx))
        self.assertNotIn("24 V", str(ctx))
        md = run(PDF, *args, "--format", "md").stdout
        self.assertIn("VIN = 12 V", md.split("#### Table 1")[-1])

    def test_continuation_and_symbol_font_require_review(self):
        scan = js(PDF, "scan", str(self.pdf))
        self.assertIn("symbol_or_encoding_risk", scan["render_reasons"]["4"])
        page = js(PDF, "extract", str(self.pdf), "--tables", "--pages", "4")["pages"][0]
        self.assertIn("continuation", str(page["warnings"]))
        self.assertIn("Symbol font", str(page["warnings"]))

    def test_batch_paths(self):
        r = js(PDF, "render", str(self.pdf), "--out-dir", str(self.folder),
               "--spec", "1@80;1@160;1:0,0,1,0.5@160;1:0,0.5,1,1@160")
        self.assertEqual(len({i["path"] for i in r["images"]}), 4)
        for n, item in enumerate(r["images"], 1):
            self.assertEqual(item["spec_index"], n)
            self.assertEqual(fitz.Pixmap(item["path"]).width, item["width"])
