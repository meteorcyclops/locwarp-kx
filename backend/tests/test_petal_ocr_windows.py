"""Windows petal OCR keeps the macOS helper's JSON contract."""
import asyncio
import io
import json
import os
import sys
import tempfile
import unittest
from contextlib import redirect_stderr
from pathlib import Path
from unittest.mock import patch

sys.path.insert(0, str(Path(__file__).parents[2] / "scripts"))

from PIL import Image, ImageDraw, ImageFont

import petal_ocr_windows as ocr
import petal_probe

REQUIRE_REAL_OCR = os.environ.get("LOCWARP_REQUIRE_WINDOWS_OCR") == "1"


def fake_recognizer(lines):
    seen = []

    async def recognizer(image):
        seen.append(image.size)
        return lines

    recognizer.seen = seen
    return recognizer


class PetalOcrContractTests(unittest.TestCase):
    def setUp(self):
        self.tmp = tempfile.TemporaryDirectory()
        self.addCleanup(self.tmp.cleanup)
        self.path = Path(self.tmp.name) / "shot.png"
        Image.new("RGB", (1000, 2000), "white").save(self.path)

    def test_cjk_words_are_rejoined_without_spaces(self):
        self.assertEqual(ocr.join_words(["白", "色", "花", "瓣"]), "白色花瓣")
        self.assertEqual(ocr.join_words(["Lv", "12"]), "Lv 12")
        self.assertEqual(ocr.join_words(["花瓣", "12"]), "花瓣12")
        self.assertEqual(ocr.join_words(["", " 白 ", "色"]), "白色")

    def test_full_image_boxes_are_normalized_top_left(self):
        words = [[ocr.Word("白", 100, 200, 50, 40), ocr.Word("色", 160, 205, 50, 40)]]
        result = asyncio.run(ocr.run(self.path, recognizer=fake_recognizer(words)))
        self.assertEqual(result["width"], 1000)
        self.assertEqual(result["height"], 2000)
        self.assertTrue(result["roi_supported"])
        line = result["lines"][0]
        self.assertEqual(line["text"], "白色")
        self.assertEqual(line["confidence"], 1.0)
        self.assertAlmostEqual(line["x"], 0.1)
        self.assertAlmostEqual(line["y"], 0.1)
        self.assertAlmostEqual(line["width"], 0.11)
        self.assertAlmostEqual(line["height"], 45 / 2000)

    def test_roi_is_enlarged_padded_and_mapped_back_to_the_screenshot(self):
        # ROI = pixels (125,250)-(375,375): 250x125 -> 3x + 20 px padding.
        recognizer = fake_recognizer([[ocr.Word("12", 20, 20, 750, 375)]])
        result = asyncio.run(ocr.run(self.path, roi=["0.125", "0.125", "0.25", "0.0625"], recognizer=recognizer))
        self.assertEqual(recognizer.seen, [(790, 415)])
        line = result["lines"][0]
        # The word fills exactly the un-padded ROI area.
        self.assertAlmostEqual(line["x"], 0.125)
        self.assertAlmostEqual(line["y"], 0.125)
        self.assertAlmostEqual(line["width"], 0.25)
        self.assertAlmostEqual(line["height"], 0.0625)

    def test_batch_is_aligned_with_rois(self):
        recognizer = fake_recognizer([[ocr.Word("5", 25, 25, 10, 10)]])
        batch = asyncio.run(ocr.run(self.path, rois=[[0, 0, 0.1, 0.1], [0.5, 0.5, 0.1, 0.1]],
                                    recognizer=recognizer))
        self.assertEqual(len(batch), 2)
        self.assertEqual([item["lines"][0]["text"] for item in batch], ["5", "5"])
        self.assertEqual(asyncio.run(ocr.run(self.path, rois=[], recognizer=recognizer)), [])

    def test_empty_roi_read_tries_fallbacks_in_order(self):
        empty = fake_recognizer([])
        second = fake_recognizer([[ocr.Word("7", 30, 30, 20, 30)]])
        never = fake_recognizer([[ocr.Word("9", 0, 0, 1, 1)]])
        fallbacks = (ocr.Fallback("first", empty), ocr.Fallback("second", second, scale=1),
                     ocr.Fallback("third", never))
        result = asyncio.run(ocr.run(self.path, roi=[0.125, 0.125, 0.25, 0.0625],
                                     recognizer=empty, fallbacks=fallbacks))
        self.assertEqual(result["method"], "second")
        self.assertEqual([line["text"] for line in result["lines"]], ["7"])
        self.assertEqual(second.seen, [(290, 165)])  # 1x crop + 20 px padding
        self.assertEqual(never.seen, [])
        # A full-screen read never uses the badge fallbacks.
        full = asyncio.run(ocr.run(self.path, recognizer=empty, fallbacks=fallbacks))
        self.assertEqual((full["method"], full["lines"]), (ocr.METHOD, []))

    def test_tiled_fallback_accepts_only_two_matching_copies(self):
        # A blank 250x125 ROI at 3x + padding is a 790x415 region; with no ink
        # it is tiled whole (no gap) into 1580x415.
        roi = [0.125, 0.125, 0.25, 0.0625]
        cases = {
            "two words": [[ocr.Word("7", 20, 20, 750, 375), ocr.Word("7", 810, 20, 750, 375)]],
            "two lines": [[ocr.Word("7", 20, 20, 750, 375)], [ocr.Word("7", 810, 20, 750, 375)]],
            "one straddling word": [[ocr.Word("77", 20, 20, 1540, 375)]],
        }
        for name, words in cases.items():
            reader = fake_recognizer(words)
            result = asyncio.run(ocr.run(self.path, roi=roi, recognizer=fake_recognizer([]),
                                         fallbacks=(ocr.Fallback("tiled", reader, tile=True),)))
            self.assertEqual(reader.seen, [(1580, 415)], name)
            self.assertEqual(result["method"], "tiled", name)
            line = result["lines"][0]
            self.assertEqual(line["text"], "7", name)
            self.assertAlmostEqual(line["x"], 0.125, msg=name)
        for name, words in {"misread": [[ocr.Word("71", 20, 20, 1540, 375)]],
                            "one copy": [[ocr.Word("7", 20, 20, 750, 375)]],
                            "disagree": [[ocr.Word("7", 20, 20, 750, 375), ocr.Word("1", 810, 20, 750, 375)]]
                            }.items():
            result = asyncio.run(ocr.run(self.path, roi=roi, recognizer=fake_recognizer([]),
                                         fallbacks=(ocr.Fallback("tiled", fake_recognizer(words), tile=True),)))
            self.assertEqual(result["lines"], [], name)

    def test_tiling_crops_to_the_ink_with_a_narrow_gap(self):
        image = Image.new("RGB", (300, 100), (40, 120, 200))
        ImageDraw.Draw(image).rectangle((200, 30, 219, 69), fill="white")  # a 20x40 glyph
        tiled = ocr.tile_image(image)
        # margin 40//8=5 each side -> 30 px copy; gap 40//3=13.
        self.assertEqual(tiled.image.size, (73, 100))
        self.assertEqual(tiled.offset, 195.0)
        self.assertEqual(tiled.span, 36.5)
        words = [[ocr.Word("7", 5, 30, 20, 40), ocr.Word("7", 48, 30, 20, 40)]]
        self.assertEqual(ocr.untile_lines(tiled, words), [[ocr.Word("7", 200.0, 30, 20, 40)]])

    def test_invalid_roi_is_rejected(self):
        for roi in ([0, 0, 0, 0.1], [0.9, 0, 0.2, 0.1], ["x", 0, 0.1, 0.1], [0, 0, 0.1]):
            with self.assertRaises(ValueError):
                asyncio.run(ocr.run(self.path, roi=roi, recognizer=fake_recognizer([])))

    def test_cli_matches_the_swift_helper_output(self):
        stdout = io.BytesIO()

        class Out:
            buffer = stdout

            def flush(self):
                pass

        words = [[ocr.Word("9", 0, 0, 10, 10)]]
        with patch.object(sys, "stdout", Out()):
            code = ocr.main([str(self.path), "--batch-roi", "0", "0", "0.5", "0.5", "0.5", "0.5", "0.5", "0.5"],
                            recognizer=fake_recognizer(words))
        self.assertEqual(code, 0)
        payload = json.loads(stdout.getvalue().decode("utf-8"))
        self.assertEqual(len(payload["batch"]), 2)
        with redirect_stderr(io.StringIO()):
            self.assertEqual(ocr.main([str(self.path), "--roi", "1"], recognizer=fake_recognizer(words)), 1)

    def test_run_ocr_uses_the_builtin_reader_without_a_helper_process(self):
        async def fake_run(out, roi=None, rois=None):
            return {"lines": [], "out": str(out), "roi": roi}

        async def no_process(*args, **kwargs):
            raise AssertionError("no helper process on Windows")

        with patch.object(ocr, "run", fake_run), \
                patch.object(petal_probe.asyncio, "create_subprocess_exec", no_process):
            result = asyncio.run(petal_probe.run_ocr(Path(ocr.BUILTIN_OCR), self.path, roi=(0, 0, 1, 1)))
        self.assertEqual(result["out"], str(self.path))

    def test_availability_outside_windows(self):
        if sys.platform != "win32":
            self.assertEqual(ocr.availability(), (False, "windows_required"))


