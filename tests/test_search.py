from __future__ import annotations

import unittest

from super_rsi.schema import ValidationError
from super_rsi.search import normalize_queries, score_lesson, tokenize, weak_tokenize


class SearchTest(unittest.TestCase):
    def test_normalizes_single_and_multiple_queries(self) -> None:
        self.assertEqual(normalize_queries(" worker "), ["worker"])
        self.assertEqual(normalize_queries([" 后台任务 ", "worker", "后台任务"]), ["后台任务", "worker"])

    def test_rejects_invalid_queries(self) -> None:
        for query in ("", "  ", [], ["worker", ""], [None], None, 42, ("worker",)):
            with self.subTest(query=query), self.assertRaises(ValidationError):
                normalize_queries(query)

    def test_tokenization_reuses_identifiers_and_chinese_bigrams(self) -> None:
        self.assertEqual(tokenize("The foo.py read_log 后台任"), {"foo.py", "read_log", "后台", "台任"})
        self.assertEqual(weak_tokenize("workers repaired 后台"), {"worker", "repair", "后", "台"})

    def test_english_stems_match_in_both_directions(self) -> None:
        for statement, query in (("worker", "workers"), ("workers", "worker"), ("repairing", "repaired")):
            with self.subTest(statement=statement, query=query):
                self.assertEqual(score_lesson(statement, "", query), 0.5)

    def test_ascii_matching_respects_word_boundaries(self) -> None:
        self.assertEqual(score_lesson("capital workflow", "", "api work"), 0.0)
        self.assertEqual(score_lesson("foo.py read_log", "", "FOO.PY read_log"), 10.0)
        self.assertEqual(score_lesson("Repair.", "", "repair"), 5.0)
        self.assertEqual(score_lesson("repair", "", "repair."), 5.0)

    def test_strong_words_are_not_counted_again_as_stems(self) -> None:
        self.assertEqual(score_lesson("workers workers", "", "workers workers"), 5.0)
        self.assertEqual(score_lesson("test", "testing", "test"), 5.0)

    def test_mixed_exact_and_inflected_words_do_not_duplicate_matches(self) -> None:
        for statement, query in (
            ("worker", "worker workers"),
            ("workers", "workers worker"),
            ("repaired", "repaired repairing"),
            ("后", "后 后台"),
            ("后台", "后台 后"),
        ):
            with self.subTest(statement=statement, query=query):
                self.assertEqual(score_lesson(statement, "", query), 5.0)

    def test_chinese_exact_and_single_character_matches(self) -> None:
        self.assertEqual(score_lesson("后台任务恢复", "", "后台任务恢复"), 25.0)
        self.assertEqual(score_lesson("后台任务", "", "后台"), 5.0)
        self.assertEqual(score_lesson("后台", "", "后"), 0.5)

    def test_weak_matches_are_capped_below_a_strong_scope_match(self) -> None:
        weak = score_lesson("甲乙丙丁戊己", "", "己 戊 丁 丙 乙 甲")
        strong = score_lesson("", "己", "己 戊 丁 丙 乙 甲")
        self.assertEqual(weak, 2.0)
        self.assertGreater(strong, weak)

    def test_statement_and_applicability_have_distinct_weights(self) -> None:
        self.assertEqual(score_lesson("repair", "", "repair"), 5.0)
        self.assertEqual(score_lesson("", "repair", "repair"), 3.0)
        self.assertEqual(score_lesson("repair", "repair", "repair"), 8.0)

    def test_schema_keys_alone_do_not_match_natural_language_when(self):
        self.assertEqual(score_lesson("When required capabilities change", "testing",
                                      "not_when when required_capabilities"), 0)

    def test_stop_words_do_not_generate_matches(self) -> None:
        self.assertEqual(score_lesson("the worker and a repair", "", "the and a"), 0.0)


if __name__ == "__main__":
    unittest.main()
