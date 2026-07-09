"""Обёртки-«допы к строкам»: compose-префикс, CRI-маркеры, номера строк.

Принцип: не документные спецслучаи, а расширение грамматики головы строки —
префикс принимается только когда payload за ним реально разобрался, поэтому
ложных срабатываний на прозе нет, а снятая информация (container/stream)
сохраняется полями записи. Номера строк — единственный документный пилер
(нужна проверка монотонности по всему файлу).
"""

import unittest

from logZilla3000 import UniversalLogParser
from logZilla3000.cleaners import strip_line_number_column


class TestComposePrefix(unittest.TestCase):
    def test_text_payload(self):
        text = (
            "web_1       | 2025-01-15T10:30:00.123Z INFO Server listening on :8080\n"
            "db_1        | 2025-01-15 10:30:01.456 ERROR connection refused\n"
            "worker_1    | 2025-01-15T10:30:02.789Z WARN job slow\n"
        )
        result = UniversalLogParser().parse(text)
        self.assertEqual(len(result), 3)
        self.assertEqual(
            [r["container"] for r in result], ["web_1", "db_1", "worker_1"]
        )
        self.assertEqual(result[0]["level"], "INFO")
        self.assertEqual(result[0]["message"], "Server listening on :8080")

    def test_json_payload_lifted(self):
        text = (
            'payments | {"level":"error","msg":"query failed","trace_id":"abc"}\n'
            'payments | {"level":"info","msg":"retrying","attempt":2}\n'
            'orders   | {"level":"info","msg":"ok"}\n'
        )
        result = UniversalLogParser().parse(text)
        self.assertEqual(len(result), 3)
        rec = result[0]
        self.assertEqual(rec["container"], "payments")
        self.assertEqual(rec["level"], "error")
        self.assertEqual(rec["msg"], "query failed")
        self.assertEqual(rec["trace_id"], "abc")

    def test_prefix_not_confirmed_falls_back(self):
        """'INFO | starting' — не compose-префикс (payload не разобрался):
        строка разбирается как есть, container не выдумывается."""
        rec = UniversalLogParser().parse("INFO | starting")[0]
        self.assertEqual(rec["level"], "INFO")
        self.assertNotIn("container", rec)


class TestCriMarkers(unittest.TestCase):
    def test_json_payload_lifted_with_stream(self):
        text = (
            '2025-01-15T10:30:00.123456789Z stdout F {"level":"info","msg":"started","port":8080}\n'
            "2025-01-15T10:30:01.234567890Z stderr F plain error text\n"
            "2025-01-15T10:30:02.345678901Z stdout P partial line without newline\n"
        )
        result = UniversalLogParser().parse(text)
        self.assertEqual(len(result), 3)
        self.assertEqual(result[0]["stream"], "stdout")
        self.assertEqual(result[0]["level"], "info")
        self.assertEqual(result[0]["msg"], "started")
        self.assertEqual(result[1]["stream"], "stderr")
        self.assertEqual(result[1]["message"], "plain error text")
        self.assertEqual(result[2]["message"], "partial line without newline")

    def test_stream_words_in_message_untouched(self):
        """'stdout' в середине сообщения (без ts перед ним) — не маркер."""
        rec = UniversalLogParser().parse(
            "2025-01-15 10:30:00 INFO wrote to stdout F drive"
        )[0]
        self.assertNotIn("stream", rec)
        self.assertEqual(rec["message"], "wrote to stdout F drive")


class TestLineNumberColumn(unittest.TestCase):
    def test_numbered_copy_stripped(self):
        text = (
            "1  2025/01/15 10:30:00 starting server on :8080\n"
            "2  2025/01/15 10:30:01 ERROR: dial tcp 10.0.0.5:5432: connect: connection refused\n"
            "3  2025/01/15 10:30:02 shutting down\n"
            "4  2025/01/15 10:30:03 done\n"
        )
        result = UniversalLogParser().parse(text)
        self.assertEqual(len(result), 4)
        for rec in result:
            self.assertIn("timestamp", rec)
            self.assertFalse(str(rec["message"]).startswith(("1 ", "2 ", "3 ", "4 ")))

    def test_epoch_heads_not_stripped(self):
        """Epoch-секунды растут на 1 между строками, но 10-значные — не номера."""
        text = (
            "1736937000.123 INFO tick\n"
            "1736937001.456 INFO tick\n"
            "1736937002.789 INFO tick\n"
            "1736937003.000 INFO tick\n"
        )
        self.assertEqual(strip_line_number_column(text), text)

    def test_time_heads_not_stripped(self):
        text = (
            "10:30:00.123 DEBUG cache warm\n"
            "10:30:01.000 INFO ready\n"
            "10:30:02.000 INFO serving\n"
            "10:30:03.000 INFO ok\n"
        )
        self.assertEqual(strip_line_number_column(text), text)

    def test_random_leading_numbers_not_stripped(self):
        """Числа-данные в начале строк (не монотонные) — не колонка номеров."""
        text = (
            "500 GET /api/a\n"
            "404 GET /api/b\n"
            "200 GET /api/c\n"
            "503 GET /api/d\n"
        )
        self.assertEqual(strip_line_number_column(text), text)


if __name__ == "__main__":
    unittest.main()
