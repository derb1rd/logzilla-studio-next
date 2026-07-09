"""Дедупликация на уровне записей: repeat_count вместо молчаливого выброса.

Раньше построчный дедуп чистильщика молча выбрасывал повторы (глобально,
не только соседние): спам одной ошибки 50к раз превращался в одну запись
без следа, а перемежающиеся записи A-B-A теряли третью. Теперь подряд
идущие одинаковые записи схлопываются в одну с repeat_count (syslog-семантика
«last message repeated N times»), перемежающиеся не трогаются.
"""

import unittest

from logZilla3000 import UniversalLogParser


class TestRepeatCount(unittest.TestCase):
    def test_consecutive_spam_collapsed_with_count(self):
        text = "\n".join(
            ["2025-01-15 10:30:00 ERROR dial tcp 10.0.0.5:5432: connect: connection refused"] * 5
            + ["2025-01-15 10:30:05 INFO recovered"]
        )
        result = UniversalLogParser().parse(text)
        self.assertEqual(len(result), 2)
        self.assertEqual(result[0]["repeat_count"], 5)
        self.assertEqual(result[0]["level"], "ERROR")
        self.assertNotIn("repeat_count", result[1])

    def test_interleaved_records_not_lost(self):
        """A-B-A: глобальный дедуп терял третью запись — теперь все на месте."""
        text = (
            "2025-01-15 10:30:00 INFO tick\n"
            "2025-01-15 10:30:00 WARN queue full\n"
            "2025-01-15 10:30:00 INFO tick\n"
        )
        result = UniversalLogParser().parse(text)
        self.assertEqual(len(result), 3)
        self.assertTrue(all("repeat_count" not in r for r in result))

    def test_lines_differing_by_timestamp_not_collapsed(self):
        text = (
            "2025-01-15 10:30:00 ERROR same failure\n"
            "2025-01-15 10:30:01 ERROR same failure\n"
        )
        result = UniversalLogParser().parse(text)
        self.assertEqual(len(result), 2)

    def test_disabled_flag_keeps_all_records(self):
        text = "\n".join(["2025-01-15 10:30:00 ERROR boom"] * 4)
        result = UniversalLogParser(remove_duplicates=False).parse(text)
        self.assertEqual(len(result), 4)
        self.assertTrue(all("repeat_count" not in r for r in result))

    def test_csv_duplicate_rows_are_data(self):
        """В таблицах одинаковые строки — легитимные данные, не схлопываем."""
        text = (
            "service,status\n"
            "api,ok\n"
            "api,ok\n"
            "api,ok\n"
        )
        result = UniversalLogParser().parse(text)
        self.assertEqual(len(result), 3)
        self.assertTrue(all("repeat_count" not in r for r in result))

    def test_jsonl_duplicate_records_are_data(self):
        text = '{"level":"info","msg":"tick"}\n' * 3
        result = UniversalLogParser().parse(text)
        self.assertEqual(len(result), 3)

    def test_large_spam_burst(self):
        """50к одинаковых строк → 1 запись с полным счётчиком (раньше — 1 без следа)."""
        text = "\n".join(["2025-01-15 10:30:00 ERROR same line"] * 50_000)
        result = UniversalLogParser().parse(text)
        self.assertEqual(len(result), 1)
        self.assertEqual(result[0]["repeat_count"], 50_000)


if __name__ == "__main__":
    unittest.main()
