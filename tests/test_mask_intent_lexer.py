"""Unit tests for photomask blank request normalization and specification lexing."""

from __future__ import annotations

import unittest

from photomask_blank_recall.mask_intent_lexer import (
    MaskIntentError,
    MaskIntentLexerService,
)


class TestMaskIntentLexer(unittest.TestCase):
    def setUp(self) -> None:
        self.lexer = MaskIntentLexerService(default_eval_utc="2026-12-06T08:00:00Z")

    def test_fullwidth_and_inch_mm_alias_normalization(self) -> None:
        intent = self.lexer.normalize(
            {
                "request_id": "REQ-LEX-01",
                "raw_query": "６０２５ 硅化钼 193i 缺陷<=0.035um TIR<=210nm",
                "substrate": "6x6x0.25in",
                "absorber": "OMOG",
                "requested_lots": 6,
                "eval_time": "2026-12-06T16:00:00+08:00",
            }
        )
        self.assertEqual(intent.substrate_code, "6025")
        self.assertEqual(intent.absorber_family, "MOSI_ATT_PSM")
        self.assertEqual(intent.litho_node, "ArFi")
        self.assertEqual(intent.resist_grade, "CAR_ARF")
        self.assertAlmostEqual(intent.max_defect_nm, 35.0, places=5)
        self.assertAlmostEqual(intent.target_flatness_tir_nm, 210.0, places=5)
        self.assertEqual(intent.eval_time_utc, "2026-12-06T08:00:00Z")
        self.assertFalse(intent.is_out_of_domain)

    def test_character_offset_token_spans_match_raw_query(self) -> None:
        raw_query = "EUV 13.5nm TaBN 6025 超低热膨胀"
        intent = self.lexer.normalize({"request_id": "REQ-SPAN", "raw_query": raw_query})
        self.assertGreaterEqual(len(intent.token_spans), 4)
        for span in intent.token_spans:
            self.assertEqual(raw_query[span.start_char : span.end_char], span.surface)
        self.assertEqual(intent.litho_node, "EUV")
        self.assertEqual(intent.absorber_family, "TABN_EUV")

    def test_micron_and_nanometer_defect_unit_conversion(self) -> None:
        intent_um = self.lexer.normalize(
            {
                "request_id": "REQ-UM",
                "substrate": "152.4mm",
                "absorber": "Cr",
                "litho_node": "KrF",
                "max_defect_spec": "0.065µm",
            }
        )
        intent_nm = self.lexer.normalize(
            {
                "request_id": "REQ-NM",
                "substrate": "6025",
                "absorber": "binary-cr",
                "litho_node": "248nm",
                "max_defect_spec": "65 nm",
            }
        )
        self.assertAlmostEqual(intent_um.max_defect_nm, 65.0, places=6)
        self.assertAlmostEqual(intent_nm.max_defect_nm, 65.0, places=6)

    def test_out_of_domain_query_flagged_without_crashing(self) -> None:
        intent = self.lexer.normalize(
            {
                "request_id": "REQ-OOD",
                "raw_query": "食堂午餐套餐加急配送 350ml 饮料",
                "requested_lots": 2,
            }
        )
        self.assertTrue(intent.is_out_of_domain)
        self.assertIn("NO_PHOTOMASK_DOMAIN_SIGNAL", intent.warnings)

    def test_timezone_offset_normalizes_to_identical_utc_epoch(self) -> None:
        a = self.lexer.normalize(
            {
                "request_id": "REQ-TZ-A",
                "substrate": "6025",
                "eval_time": "2026-12-06T08:00:00Z",
            }
        )
        b = self.lexer.normalize(
            {
                "request_id": "REQ-TZ-B",
                "substrate": "6025",
                "eval_time": "2026-12-06T16:00:00+08:00",
            }
        )
        self.assertEqual(a.eval_time_utc, b.eval_time_utc)
        self.assertAlmostEqual(a.eval_epoch_sec, b.eval_epoch_sec, places=6)

    def test_invalid_bounds_and_malformed_timestamp_raise_intent_error(self) -> None:
        with self.assertRaises(MaskIntentError):
            self.lexer.normalize({"request_id": "BAD-LOT", "requested_lots": 0})
        with self.assertRaises(MaskIntentError):
            self.lexer.normalize({"request_id": "BAD-DEF", "max_defect_spec": "-5nm"})
        with self.assertRaises(MaskIntentError):
            self.lexer.normalize({"request_id": "BAD-TS", "eval_time": "not-a-timestamp"})


if __name__ == "__main__":
    unittest.main()
