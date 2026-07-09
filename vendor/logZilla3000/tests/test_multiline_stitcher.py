"""Склейка multiline-блоков в текстовом потоке + no-loss фолбэк JSONL.

Принципы (см. обсуждение «слипания» и всеядности):
- меньше частных случаев: одно правило «headless-строка после маркера — это
  продолжение записи» вместо спецобработки каждого формата трейсбека;
- читаемый выход: message записи остаётся строкой лога, тело блока — в
  traceback, извлечённые type/frames — отдельными полями; проза не слипается;
- no-loss: не-JSON строки в JSONL-потоке не выбрасываются молча.
"""

import unittest

from logZilla3000 import UniversalLogParser


class TestJavaStacktraceInStream(unittest.TestCase):
    TEXT = (
        "2025-01-15 10:30:00,123 INFO  [main] com.foo.App - Application started\n"
        "2025-01-15 10:30:05,456 ERROR [http-nio-8080-exec-1] com.foo.UserService - Failed to load user\n"
        'java.lang.NullPointerException: Cannot invoke "User.getName()" because "user" is null\n'
        "\tat com.foo.UserService.load(UserService.java:42)\n"
        "\tat com.foo.UserController.get(UserController.java:17)\n"
        "Caused by: java.sql.SQLException: Connection is closed\n"
        "\tat com.zaxxer.hikari.pool.ProxyConnection.checkClosed(ProxyConnection.java:490)\n"
        "\t... 2 more\n"
        "2025-01-15 10:30:06,000 INFO  [main] com.foo.App - Recovered\n"
    )

    def test_three_records_not_ten(self):
        result = UniversalLogParser().parse(self.TEXT)
        self.assertEqual(len(result), 3)

    def test_stacktrace_attached_to_error_record(self):
        result = UniversalLogParser().parse(self.TEXT)
        err = result[1]
        self.assertEqual(err["level"], "ERROR")
        # message остаётся чистой строкой лога — стек не замусоривает её
        self.assertEqual(err["message"], "Failed to load user")
        self.assertIn("at com.foo.UserService.load", err["traceback"])
        self.assertIn("Caused by: java.sql.SQLException", err["traceback"])
        self.assertEqual(err["type"], "java.lang.NullPointerException")

    def test_surrounding_records_clean(self):
        result = UniversalLogParser().parse(self.TEXT)
        self.assertEqual(result[0]["message"], "Application started")
        self.assertNotIn("traceback", result[0])
        self.assertEqual(result[2]["message"], "Recovered")
        self.assertNotIn("traceback", result[2])


class TestPythonTracebacksInStream(unittest.TestCase):
    def test_multiple_tracebacks_attach_to_own_records(self):
        parts = []
        for k in range(3):
            parts.append(f"2025-01-15 10:30:0{k},000 - myapp - INFO - batch {k} start")
            parts.append("Traceback (most recent call last):")
            parts.append(f'  File "/app/w{k}.py", line {k + 1}, in run')
            parts.append("    do_work()")
            parts.append(f"RuntimeError: batch {k} failed")
        result = UniversalLogParser().parse("\n".join(parts))

        self.assertEqual(len(result), 3)
        for k, rec in enumerate(result):
            self.assertEqual(rec["type"], "RuntimeError")
            self.assertEqual(rec["frames"], [
                {"file": f"/app/w{k}.py", "line": k + 1, "function": "run"}
            ])
            # каждый трейсбек приклеен к СВОЕЙ записи, фреймы не слиплись
            self.assertEqual(len(rec["frames"]), 1)


