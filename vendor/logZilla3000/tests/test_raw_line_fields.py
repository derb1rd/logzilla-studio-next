"""Второй проход: сырая строка приложения внутри поля-носителя записи.

Сборщики кладут исходную строку приложения в строковое поле конверта
(docker json-file → log, CloudWatch → @message, GCP → textPayload, ECS →
event.original, Kibana CSV → message). Без второго прохода timestamp/level/
logger замурованы в строке. Гейт от прозы: подъём только при распознанном
таймстампе в голове значения.
"""

import unittest

from logZilla3000 import UniversalLogParser


RAW = "2025-01-15 10:30:00,123 - myapp.db - ERROR - Query failed: timeout"


class TestDockerJsonFile(unittest.TestCase):
    def test_python_line_in_log_field(self):
        text = (
            '{"log":"%s\\n","stream":"stderr","time":"2025-01-15T10:30:00.124Z"}\n'
            '{"log":"2025-01-15 10:30:01,000 - myapp - INFO - recovered\\n","stream":"stdout","time":"2025-01-15T10:30:01.001Z"}'
        ) % RAW
        result = UniversalLogParser().parse(text)
        self.assertEqual(len(result), 2)
        rec = result[0]
        self.assertEqual(rec["level"], "ERROR")
        self.assertEqual(rec["logger"], "myapp.db")
        self.assertEqual(rec["timestamp"], "2025-01-15 10:30:00,123")
        # носитель log заменён чистым message, дублей нет
        self.assertEqual(rec["message"], "Query failed: timeout")
        self.assertNotIn("log", rec)
        self.assertEqual(rec["stream"], "stderr")
        self.assertEqual(result[1]["level"], "INFO")


class TestCsvMessageColumn(unittest.TestCase):
    def test_kibana_style_csv(self):
        text = (
            "timestamp,message,pod\n"
            '2025-01-15T10:30:00.124Z,"%s",myapp-1\n'
            '2025-01-15T10:30:01.001Z,"2025-01-15 10:30:01,000 - myapp - INFO - recovered",myapp-1\n'
        ) % RAW
        result = UniversalLogParser().parse(text)
        self.assertEqual(len(result), 2)
        rec = result[0]
        # timestamp колонки CSV не перезаписывается (setdefault)
        self.assertEqual(rec["timestamp"], "2025-01-15T10:30:00.124Z")
        self.assertEqual(rec["level"], "ERROR")
        self.assertEqual(rec["logger"], "myapp.db")
        self.assertEqual(rec["message"], "Query failed: timeout")

    def test_multiline_cell_with_traceback(self):
        """Ячейка «строка + трейсбек»: голова разобрана, хвост сохранён."""
        text = (
            "timestamp,message\n"
            '2025-01-15T10:30:00Z,"%s\n'
            "Traceback (most recent call last):\n"
            '  File ""/app/db.py"", line 42, in query\n'
            'psycopg2.OperationalError: timeout expired"\n'
        ) % RAW
        result = UniversalLogParser().parse(text)
        rec = result[0]
        self.assertEqual(rec["level"], "ERROR")
        self.assertTrue(rec["message"].startswith("Query failed: timeout"))
        self.assertIn("Traceback (most recent call last):", rec["message"])


class TestGcpTextPayload(unittest.TestCase):
    def test_text_payload_lifted(self):
        text = (
            '{"insertId":"a1","textPayload":"%s","severity":"ERROR",'
            '"timestamp":"2025-01-15T10:30:00.124Z"}\n'
            '{"insertId":"a2","textPayload":"2025-01-15 10:30:01,000 - myapp - INFO - recovered",'
            '"severity":"INFO","timestamp":"2025-01-15T10:30:01.001Z"}'
        ) % RAW
        result = UniversalLogParser().parse(text)
        rec = result[0]
        self.assertEqual(rec["level"], "ERROR")
        self.assertEqual(rec["logger"], "myapp.db")
        self.assertEqual(rec["message"], "Query failed: timeout")
        # конвертный timestamp GCP сохранён (setdefault)
        self.assertEqual(rec["timestamp"], "2025-01-15T10:30:00.124Z")


class TestProseGuard(unittest.TestCase):
    def test_prose_message_untouched(self):
        text = (
            '{"ts":"2025-01-15T10:30:00Z","message":"Information about the system"}\n'
            '{"ts":"2025-01-15T10:30:01Z","message":"Error: disk full"}'
        )
        result = UniversalLogParser().parse(text)
        self.assertEqual(result[0]["message"], "Information about the system")
        self.assertEqual(result[1]["message"], "Error: disk full")
        self.assertNotIn("level", result[0])

    def test_existing_fields_not_overwritten(self):
        # одиночный JSON-объект parse() возвращает dict (не список)
        text = (
            '{"level":"warn","logger":"outer","message":"%s"}'
        ) % RAW
        rec = UniversalLogParser().parse(text)
        # level/logger конверта побеждают (setdefault)
        self.assertEqual(rec["level"], "warn")
        self.assertEqual(rec["logger"], "outer")
        self.assertEqual(rec["message"], "Query failed: timeout")

    def test_non_string_carrier_untouched(self):
        text = '{"ts":"2025-01-15T10:30:00Z","log":{"nested":"obj"},"message":"ok"}'
        rec = UniversalLogParser().parse(text)
        self.assertEqual(rec["log"], {"nested": "obj"})
        self.assertEqual(rec["message"], "ok")


if __name__ == "__main__":
    unittest.main()
