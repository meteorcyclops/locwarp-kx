"""Pure image gates; live iPhone calibration evidence remains in private work/."""
import copy
import sys
import tempfile
import unittest
from pathlib import Path

from PIL import Image

sys.path.insert(0, str(Path(__file__).parents[2] / "scripts"))
from petal_probe import sheet_evidence


class PlantingStateTests(unittest.TestCase):
    def frame(self, y=.59155):
        return {"lines": [
            {"text": "大家一起", "confidence": 1, "x": .73, "y": y},
            {"text": "約1300朵花的步行距離／還剩13分鐘", "confidence": 1, "x": .20, "y": y+.039},
            {"text": "78", "confidence": 1, "x": .58, "y": y-.007},
        ]}

    def image(self, folder, *, y=.59155, running=True, square=True):
        im = Image.new("RGB", (1179, 2556), (0, 0, 0))
        def put(x, dy, color):
            im.putpixel((round(x*1178), round((y+dy)*2555)), color)
        for x in (.1, .6, .85):
            put(x, -.075, (255, 100, 110) if running else (255, 255, 255))
        for x,dy in ((.390,-.020),(.414,-.020),(.390,-.008),(.414,-.008),(.400,-.015)):
            put(x, dy, (255,255,255) if square or x != .414 else (50,170,110))
        path = folder / "frame.png"
        im.save(path)
        return path

    def test_red_panel_and_square_prove_running_without_visible_inventory(self):
        with tempfile.TemporaryDirectory() as d:
            result = sheet_evidence(self.frame(), self.image(Path(d)))
            self.assertIs(result["planting"], True)
            self.assertEqual(result["header_remaining"], 78)

    def test_white_panel_and_triangle_prove_idle(self):
        with tempfile.TemporaryDirectory() as d:
            y = .235
            result = sheet_evidence(self.frame(y), self.image(Path(d), y=y, running=False, square=False))
            self.assertIs(result["planting"], False)

    def test_disabled_grey_play_proves_not_running_without_inventing_zero(self):
        with tempfile.TemporaryDirectory() as d:
            y=.235
            path=self.image(Path(d),y=y,running=False)
            with Image.open(path) as raw:
                im=raw.copy()
            for dy,color in ((-.020,(125,138,135)),(-.008,(136,152,149))):
                im.putpixel((round(.414*1178),round((y+dy)*2555)),color)
            im.save(path)
            frame=self.frame(y)
            frame['lines']=frame['lines'][:2]
            result=sheet_evidence(frame,path)
            self.assertIs(result['planting'],False)
            self.assertEqual(result['evidence'],'white_panel_and_disabled_play')
            self.assertIsNone(result['header_remaining'])
            # A grey stop-square on a red running panel is not an idle claim.
            for x in (.1,.6,.85):
                im.putpixel((round(x*1178),round((y-.075)*2555)),(255,100,110))
            im.save(path)
            self.assertIsNone(sheet_evidence(frame,path)['planting'])

    def test_red_panel_without_stop_square_stays_unknown(self):
        with tempfile.TemporaryDirectory() as d:
            result = sheet_evidence(self.frame(), self.image(Path(d), square=False))
            self.assertIsNone(result["planting"])

    def test_stock_alone_and_duplicate_anchor_do_not_prove_running(self):
        with tempfile.TemporaryDirectory() as d:
            path = self.image(Path(d))
            frame = self.frame()
            self.assertIsNone(sheet_evidence({"lines": frame["lines"][2:]}, path)["planting"])
            frame["lines"].append(copy.deepcopy(frame["lines"][0]))
            self.assertIsNone(sheet_evidence(frame, path)["planting"])

    def test_black_or_different_screen_is_unknown(self):
        with tempfile.TemporaryDirectory() as d:
            path = Path(d) / "black.png"
            for size in ((1179,2556),(393,852)):
                Image.new("RGB", size).save(path)
                self.assertIsNone(sheet_evidence(self.frame(), path)["planting"])

    def test_low_confidence_or_ambiguous_stock_is_unknown_not_zero(self):
        with tempfile.TemporaryDirectory() as d:
            path = self.image(Path(d))
            frame = self.frame()
            frame["lines"][2]["confidence"] = .5
            self.assertIsNone(sheet_evidence(frame, path)["header_remaining"])
            frame = self.frame()
            frame["lines"].append(copy.deepcopy(frame["lines"][2]))
            self.assertIsNone(sheet_evidence(frame, path)["header_remaining"])


if __name__ == "__main__":
    unittest.main()
