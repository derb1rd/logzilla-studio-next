"""Регрессии «слипания строк в блоки» (найдены синтетическими батареями).

Два механизма склеивали/теряли строки на коротких выгрузках из логохранилок:

1. Захват python_traceback: короткий (≤60 строк) текст с трейсбеком ГДЕ УГОДНО
   внутри целиком схлопывался в одну запись — соседние лог-строки терялись,
   фреймы разных трейсбеков слипались в один список. Теперь безусловный захват
   только для настоящего paste-трейсбека (маркер в первых 3 непустых строках,
   ≥90% строк после — тело трейсбека).

2. repair_virtualized_list_duplication: `\\s+` в регэкспе переходил через \\n,
   и настоящие соседние записи «ts ts LEVEL» с пустым message (heartbeat)
   удалялись как дубль-артефакт. Теперь lookahead требует ТОТ ЖЕ timestamp.
"""

import unittest

from logZilla3000 import UniversalLogParser
from logZilla3000.detectors import FormatDetector, LogFormat
from logZilla3000.cleaners import repair_virtualized_list_duplication


PY_TB = (
    "Traceback (most recent call last):\n"
    '  File "/app/db.py", line 42, in query\n'
    "    cur.execute(sql)\n"
    "psycopg2.OperationalError: timeout expired"
)


class TestTracebackNoHijackOfShortExports(unittest.TestCase):
    """Короткая выгрузка с трейсбеком внутри — НЕ единый python_traceback."""

    def test_stream_with_multiple_tracebacks_not_collapsed(self):
        """Поток «лог, трейсбек, лог, трейсбек, ...» не слипается в 1 блок
        (раньше фреймы всех трейсбеков сливались в один список)."""
        parts = []
        for k in range(3):
            parts.append(f"2025-01-15 10:30:0{k},000 - myapp - INFO - batch {k} start")
            parts.append("Traceback (most recent call last):")
            parts.append(f'  File "/app/w{k}.py", line {k + 1}, in run')
            parts.append("    do_work()")
            parts.append(f"RuntimeError: batch {k} failed")
        text = "\n".join(parts)

        self.assertNotEqual(FormatDetector().detect(text), LogFormat.PYTHON_TRACEBACK)
        result = UniversalLogParser().parse(text)
        # Все три INFO-записи на месте (раньше — 1 запись на весь текст).
        infos = [r for r in result if r.get("level") == "INFO"]
        self.assertEqual(len(infos), 3)

    def test_docker_jsonfile_with_traceback_stays_jsonl(self):
        """docker json-file (обёртка {"log": ...}) с трейсбеком в payload —
        это JSONL по числу записей, а не один traceback-блок."""
        text = "\n".join([
            '{"log":"2025-01-15 10:30:00,123 - myapp.db - ERROR - Query failed\\n","stream":"stderr","time":"2025-01-15T10:30:00.124Z"}',
            '{"log":"Traceback (most recent call last):\\n","stream":"stderr","time":"2025-01-15T10:30:00.125Z"}',
            '{"log":"  File \\"/app/db.py\\", line 42, in query\\n","stream":"stderr","time":"2025-01-15T10:30:00.126Z"}',
            '{"log":"psycopg2.OperationalError: timeout expired\\n","stream":"stderr","time":"2025-01-15T10:30:00.127Z"}',
            '{"log":"2025-01-15 10:30:01,000 - myapp - INFO - recovered\\n","stream":"stdout","time":"2025-01-15T10:30:01.001Z"}',
        ])
        self.assertEqual(FormatDetector().detect(text), LogFormat.JSONL)
        result = UniversalLogParser().parse(text)
        self.assertEqual(len(result), 5)

    def test_journalctl_wrapped_traceback_stays_syslog(self):
        """journalctl-обёртка (BSD-syslog head) с трейсбеком в message —
        syslog-записи, а не один traceback-блок."""
        text = "\n".join([
            "Jan 15 10:30:00 prod-host myapp[4242]: 2025-01-15 10:30:00,123 - myapp.db - ERROR - Query failed",
            "Jan 15 10:30:00 prod-host myapp[4242]: Traceback (most recent call last):",
            'Jan 15 10:30:00 prod-host myapp[4242]:   File "/app/db.py", line 42, in query',
            "Jan 15 10:30:00 prod-host myapp[4242]: psycopg2.OperationalError: timeout expired",
            "Jan 15 10:30:01 prod-host myapp[4242]: 2025-01-15 10:30:01,000 - myapp - INFO - recovered",
        ])
        self.assertEqual(FormatDetector().detect(text), LogFormat.SYSLOG)
        result = UniversalLogParser().parse(text)
        self.assertEqual(len(result), 5)

    def test_kibana_csv_with_traceback_cell_stays_csv(self):
        """Kibana CSV с многострочным трейсбеком в закавыченной ячейке —
        CSV, а не traceback-блок."""
        text = (
            '"@timestamp",message,"log.level"\n'
            '"2025-01-15T10:30:00.123Z","ERROR Query failed",error\n'
            '"2025-01-15T10:30:00.223Z","Traceback (most recent call last):\n'
            '  File ""/app/db.py"", line 42, in query\n'
            'psycopg2.OperationalError: timeout expired",error\n'
            '"2025-01-15T10:30:01.000Z","INFO recovered",info\n'
        )
        self.assertEqual(FormatDetector().detect(text), LogFormat.CSV)
        result = UniversalLogParser().parse(text)
        self.assertEqual(len(result), 3)