class WindowsWorkerStdinTests(unittest.IsolatedAsyncioTestCase):
    async def test_thread_reader_delivers_lines_then_eof(self):
        import types
        import petal_watch_worker

        fake_stdin = types.SimpleNamespace(buffer=io.BytesIO(b'{"command":"scan"}\n{"command":"stop"}\n'))
        with patch.object(petal_watch_worker.sys, "stdin", fake_stdin):
            readline = petal_watch_worker._thread_stdin_lines(asyncio.get_running_loop())
            lines = [await asyncio.wait_for(readline(), 2) for _ in range(3)]
        self.assertEqual(lines, [b'{"command":"scan"}\n', b'{"command":"stop"}\n', b""])


async def _never(image):
    return []


@unittest.skipUnless(sys.platform == "win32" and (REQUIRE_REAL_OCR or ocr.availability()[0]),
                     "Windows.Media.Ocr with Traditional Chinese is not installed")
class RealWindowsOcrTests(unittest.TestCase):
    """End-to-end on Windows: render Chinese petal text and read it back."""

    def render(self, text, size=(1179, 2556), at=(300, 1200), font_size=72):
        image = Image.new("RGB", size, "white")
        candidates = [Path(r"C:\Windows\Fonts") / name
                      for name in ("msjh.ttc", "mingliu.ttc", "msyh.ttc", "simsun.ttc")]
        font_path = next((path for path in candidates if path.is_file()), None)
        if font_path is None:
            self.fail("no Chinese font installed to render the test screenshot")
        font = ImageFont.truetype(str(font_path), font_size)
        ImageDraw.Draw(image).text(at, text, fill="black", font=font)
        tmp = tempfile.TemporaryDirectory()
        self.addCleanup(tmp.cleanup)
        path = Path(tmp.name) / "petal.png"
        image.save(path)
        return path

    def test_engine_is_available(self):
        self.assertEqual(ocr.availability(), (True, None))

    def test_reads_flower_names_and_badge_digits(self):
        path = self.render("黃色花瓣 128")
        result = asyncio.run(ocr.run(path))
        text = "".join(line["text"] for line in result["lines"])
        self.assertIn("黃色花瓣", text)
        self.assertIn("128", text)
        line = result["lines"][0]
        self.assertTrue(0.2 < line["x"] < 0.3 and 0.45 < line["y"] < 0.5, line)

    def test_strategy_matrix_is_logged(self):
        """Diagnostic only: which reader handles which badge, for tuning."""
        strategies = [("zh@3x", ocr.chinese_recognizer, 3, False), ("tiled_en@3x", ocr.english_recognizer, 3, True),
                      ("tiled_zh@3x", ocr.chinese_recognizer, 3, True), ("tiled_en@1x", ocr.english_recognizer, 1, True),
                      ("tiled_zh@1x", ocr.chinese_recognizer, 1, True)]
        for text, size in (("7", 40), ("3", 28), ("1", 40), ("12", 40), ("128", 32)):
            path = self.render(text, at=(590, 1270), font_size=size)
            row = []
            for name, reader, scale, tile in strategies:
                result = asyncio.run(ocr.run(path, rois=[[0.48, 0.48, 0.08, 0.04]], recognizer=_never,
                                             fallbacks=(ocr.Fallback(name, reader, scale=scale, tile=tile),)))
                row.append(f"{name}={[line['text'] for line in result[0]['lines']]}")
            sys.stderr.write(f"\nOCR matrix {text!r}@{size}px: " + " ".join(row) + "\n")

    def test_roi_reads_a_small_badge(self):
        for digit in "1234567890":
            path = self.render(digit, at=(590, 1270), font_size=40)
            batch = asyncio.run(ocr.run(path, rois=[[0.48, 0.48, 0.08, 0.04]]))
            self.assertEqual([line["text"] for line in batch[0]["lines"]], [digit], batch[0]["method"])


if __name__ == "__main__":
    unittest.main()
