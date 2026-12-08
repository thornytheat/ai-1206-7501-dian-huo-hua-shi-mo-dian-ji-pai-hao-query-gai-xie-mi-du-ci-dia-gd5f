"""Unit tests for edm_query_lexer module."""

import unittest

from graphite_elec_query.edm_query_lexer import (
    EdmQueryLexerService,
    LexerError,
    clean_and_align,
)


class TestEdmQueryLexer(unittest.TestCase):
    def setUp(self) -> None:
        self.service = EdmQueryLexerService()

    def test_bom_zero_width_emoji_utf8_byte_offsets(self) -> None:
        raw = "\ufeff\u200bＩＳＯ－６３\u200c 🔥 ３．５μｍ"
        raw_bytes = raw.encode("utf-8")
        res = clean_and_align(raw)

        self.assertTrue(res.stripped_bom)
        self.assertEqual(res.stripped_zero_width_count, 2)
        self.assertEqual(res.emoji_or_non_bmp_count, 1)
        self.assertEqual(res.normalized_text, "ISO-63 3.5um")

        iso_tok = res.tokens[0]
        self.assertEqual(iso_tok.token, "ISO-63")
        self.assertEqual(iso_tok.span.slice_chars(raw), "ＩＳＯ－６３")
        self.assertEqual(iso_tok.span.slice_bytes(raw_bytes), "ＩＳＯ－６３")

        um_tok = res.tokens[1]
        self.assertEqual(um_tok.token, "3.5um")
        self.assertEqual(um_tok.span.slice_chars(raw), "３．５μｍ")
        self.assertEqual(um_tok.span.slice_bytes(raw_bytes), "３．５μｍ")
        self.assertGreater(um_tok.span.byte_start, um_tok.span.char_start)

    def test_combining_diacritics_stay_in_token_span(self) -> None:
        raw = "POCO\u0301 EDM-3"
        raw_bytes = raw.encode("utf-8")
        res = clean_and_align(raw)
        self.assertEqual(len(res.tokens), 2)
        self.assertEqual(res.tokens[0].span.slice_chars(raw), "POCO\u0301")
        self.assertEqual(res.tokens[0].span.slice_bytes(raw_bytes), "POCO\u0301")

    def test_cjk_workshop_slang_and_delimiters(self) -> None:
        raw = "波科3号／东洋TTK4，镜面神料"
        res = self.service.lex(raw)
        tokens = [t.token for t in res.tokens]
        self.assertEqual(tokens, ["波科3号", "东洋TTK4", "镜面神料"])
        for tok in res.tokens:
            self.assertEqual(tok.span.slice_chars(raw), tok.raw_fragment)

    def test_empty_and_zero_width_only_query_warns(self) -> None:
        res = clean_and_align("\ufeff\u200b\u200d   🔥")
        self.assertEqual(res.tokens, ())
        self.assertIn("WARN_EMPTY_TOKENS", res.warnings)
        self.assertIn("WARN_BOM_STRIPPED", res.warnings)

    def test_extract_grade_candidates_deduplicates_order(self) -> None:
        lexed = self.service.lex("ISO-63 3.5um ISO-63 东洋TTK4")
        cands = self.service.extract_grade_candidates(lexed)
        self.assertEqual(cands, ["ISO-63", "东洋TTK4"])

    def test_invalid_non_string_raises_lexer_error(self) -> None:
        with self.assertRaises(LexerError) as ctx:
            clean_and_align(12345)  # type: ignore[arg-type]
        self.assertEqual(ctx.exception.code, "ERR_INVALID_QUERY_TYPE")


if __name__ == "__main__":
    unittest.main()