class TestTracebackPasteStillCaptured(unittest.TestCase):
    """Настоящие paste-трейсбеки по-прежнему захватываются целиком."""

    def test_pure_traceback_paste(self):
        self.assertEqual(FormatDetector().detect(PY_TB), LogFormat.PYTHON_TRACEBACK)
        result = UniversalLogParser().parse(PY_TB)
        self.assertEqual(len(result), 1)
        self.assertEqual(result[0]["type"], "psycopg2.OperationalError")

    def test_log_line_then_traceback_paste(self):
        """1-2 строки обвязки перед трейсбеком — всё ещё один paste."""
        text = (
            "2025-01-15 10:30:00,124 - myapp.db - ERROR - unhandled\n" + PY_TB
        )
        self.assertEqual(FormatDetector().detect(text), LogFormat.PYTHON_TRACEBACK)
        result = UniversalLogParser().parse(text)
        self.assertEqual(len(result), 1)
        self.assertEqual(result[0]["type"], "psycopg2.OperationalError")

    def test_chained_traceback_single_paste(self):
        """Chained-трейсбек (два заголовка через 'During handling...') —
        один paste, а не «несколько трейсбеков»."""
        text = (
            "Traceback (most recent call last):\n"
            '  File "/app/a.py", line 1, in f\n'
            "    inner()\n"
            "ValueError: bad value\n"
            "\n"
            "During handling of the above exception, another exception occurred:\n"
            "\n"
            "Traceback (most recent call last):\n"
            '  File "/app/b.py", line 9, in g\n'
            "    handle()\n"
            "KeyError: 'missing'\n"
        )
        self.assertEqual(FormatDetector().detect(text), LogFormat.PYTHON_TRACEBACK)
        result = UniversalLogParser().parse(text)
        self.assertEqual(len(result), 1)


class TestDupRunRepairSparesRealRecords(unittest.TestCase):
    """repair_virtualized_list_duplication не должен есть настоящие строки."""

    def test_heartbeat_lines_with_empty_message_preserved(self):
        """Соседние записи «ts ts LEVEL» с пустым message и РАЗНЫМИ ts —
        настоящие записи, а не дубль-артефакт (раньше молча удалялись)."""
        text = (
            "2025-01-15T10:30:00.123Z 2025-01-15T10:30:00.123Z INFO\n"
            "2025-01-15T10:30:01.456Z 2025-01-15T10:30:01.456Z ERROR connection lost\n"
            "2025-01-15T10:30:02.789Z 2025-01-15T10:30:02.789Z INFO\n"
            "2025-01-15T10:30:03.000Z 2025-01-15T10:30:03.000Z WARN queue full"
        )
        self.assertEqual(repair_virtualized_list_duplication(text), text)
        result = UniversalLogParser().parse(text)
        self.assertEqual(len(result), 4)
        self.assertEqual(
            [r.get("level") for r in result], ["INFO", "ERROR", "INFO", "WARN"]
        )

    def test_growing_dup_artifact_still_repaired(self):
        """Артефакт виртуализированного списка (копии с ТЕМ ЖЕ ts) —
        по-прежнему схлопывается до содержательной копии."""
        corrupted = (
            "2026-06-18T10:59:43.139+0000 2026-06-18T10:59:43.139+0000 DEBUG "
            "2026-06-18T10:59:43.139+0000 2026-06-18T10:59:43.139+0000 DEBUG "
            "2026-06-18T10:59:43.139+0000 2026-06-18T10:59:43.139+0000 DEBUG "
            "msg=headers category=APP service_name=ais-proxy app="
        )
        repaired = repair_virtualized_list_duplication(corrupted)
        self.assertEqual(
            repaired,
            "2026-06-18T10:59:43.139+0000 2026-06-18T10:59:43.139+0000 DEBUG "
            "msg=headers category=APP service_name=ais-proxy app=",
        )

    def test_two_records_each_with_dup_artifact(self):
        """Артефакт на двух записях подряд (у каждой свой ts) — чинятся обе,
        содержательные копии не задеты."""
        corrupted = (
            "2026-06-18T10:59:43.139+0000 2026-06-18T10:59:43.139+0000 DEBUG "
            "2026-06-18T10:59:43.139+0000 2026-06-18T10:59:43.139+0000 DEBUG "
            "msg=first category=APP service_name=svc app=\n"
            "2026-06-18T10:59:44.000+0000 2026-06-18T10:59:44.000+0000 INFO "
            "2026-06-18T10:59:44.000+0000 2026-06-18T10:59:44.000+0000 INFO "
            "msg=second category=APP service_name=svc app="
        )
        result = UniversalLogParser().parse(corrupted)
        self.assertEqual(len(result), 2)
        self.assertEqual(result[0]["message"], "first")
        self.assertEqual(result[1]["message"], "second")


if __name__ == "__main__":
    unittest.main()
