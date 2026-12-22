"""Self-contained V3.1.1 defect-fix checks. No local corpus or network required."""
import json
import tempfile
import unittest
from pathlib import Path

import fitz

from test_v3 import SCRIPTS, js, run

PDF = SCRIPTS / "pdf_inspect.py"
STRUCT = SCRIPTS / "structure_check.py"


class EmptyPinsShortCircuit(unittest.TestCase):
    def test_empty_pins_with_package_size_short_circuits(self):
        with tempfile.TemporaryDirectory() as folder:
            src = Path(folder) / "empty.json"
            src.write_text(json.dumps({"package_pins": 30, "pins": []}), encoding="utf-8")
            proc = run(STRUCT, "pins", str(src))
            self.assertEqual(proc.returncode, 2)
            res = json.loads(proc.stdout)
            self.assertFalse(res["ok"])
            self.assertEqual(res["pin_count"], 0)
            self.assertEqual(res["issues"], ["no pins to check"])


class PackageAndTocAndVectors(unittest.TestCase):
    def setUp(self):
        tmp = tempfile.TemporaryDirectory()
        self.addCleanup(tmp.cleanup)
        self.folder = Path(tmp.name)

    def _make_pdf(self, name: str, builder) -> Path:
        path = self.folder / name
        with fitz.open() as doc:
            builder(doc)
            doc.save(path)
        return path

    def test_wlp_bga_package_detection(self):
        def build(doc):
            p = doc.new_page(width=500, height=500)
            p.insert_text((20, 40), "Packages: 30-Bump WLP, 30 WLP, WLCSP-16, CSP-12")
            p.insert_text((20, 60), "Also DSBGA-9, FBGA-256, LFBGA-144, TFBGA-64, uBGA-49, BGA-48")
            p.insert_text((20, 80), "Range 4.5 V to 28V check")

        pdf = self._make_pdf("pkgs.pdf", build)
        pkgs = js(PDF, "scan", str(pdf))["packages"]
        for expected in (
            "30-BUMP-WLP",
            "30-WLP",
            "WLCSP-16",
            "CSP-12",
            "DSBGA-9",
            "FBGA-256",
            "LFBGA-144",
            "TFBGA-64",
            "UBGA-49",
            "BGA-48",
        ):
            self.assertIn(expected, pkgs)
        self.assertNotIn("TO-28V", pkgs)

    def test_heuristic_toc_filters_noise_headings(self):
        def build(doc):
            p1 = doc.new_page(width=400, height=400)
            p1.insert_text((20, 40), "1.2 Electrical Characteristics")
            p1.insert_text((20, 70), "4.2 VIN_LDO")
            p1.insert_text((20, 100), "5.5 V")
            p1.insert_text((20, 130), "3 Output Channels")

        pdf = self._make_pdf("toc_noise.pdf", build)
        scan = js(PDF, "scan", str(pdf))
        titles = [e["t"] for e in scan["toc"]]
        self.assertIn("1.2 Electrical Characteristics", titles)
        self.assertNotIn("4.2 VIN_LDO", titles)
        self.assertNotIn("5.5 V", titles)
        self.assertNotIn("3 Output Channels", titles)

    def test_heuristic_toc_prefers_dot_leader_page(self):
        def build(doc):
            p1 = doc.new_page(width=500, height=400)
            p1.insert_text((20, 40), "TABLE OF CONTENTS")
            p1.insert_text((20, 70), "General Description . . . . . . . . . 1")
            p1.insert_text((20, 90), "On/Off Controller . . . . . . . . . . 2")
            p2 = doc.new_page(width=500, height=400)
            p2.insert_text((20, 40), "4.2 VIN_LDO")
            p2.insert_text((20, 70), "3 Output Channels")

        pdf = self._make_pdf("toc_real.pdf", build)
        scan = js(PDF, "scan", str(pdf))
        self.assertEqual(scan["toc_source"], "heuristic_toc")
        titles = [e["t"] for e in scan["toc"]]
        self.assertEqual(titles, ["General Description", "On/Off Controller"])
        ext = js(PDF, "extract", str(pdf), "--pages", "2", "--tables")
        self.assertEqual(ext["pages"][0]["section_hint"], "On/Off Controller")

    def test_dense_vectors_ignores_axis_aligned_table_grid(self):
        def build(doc):
            p1 = doc.new_page(width=400, height=600)
            p1.insert_text((10, 20), "Plain electrical table with many axis-aligned rules")
            for i in range(60):
                y = 65 + i * 7
                p1.draw_line((15, y), (380, y))
            for i in range(45):
                x = 15 + i * 8
                p1.draw_line((x, 65), (x, 480))
            p2 = doc.new_page(width=400, height=600)
            p2.insert_text((10, 20), "Vector plot with diagonal segments")
            for i in range(70):
                p2.draw_line((15, 65 + i * 6), (365, 80 + i * 6))

        pdf = self._make_pdf("vectors.pdf", build)
        scan = js(PDF, "scan", str(pdf))
        self.assertNotIn(1, scan["render_pages"])
        self.assertIn(2, scan["render_pages"])


