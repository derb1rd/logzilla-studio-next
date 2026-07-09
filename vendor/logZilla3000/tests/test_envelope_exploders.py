"""Эксплодеры конвертов API хранилищ: Loki query_range и ES/OpenSearch _search.

Сырой ответ API — один JSON-объект-конверт; без разворачивания он оставался
одной гигантской вложенной записью (ни фильтра по уровню, ни таблицы).
"""

import unittest

from logZilla3000 import UniversalLogParser


LOKI_TEXT = (
    '{"status":"success","data":{"resultType":"streams","result":[{'
    '"stream":{"app":"myapp","namespace":"prod"},'
    '"values":['
    '["1736937000123000000","2025-01-15 10:30:00,123 - myapp.db - ERROR - Query failed: timeout"],'
    '["1736937001000000000","2025-01-15 10:30:01,000 - myapp - INFO - recovered"]'
    ']}]}}'
)

LOKI_ZAP = (
    '{"status":"success","data":{"resultType":"streams","result":[{'
    '"stream":{"app":"payments"},'
    '"values":['
    '["1736937001456000000","{\\"level\\":\\"error\\",\\"msg\\":\\"query failed\\",\\"error\\":\\"context deadline exceeded\\"}"],'
    '["1736937000123000000","{\\"level\\":\\"info\\",\\"msg\\":\\"server started\\",\\"port\\":8080}"]'
    ']}]}}'
)

ES_HITS = (
    '{"took":3,"timed_out":false,"hits":{"total":{"value":2},"hits":['
    '{"_index":"logs-2025.01.15","_id":"abc1","_source":{'
    '"@timestamp":"2025-01-15T10:30:01.456Z","level":"error","message":"query failed","pod":"payments-1"}},'
    '{"_index":"logs-2025.01.15","_id":"abc2","_source":{'
    '"@timestamp":"2025-01-15T10:30:00.123Z","level":"info","message":"server started","pod":"payments-1"}}'
    ']}}'
)


class TestLokiExplode(unittest.TestCase):
    def test_text_lines_become_records(self):
        result = UniversalLogParser().parse(LOKI_TEXT)
        self.assertIsInstance(result, list)
        self.assertEqual(len(result), 2)
        rec = result[0]
        # строка разобрана головой: level/logger/message
        self.assertEqual(rec["level"], "ERROR")
        self.assertEqual(rec["logger"], "myapp.db")
        self.assertEqual(rec["message"], "Query failed: timeout")
        # timestamp из самой строки побеждает (setdefault), labels добавлены
        self.assertEqual(rec["timestamp"], "2025-01-15 10:30:00,123")
        self.assertEqual(rec["app"], "myapp")

    def test_json_payload_lines_lifted(self):
        result = UniversalLogParser().parse(LOKI_ZAP)
        self.assertEqual(len(result), 2)
        rec = result[0]
        self.assertEqual(rec["level"], "error")
        self.assertEqual(rec["msg"], "query failed")
        self.assertEqual(rec["app"], "payments")
        # payload без своего timestamp → ISO из наносекундного epoch
        self.assertEqual(rec["timestamp"], "2025-01-15T10:30:01.456000Z")


class TestEsHitsExplode(unittest.TestCase):
    def test_sources_become_records(self):
        result = UniversalLogParser().parse(ES_HITS)
        self.assertIsInstance(result, list)
        self.assertEqual(len(result), 2)
        rec = result[0]
        self.assertEqual(rec["level"], "error")
        self.assertEqual(rec["message"], "query failed")
        self.assertEqual(rec["pod"], "payments-1")
        self.assertEqual(rec["id"], "abc1")


class TestNoFalsePositives(unittest.TestCase):
    def test_ordinary_json_object_untouched(self):
        text = '{"data":{"result":"ok"},"hits":5,"config":{"port":8080}}'
        result = UniversalLogParser().parse(text)
        self.assertIsInstance(result, dict)
        self.assertEqual(result["hits"], 5)

    def test_empty_loki_result_untouched(self):
        text = '{"status":"success","data":{"resultType":"streams","result":[]}}'
        result = UniversalLogParser().parse(text)
        self.assertIsInstance(result, dict)


if __name__ == "__main__":
    unittest.main()
