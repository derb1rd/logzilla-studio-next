"""Тесты сборки NDJSON-записей из сырых строк лога пода (app/k8s/client.py).

Регрессия: `timestamps=true` заставляет K8s подставлять RFC3339-метку перед
каждой строкой лога. Если оставить её внутри значения, строка со структурированным
JSON-логом приложения перестаёт начинаться с '{', и ядро больше не разворачивает
вложенный payload в отдельные поля (level/service_name/req_id/...).
"""

import json

from app.k8s.client import build_log_record, split_k8s_timestamp

_JSON_LOG_LINE = (
    '2026-07-06T08:24:41.790014605Z {"level":"INFO","category":"APP",'
    '"service_name":"back","req_id":"DF878F2BBCBF1E9E74D48DED3989A96B",'
    '"method":"GET","url":"/metrics","msg":"Start handling request"}'
)

_PLAIN_LOG_LINE = "2026-07-06T08:24:41.790014605Z plain text log line, no json here"


def test_split_k8s_timestamp_extracts_prefix():
    content, ts = split_k8s_timestamp(_JSON_LOG_LINE)
    assert ts == "2026-07-06T08:24:41.790014605Z"
    assert content.startswith("{")


def test_split_k8s_timestamp_noop_without_prefix():
    content, ts = split_k8s_timestamp('{"level":"INFO"}')
    assert ts is None
    assert content == '{"level":"INFO"}'


def test_build_log_record_flattens_json_log_line():
    record = build_log_record("api-7f9c", _JSON_LOG_LINE)
    # Поля приложения должны остаться ПЛОСКИМИ на верхнем уровне — иначе
    # детекция level/source по top-level ключам (parse_service._record_level,
    # web/core.js sourceOf) их не увидит.
    assert record["level"] == "INFO"
    assert record["service_name"] == "back"
    assert record["req_id"] == "DF878F2BBCBF1E9E74D48DED3989A96B"
    assert record["method"] == "GET"
    assert record["container_name"] == "api-7f9c"
    assert record["k8s_ts"] == "2026-07-06T08:24:41.790014605Z"
    assert "log" not in record  # не завёрнуто — исходный JSON слит плоско


def test_build_log_record_does_not_override_existing_container_name():
    line = '2026-07-06T08:24:41Z {"level":"INFO","container_name":"already-set"}'
    record = build_log_record("api-7f9c", line)
    assert record["container_name"] == "already-set"


def test_build_log_record_wraps_plain_text():
    record = build_log_record("api-7f9c", _PLAIN_LOG_LINE)
    assert record["container_name"] == "api-7f9c"
    assert record["log"] == "plain text log line, no json here"
    assert record["k8s_ts"] == "2026-07-06T08:24:41.790014605Z"


def test_build_log_record_result_is_json_serializable():
    record = build_log_record("api-7f9c", _JSON_LOG_LINE)
    # Должно сериализоваться без исключений и без двойного экранирования кавычек
    # (регрессия: оборачивание JSON-контента в строку "log" давало битый JSON
    # при печати наивной конкатенацией без json.dumps).
    dumped = json.dumps(record, ensure_ascii=False)
    reparsed = json.loads(dumped)
    assert reparsed == record