class TablesAndOverlines(unittest.TestCase):
    def setUp(self):
        tmp = tempfile.TemporaryDirectory()
        self.addCleanup(tmp.cleanup)
        self.folder = Path(tmp.name)

    def _draw_grid(self, page, x_lines, y_lines):
        for x in x_lines:
            page.draw_line((x, y_lines[0]), (x, y_lines[-1]))
        for y in y_lines:
            page.draw_line((x_lines[0], y), (x_lines[-1], y))

    def test_suspect_merged_columns_flag(self):
        path = self.folder / "merged.pdf"
        with fitz.open() as doc:
            p = doc.new_page(width=450, height=400)
            self._draw_grid(p, (20, 140, 290, 360), (40, 70, 100))
            p.insert_text((25, 60), "PARAMETER")
            p.insert_text((145, 60), "MIN TYP MAX")
            p.insert_text((295, 60), "UNITS")
            p.insert_text((25, 90), "VTH")
            p.insert_text((145, 90), "1.0 1.2 1.4")
            p.insert_text((295, 90), "V")

            self._draw_grid(p, (20, 140, 220, 300), (180, 210, 240))
            p.insert_text((25, 200), "PARAM")
            p.insert_text((145, 200), "TYP")
            p.insert_text((225, 200), "MAX")
            p.insert_text((25, 230), "IQ")
            p.insert_text((145, 230), "1.0")
            p.insert_text((225, 230), "2.0")
            doc.save(path)

        res = js(PDF, "extract", str(path), "--pages", "1", "--tables")["pages"][0]
        self.assertTrue(res["table_contexts"][0]["suspect_merged_columns"])
        self.assertFalse(res["table_contexts"][1]["suspect_merged_columns"])
        self.assertTrue(any("merged columns" in w for w in res["warnings"]))
        md = run(PDF, "extract", str(path), "--pages", "1", "--tables", "--format", "md").stdout
        self.assertIn("suspect merged columns", md)

    def test_table_context_truncates_at_previous_table_bottom(self):
        path = self.folder / "stacked.pdf"
        with fitz.open() as doc:
            p = doc.new_page(width=450, height=400)
            self._draw_grid(p, (20, 180, 340), (40, 70, 100))
            p.insert_text((25, 60), "PARAM")
            p.insert_text((185, 60), "VALUE")
            p.insert_text((25, 90), "LEAK_ROW")
            p.insert_text((185, 90), "VIN = 12 V")

            p.insert_text((20, 130), "Table 2 (unless specified, TA = 25C)")

            self._draw_grid(p, (20, 180, 340), (145, 175, 205))
            p.insert_text((25, 165), "PART")
            p.insert_text((185, 165), "L")
            p.insert_text((25, 195), "ABC")
            p.insert_text((185, 195), "2.2")
            doc.save(path)

        ctxs = js(PDF, "extract", str(path), "--pages", "1", "--tables")["pages"][0]["table_contexts"]
        nearby = " ".join(ctxs[1]["preceding_lines"])
        self.assertNotIn("LEAK_ROW", nearby)
        self.assertNotIn("VIN = 12 V", nearby)
        self.assertIn("Table 2", nearby)

    def test_overline_hints_filter_boxes_polygons_wires_and_bad_ratio(self):
        path = self.folder / "overlines.pdf"
        with fitz.open() as doc:
            p = doc.new_page(width=450, height=300)
            # 1) True isolated overline above RST -> KEEP
            p.insert_text((40, 60), "RST", fontsize=10)
            t_rect = p.search_for("RST")[0]
            p.draw_line((t_rect.x0, t_rect.y0 - 0.5), (t_rect.x1, t_rect.y0 - 0.5))

            # 2) Closed rectangle enclosing GPIO -> DROP
            p.insert_text((40, 110), "GPIO", fontsize=10)
            g_rect = p.search_for("GPIO")[0]
            p.draw_rect(fitz.Rect(g_rect.x0 - 1, g_rect.y0 - 0.5, g_rect.x1 + 1, g_rect.y1 + 2))

            # 3) Angled polygon touching bar endpoints above SYS -> DROP
            p.insert_text((40, 160), "SYS", fontsize=10)
            s_rect = p.search_for("SYS")[0]
            p.draw_line((s_rect.x0, s_rect.y0 - 0.5), (s_rect.x1, s_rect.y0 - 0.5))
            p.draw_line((s_rect.x0, s_rect.y0 - 0.5), (s_rect.x0 - 4, s_rect.y0 + 5))
            p.draw_line((s_rect.x1, s_rect.y0 - 0.5), (s_rect.x1 + 4, s_rect.y0 + 5))

            # 4) Long wire extending beyond CLK -> DROP
            p.insert_text((160, 60), "CLK", fontsize=10)
            c_rect = p.search_for("CLK")[0]
            p.draw_line((c_rect.x0 - 2, c_rect.y0 - 0.5), (c_rect.x1 + 40, c_rect.y0 - 0.5))

            # Direct width-ratio check (<0.6x and >1.4x dropped)
            import sys
            sys.path.insert(0, str(SCRIPTS))
            import pdf_inspect as pi

            bad_ratio = [
                {"token": "MISO", "bbox": [200.0, 100.0, 225.0, 110.0], "bar_bbox": [205.0, 99.0, 215.0, 99.0]},
                {"token": "MOSI", "bbox": [200.0, 130.0, 225.0, 140.0], "bar_bbox": [190.0, 129.0, 232.0, 129.0]},
            ]
            self.assertEqual(pi._filter_overline_hints(p, bad_ratio), [])
            doc.save(path)

        res = js(PDF, "extract", str(path), "--pages", "1", "--tables")["pages"][0]
        tokens = [h["token"] for h in res["overline_hints"]]
        self.assertEqual(tokens, ["RST"])


if __name__ == "__main__":
    unittest.main(verbosity=1)