class TestGoPanicInStream(unittest.TestCase):
    def test_panic_becomes_record_with_dump_attached(self):
        """panic-строка — своя запись-событие (PANIC→FATAL из канон-карты
        уровней), дамп горутин клеится к ней; предшествующий лог не теряется."""
        text = (
            "2025/01/15 10:30:00 handling request id=7\n"
            "panic: runtime error: invalid memory address or nil pointer dereference\n"
            "[signal SIGSEGV: segmentation violation code=0x1 addr=0x0 pc=0x4a2b1c]\n"
            "goroutine 17 [running]:\n"
            "main.(*Server).handle(0x0, 0xc000010200)\n"
            "\t/src/server.go:87 +0x1c\n"
        )
        result = UniversalLogParser().parse(text)
        self.assertEqual(len(result), 2)
        self.assertEqual(result[0]["message"], "handling request id=7")
        rec = result[1]
        self.assertEqual(rec["type"], "panic")
        self.assertEqual(rec["level"], "FATAL")
        self.assertIn("runtime error", rec["message"])
        self.assertIn("goroutine 17 [running]:", rec["traceback"])


class TestProseStaysPerLine(unittest.TestCase):
    def test_unstructured_prose_not_glued(self):
        text = (
            "first plain line of notes\n"
            "second plain line, no structure\n"
            "third one\n"
        )
        result = UniversalLogParser().parse(text)
        self.assertEqual(len(result), 3)
        for rec in result:
            self.assertNotIn("traceback", rec)


class TestStandaloneBlockPaste(unittest.TestCase):
    def test_pure_java_stacktrace_paste_is_one_record(self):
        text = (
            "java.lang.IllegalStateException: pool exhausted\n"
            "\tat com.foo.Pool.acquire(Pool.java:99)\n"
            "\tat com.foo.Service.run(Service.java:12)\n"
        )
        result = UniversalLogParser().parse(text)
        self.assertEqual(len(result), 1)
        self.assertEqual(result[0]["type"], "java.lang.IllegalStateException")
        self.assertIn("at com.foo.Pool.acquire", result[0]["traceback"])


class TestJsonlNoSilentDrop(unittest.TestCase):
    def test_mixed_stream_keeps_text_lines(self):
        text = (
            '{"ts":"2025-01-15T10:30:00Z","level":"info","msg":"ok 1"}\n'
            "2025-01-15 10:30:01 ERROR plain text error\n"
            '{"ts":"2025-01-15T10:30:02Z","level":"info","msg":"ok 2"}\n'
            '{"ts":"2025-01-15T10:30:03Z","level":"info","msg":"ok 3"}\n'
        )
        result = UniversalLogParser().parse(text)
        self.assertEqual(len(result), 4)
        plain = result[1]
        # текстовая строка не выброшена и разобрана структурно
        self.assertEqual(plain["level"], "ERROR")
        self.assertEqual(plain["message"], "plain text error")

    def test_truncated_json_line_preserved(self):
        text = (
            '{"ts":"2025-01-15T10:30:00Z","level":"info","msg":"ok 1"}\n'
            '{"ts":"2025-01-15T10:30:01Z","level":"error","msg":"boom","err":"conn\n'
            '{"ts":"2025-01-15T10:30:02Z","level":"info","msg":"ok 2"}\n'
        )
        result = UniversalLogParser().parse(text)
        self.assertEqual(len(result), 3)
        self.assertIn("boom", str(result[1].get("message", "")))

    def test_pathologically_deep_whole_doc_does_not_crash(self):
        """Бомба вложенности как ЦЕЛЫЙ документ (не строка JSONL) — тоже не падает."""
        deep = '{"a":' * 1000 + "1" + "}" * 1000
        result = UniversalLogParser().parse(deep)
        recs = result if isinstance(result, list) else [result]
        self.assertEqual(len(recs), 1)  # строка сохранена, парс не упал

    def test_pathologically_deep_json_line_does_not_crash(self):
        deep = '{"a":' * 1000 + "1" + "}" * 1000
        text = (
            '{"ts":"2025-01-15T10:30:00Z","level":"info","msg":"ok"}\n'
            + deep + "\n"
            + '{"ts":"2025-01-15T10:30:02Z","level":"info","msg":"ok 2"}\n'
        )
        result = UniversalLogParser().parse(text)  # не должен упасть
        self.assertEqual(len(result), 3)


if __name__ == "__main__":
    unittest.main()
