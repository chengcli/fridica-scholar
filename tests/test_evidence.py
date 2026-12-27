"""Offline checks for progressive PDF evidence and the staged image helper."""

import hashlib
import io
import json
import subprocess
import sys
import tempfile
import unittest
from pathlib import Path
from threading import Event
from unittest.mock import Mock, patch

import pymupdf
from fridica_scholar import evidence, sections
from fridica_scholar.article import ArticleError
from PIL import Image

EXAMPLE = Path(__file__).resolve().parents[1] / "docs/p4/example"


class EvidenceTests(unittest.TestCase):
    def setUp(self):
        tmp = tempfile.TemporaryDirectory()
        self.addCleanup(tmp.cleanup)
        self.root = Path(tmp.name)
        (self.root / "scratch").mkdir()
        self.doc = json.loads((EXAMPLE / "out/document.json").read_bytes())

    def stage(self, name, data):
        path = self.root / name
        path.write_bytes(data)
        path.chmod(0o400)

    def capture(self, targets):
        self.stage("document.json", json.dumps(self.doc).encode())
        sections.capture(self.root, self.doc, targets, self.stage)
        originals = {p: p.read_bytes() for p in self.root.iterdir() if p.is_file()}
        evidence.capture(self.root, self.doc, targets, self.stage)
        for path, data in originals.items():
            self.assertEqual(path.read_bytes(), data)
        self.assertEqual(json.loads(originals[self.root / "document.json"]), self.doc)
        manifest = json.loads((self.root / "evidence.json").read_bytes())
        self.assertEqual(manifest["source_sha256"], self.doc["source_sha256"])
        for row in manifest["sections"]:
            for asset in row["assets"]:
                data = (self.root / asset["path"]).read_bytes()
                self.assertEqual(asset["sha256"], hashlib.sha256(data).hexdigest())
        return manifest["sections"]

    def test_high_resolution_and_scratch_enhancements(self):
        self.stage("input.pdf", (EXAMPLE / "input.pdf").read_bytes())
        equation, figure = self.capture(["p1b3", "p1b4", "p1b5"])
        self.assertEqual(equation["assets"][0]["dpi"], 600)
        self.assertEqual(figure["assets"][0]["width_px"], 3600)
        self.assertEqual(figure["assets"][0]["path"], "p1b5-high.png")
        original = (self.root / "p1b5-high.png").read_bytes()
        command = [sys.executable, "-I", "enhance.py", "p1b5"]
        options = "--crop 0 0 2100 800 --channel R --rotate 90 --brightness 1.2 --contrast 1.4 --threshold"
        subprocess.run(command + options.split(), cwd=self.root, check=True)
        output = self.root / "scratch/p1b5-enhanced.png"
        with Image.open(output) as image:
            self.assertEqual(image.size, (800, 2100))
            self.assertEqual({value for _, value in image.getcolors()}, {0, 255})
        invalid = command + ["--crop", "-1", "0", "100", "100"]
        self.assertNotEqual(
            subprocess.run(invalid, cwd=self.root, capture_output=True, check=False).returncode, 0
        )
        self.assertEqual((self.root / "p1b5-high.png").read_bytes(), original)

    def test_native_pixels_and_page_rotation(self):
        image = io.BytesIO()
        Image.new("RGB", (74, 34), "blue").save(image, format="PNG")
        with pymupdf.open() as pdf:
            page = pdf.new_page(width=320, height=170)
            page.insert_text((25, 32), "NATIVE DIRECTION", fontsize=15)
            page.insert_image((24, 40, 172, 108), stream=image.getvalue())
            page.set_rotation(90)
            source = pdf.tobytes()
        self.stage("input.pdf", source)
        self.doc["source_sha256"] = hashlib.sha256(source).hexdigest()
        page = self.doc["pages"][0]
        figure = page["blocks"][4]
        # The displayed top region contains only the left half of the bitmap.
        figure.update(id="p1b1", bbox_pt=[0, 0, 170, 98])
        page.update(width_pt=170, height_pt=320, blocks=[figure])
        (section,) = self.capture(["p1b1"])
        self.assertEqual(section["pdf_rotation_cw"], 90)
        self.assertEqual(section["text_correction_ccw"], 90)
        high, upright, native = section["assets"]
        self.assertEqual(upright["rotate_ccw"], 90)
        self.assertEqual(upright["width_px"], high["height_px"])
        self.assertEqual(native["native_size_px"], [74, 34])
        self.assertEqual(native["crop_px"], [0, 0, 37, 34])
        with Image.open(self.root / native["path"]) as image:
            self.assertEqual(image.size, (37, 34))
            self.assertEqual(image.getpixel((36, 16)), (0, 0, 255))

    def test_large_region_uses_lower_dpi_and_keeps_unknown_orientation(self):
        with pymupdf.open() as pdf:
            page = pdf.new_page(width=1440, height=144)
            page.draw_rect((20, 20, 120, 120), fill=(0, 0, 0))
            source = pdf.tobytes()
        self.stage("input.pdf", source)
        self.doc["source_sha256"] = hashlib.sha256(source).hexdigest()
        page = self.doc["pages"][0]
        figure = page["blocks"][4]
        figure.update(id="p1b1", bbox_pt=[0, 0, 1440, 144])
        page.update(width_pt=1440, height_pt=144, blocks=[figure])
        (section,) = self.capture(["p1b1"])
        self.assertIsNone(section["text_correction_ccw"])
        (asset,) = section["assets"]
        self.assertEqual(asset["dpi"], 300)
        with Image.open(self.root / asset["path"]) as image:
            self.assertEqual(image.size, (6000, 600))
            self.assertAlmostEqual(image.info["dpi"][0], 300, places=1)

    def test_context_links_mentions_and_surrounding_derivation(self):
        def block(ident, value):
            if isinstance(value, str):
                value = {"kind": "text", "role": "paragraph", "text": value}
            return {"id": ident, "content": value, "issues": []}

        first = [
            block("p1b1", "Fig. 6 illustrates convection. " + "x" * 500),
            block("p1b2", "Figure 60 also illustrates convection."),
            block(
                "p1b3",
                "Equation (3) is integrated numerically, where θ denotes potential temperature.",
            ),
            block("p1b4", "The numerical model assumes dry air."),
            block("p1b5", "We use pressure coordinates, where p denotes pressure."),
            block("p1b6", "Here f denotes the Coriolis parameter."),
            block("p1b7", {"kind": "figure", "caption": "Figure 5."}),
            block("p1b8", {"kind": "equation", "label": "(2)", "text": "a = b"}),
        ]
        second = [
            block("p2b1", {"kind": "figure", "caption": "Figure 6. Flow.", "labels": ["θ (K)"]}),
            block("p2b2", {"kind": "equation", "label": "(3)", "text": None}),
            block("p2b3", {"kind": "equation", "label": "(4)", "text": "b = c"}),
            block("p2b4", {"kind": "figure", "caption": "Figure 7."}),
        ]
        doc = {"pages": [{"number": 1, "blocks": first}, {"number": 2, "blocks": second}]}
        context = dict(evidence._contexts(doc, {"p2b1", "p2b2"}))
        figure = {r["block_id"]: r for r in context["p2b1"]}
        self.assertEqual(figure["p1b1"]["page"], 1)
        self.assertTrue(figure["p1b1"]["truncated"])
        self.assertNotIn("p1b2", figure)
        self.assertEqual(figure["p1b3"]["reasons"], ["symbol_definition"])
        for ident, reason in [
            ("p1b1", "mentioned"),
            ("p1b4", "model"),
            ("p1b5", "coordinates"),
            ("p1b6", "definitions"),
            ("p1b7", "previous_figure"),
            ("p2b1", "caption"),
            ("p2b4", "next_figure"),
        ]:
            self.assertIn(reason, figure[ident]["reasons"])
        equation = {r["block_id"]: r["reasons"] for r in context["p2b2"]}
        self.assertIn("mentioned", equation["p1b3"])
        self.assertIn("previous_equation", equation["p1b8"])
        self.assertIn("next_equation", equation["p2b3"])

    def test_reject_oversized_native_resources_before_xref_decode(self):
        page = Mock()
        page.get_image_info.return_value = []
        page.get_images.return_value = [(42, 0, 100000, 10000, 8, "DeviceRGB")]
        self.assertEqual(list(evidence._native(page, None)), [])
        page.get_image_info.assert_called_once_with()

    def test_cancel_and_tamper_detection(self):
        self.stage("input.pdf", (EXAMPLE / "input.pdf").read_bytes())
        targets = ["p1b4"]
        sections.capture(self.root, self.doc, targets, self.stage)
        cancel = Event()
        cancel.set()
        with self.assertRaisesRegex(ArticleError, "cancelled"):
            evidence.capture(self.root, self.doc, targets, self.stage, cancel=cancel)

        run = sections._run

        def tamper(script, work, cancel):
            run(script, work, cancel)
            (work / "p1b4-high.png").write_bytes(b"unrelated")

        with (
            patch.object(sections, "_run", tamper),
            self.assertRaisesRegex(ArticleError, "changed"),
        ):
            evidence.capture(self.root, self.doc, targets, self.stage)
        self.assertFalse((self.root / "evidence.json").exists())
