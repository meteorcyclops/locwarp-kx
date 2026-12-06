"""Source contract for the private petal OCR helper's deterministic CPU path.

Vision execution is additionally verified with saved frames during packaging;
these assertions prevent a future refactor restoring an unbounded ANE path.
"""
import unittest
from pathlib import Path


class PetalOCRComputeTests(unittest.TestCase):
    def test_primary_and_fallback_requests_are_cpu_configured(self):
        source = (Path(__file__).parents[2] / 'macos/petal-ocr/main.swift').read_text()
        self.assertIn('request.setComputeDevice(cpu, for: .main)', source)
        self.assertIn('request.setComputeDevice(cpu, for: .postProcessing)', source)
        self.assertIn('if #available(macOS 14.0, *)', source)
        self.assertIn('request.usesCPUOnly = true', source)
        self.assertIn('"--batch-roi"', source)
        self.assertIn('"batch": results', source)
        self.assertLess(source.index('try configureCPU(request)'), source.index('perform([request])'))
        self.assertLess(source.index('try configureCPU(fast)'), source.index('perform([fast])'))
        self.assertIn('request.recognitionLevel = .accurate', source)
        self.assertIn('"compute": "cpu"', source)
