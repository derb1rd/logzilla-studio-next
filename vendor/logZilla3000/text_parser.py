"""
Структурный разбор «произвольных» текстовых логов без пользовательского паттерна.

Самый частый формат логов в проде — это НЕ Apache/Nginx/CSV, а строка вида

    2025-01-15 10:30:00,123 INFO  [main] com.foo.Bar - Application started
    2025-01-15T10:30:00.123Z ERROR something failed
    I0102 03:04:05.123456  1234 server.go:42] Starting server   (klog/glog)

Раньше такие строки уезжали в «извлечение полей регэкспами» (extract_fields),
где \\b\\d{3}\\b ловил миллисекунды как http_status, а {...} — как json_snippet.
Результат — мусорные поля и потеря структуры (timestamp/level/message).

Этот модуль разбирает строку по «голове»: timestamp → level → thread → logger,
остаток — message. Если ни timestamp, ни level не нашлись, строка считается
неструктурированной и возвращается как None (вызывающий обернёт в {"message": ...}).
Никакого «угадывания» лишних полей — только то, что реально стоит в начале строки.
"""

import json
import re
from typing import Any, Optional

from .message_expander import (
    _decode_unicode_escapes,
    _expand_nested_strings,
    object_depth_exceeds,
    source_may_exceed_depth,
)
from .multiline_parser import (
    _PY_TB_HEADER,
    _GO_PANIC_LINE,
    _GO_GOROUTINE,
    _extract_py_exception,
    _extract_frames,
)

# --- Уровни логирования: распознавание и канонизация ----------------------
# Канонизируем синонимы к одному виду, чтобы фильтрация по уровню и группировка
# были предсказуемыми (WARNING/WARN → WARN, ERR → ERROR и т.д.).
_LEVEL_CANON: dict[str, str] = {
    "TRACE": "TRACE", "FINEST": "TRACE", "FINER": "TRACE",
    "DEBUG": "DEBUG", "FINE": "DEBUG", "DBG": "DEBUG", "VERBOSE": "DEBUG",
    "INFO": "INFO", "INFORMATION": "INFO", "NOTICE": "INFO",
    "WARN": "WARN", "WARNING": "WARN",
    "ERROR": "ERROR", "ERR": "ERROR", "SEVERE": "ERROR",
    "CRIT": "CRITICAL", "CRITICAL": "CRITICAL",
    "ALERT": "ALERT", "EMERG": "EMERG", "EMERGENCY": "EMERG",
    "FATAL": "FATAL", "PANIC": "FATAL",
}
# Сортируем по убыванию длины, чтобы WARNING матчился раньше WARN и т.п.
_LEVEL_ALT = "|".join(
    sorted((re.escape(k) for k in _LEVEL_CANON), key=len, reverse=True)
)

# Таймстамп в начале строки. Допускаем необязательную обёртку в [...].
# Порядок важен: ISO (с T или пробелом) — первым, как самый частый и однозначный.
_TS_PATTERNS: tuple[re.Pattern, ...] = (
    # ISO-8601: 2025-01-15T10:30:00.123Z / 2025-01-15 10:30:00,123 +03:00
    re.compile(
        r"\[?(?P<ts>\d{4}-\d{2}-\d{2}[T ]\d{2}:\d{2}:\d{2}"
        r"(?:[.,]\d{1,9})?(?:\s?Z|\s?[+-]\d{2}:?\d{2})?)\]?"
    ),
    # YYYY/MM/DD HH:MM:SS — Go log по умолчанию, nginx error.log, и т.п.
    re.compile(
        r"\[?(?P<ts>\d{4}/\d{2}/\d{2}[ T]\d{2}:\d{2}:\d{2}(?:[.,]\d{1,9})?)\]?"
    ),
    # Apache/Nginx-стиль внутри строки логов приложений: 10/Oct/2000:13:55:36 -0700
    re.compile(
        r"\[?(?P<ts>\d{1,2}/[A-Za-z]{3}/\d{4}:\d{2}:\d{2}:\d{2}"
        r"(?:\s[+-]\d{4})?)\]?"
    ),
    # BSD-syslog: Jan 15 10:30:00
    re.compile(r"\[?(?P<ts>[A-Z][a-z]{2}\s+\d{1,2}\s+\d{2}:\d{2}:\d{2})\]?"),
    # Европейский/американский: 15.01.2025 10:30:00 / 01/15/2025 10:30:00
    re.compile(
        r"\[?(?P<ts>\d{2}[/.]\d{2}[/.]\d{2,4}[ T]\d{2}:\d{2}:\d{2}"
        r"(?:[.,]\d{1,9})?)\]?"
    ),
    # Только время (без даты): 10:30:00.123 — частая «голова» в дев-логах
    re.compile(r"\[?(?P<ts>\d{2}:\d{2}:\d{2}(?:[.,]\d{1,9})?)\]?"),
)

# Уровень: возможно в [..] или (..), возможно с ведущим/замыкающим разделителем.
_LEVEL_RE = re.compile(
    r"^[\[(]?\s*(?P<level>" + _LEVEL_ALT + r")\s*[\])]?(?=$|[\s:;,\]\-|])",
    re.IGNORECASE,
)

# Поток/контекст в квадратных скобках сразу после уровня: [main], [pool-1-thread-2]
_THREAD_RE = re.compile(r"^\[(?P<thread>[^\]]{1,80})\]\s*")

# Логгер с разделителем: "com.foo.Bar - " или "com.foo.Bar: ".
# Требуем точку в имени, иначе бы съедали первое слово обычного сообщения.
_LOGGER_RE = re.compile(r"^(?P<logger>[A-Za-z_][\w$]*(?:\.[A-Za-z_][\w$]*)+)\s*[-:]\s+")

# Формат Python logging по умолчанию: "<ts> - <logger> - <LEVEL> - <message>"
# (т.е. имя логгера стоит ПЕРЕД уровнем). Срабатывает только когда уровень не
# нашёлся в голове. Ведущий и замыкающий разделители поглощаем.
_LOGGER_THEN_LEVEL_RE = re.compile(
    r"^[-\s]*(?P<logger>[A-Za-z_][\w.$]*)\s*[-:]\s*"
    r"(?P<level>" + _LEVEL_ALT + r")\b[-:\s]*",
    re.IGNORECASE,
)

# klog/glog (компоненты Kubernetes): Lmmdd hh:mm:ss.uuuuuu threadid file:line] msg
_KLOG_RE = re.compile(
    r"^(?P<lvl>[IWEF])(?P<md>\d{4})\s+(?P<time>\d{2}:\d{2}:\d{2}\.\d+)\s+"
    r"(?P<tid>\d+)\s+(?P<loc>[^\]]+):(?P<line>\d+)\]\s?(?P<message>.*)$"
)
_KLOG_LEVEL = {"I": "INFO", "W": "WARN", "E": "ERROR", "F": "FATAL"}

# «Хвост» полей без кавычек, характерный для python-приложений на структурном
# логгере, который не экранирует пробелы в значении msg (например прокси-сервисы
# на structlog/logging: "msg=<свободный текст> [user_id=...] category=APP
# service_name=svc-name app=..."). У category/service_name/app/user_id значения
# никогда не содержат пробелов, поэтому хвост снимается однозначно — в отличие от
# самого msg, чьи границы без кавычек не определить.
_KV_TAIL_RE = re.compile(
    r"^(?P<body>.*?)"
    r"(?:\s+user_id=(?P<user_id>\S*))?"
    r"\s+category=(?P<category>\S+)"
    r"\s+service_name=(?P<service_name>\S+)"
    r"\s+app=(?P<app>\S*)"
    r"\s*$"
)
# Свободный текст события в этом же семействе логов идёт под ключом msg= —
# отрезаем префикс, чтобы message не начинался с "msg=".
_MSG_PREFIX_RE = re.compile(r"^msg=")


def canon_level(token: str) -> str:
    """Приводит распознанный уровень к каноническому виду."""
    return _LEVEL_CANON.get(token.upper(), token.upper())


# Преамбула экспорта Grafana/Loki Explore — не записи лога, а метаданные выгрузки.
# Те же строки распознаёт loki_nginx-конвертер; в текстовом пути их надо отсеять,
# иначе они засоряют предпросмотр как фейковые записи {"message": "..."}.
_LOKI_EXPORT_META = re.compile(
    r"^(?:Common labels:|Line limit:|Total bytes processed:)\s"
)


def is_export_metadata(line: str) -> bool:
    """True для строк-метаданных экспорта Loki/Grafana (не лог-записи)."""
    return bool(_LOKI_EXPORT_META.match(line.strip()))


def _norm_json_key(key: str) -> str:
    """Нормализация ключа поднятого JSON-поля (lower + snake), как в конвертере."""
    key = re.sub(r"[^\w]+", "_", key.strip().lower())
    return re.sub(r"_+", "_", key).strip("_")


def _json_object_payload(text: str) -> Optional[dict]:
    """Если text — целиком JSON-объект, возвращает его dict, иначе None.

    Частый случай: экспорт Loki/Grafana и структурные логи имеют форму
    "<timestamp>\\t{json}" / "<timestamp> {json}". Тогда поля payload (level,
    service_name, trace_id, ...) — это и есть поля записи, а не текст message.
    """
    s = text.strip()
    if not (s.startswith("{") and s.endswith("}")):
        return None
    try:
        obj = json.loads(s)
    except (json.JSONDecodeError, ValueError, RecursionError):
        return None
    if not isinstance(obj, dict):
        return None
    if source_may_exceed_depth(s) and object_depth_exceeds(obj):
        # Бомба вложенности — оставляем строкой message (см. object_depth_exceeds)
        return None
    return obj


def _parse_klog(line: str) -> Optional[dict[str, Any]]:
    m = _KLOG_RE.match(line)
    if not m:
        return None
    md = m.group("md")
    return {
        "timestamp": f"{md[:2]}-{md[2:]} {m.group('time')}",
        "level": _KLOG_LEVEL[m.group("lvl")],
        "tid": int(m.group("tid")),
        "source": f"{m.group('loc')}:{m.group('line')}",
        "message": m.group("message"),
    }


# ── Network error enrichment ───────────────────────────────────────────────
# Go stdlib сетевые ошибки: dial tcp IP:PORT, dial tcp: lookup HOSTNAME,
# read tcp SRC->DST:PORT, rpc error: code = X, context deadline exceeded.
# Все паттерны применяются к полю message после base-парсинга.

_NET_DIAL_IP = re.compile(
    r"(?:dial|connect)\s+(?P<proto>\w+)\s+(?P<addr>[\d.]+):(?P<port>\d+)",
    re.IGNORECASE,
)
_NET_DIAL_LOOKUP = re.compile(
    r"dial\s+\w+:\s+lookup\s+(?P<host>[^\s:]+)",
    re.IGNORECASE,
)
_NET_READ_TCP = re.compile(
    r"read\s+\w+\s+\S+-+>(?P<addr>[\d.]+):(?P<port>\d+)",
    re.IGNORECASE,
)
_NET_RPC = re.compile(
    r"rpc\s+error:\s+code\s*=\s*(?P<code>\w+)",
    re.IGNORECASE,
)
_NET_CONTEXT_DEADLINE = re.compile(
    r"context\s+(?:deadline\s+exceeded|canceled)|Client\.Timeout\s+exceeded",
    re.IGNORECASE,
)
_NET_ERROR_REASON = re.compile(
    r"\b(?P<reason>connection\s+refused|i/o\s+timeout|connection\s+reset\s+by\s+peer"
    r"|no\s+route\s+to\s+host|network\s+is\s+unreachable|address\s+already\s+in\s+use)\b",
    re.IGNORECASE,
)


def enrich_network_error(rec: dict[str, Any]) -> dict[str, Any]:
    """Добавляет структурированные поля для Go-сетевых ошибок (text-путь).

    Из "dial tcp 10.0.0.5:5558: connect: connection refused" извлекает
    error_proto, error_addr, error_port, error_type — без перезаписи
    существующих полей. Не применяется к структурированному JSON-пути
    (там уже есть level/service и нужный контекст).
    """
    msg = str(rec.get("message") or "")
    if not msg:
        return rec

    found = False

    m = _NET_DIAL_IP.search(msg)
    if m:
        rec.setdefault("error_proto", m.group("proto"))
        rec.setdefault("error_addr", m.group("addr"))
        rec.setdefault("error_port", int(m.group("port")))
        found = True

    if not found:
        m = _NET_DIAL_LOOKUP.search(msg)
        if m:
            rec.setdefault("error_proto", "tcp")
            rec.setdefault("error_addr", m.group("host"))
            found = True

    if not found:
        m = _NET_READ_TCP.search(msg)
        if m:
            rec.setdefault("error_proto", "tcp")
            rec.setdefault("error_addr", m.group("addr"))
            rec.setdefault("error_port", int(m.group("port")))
            found = True

    m = _NET_RPC.search(msg)
    if m:
        rec.setdefault("rpc_code", m.group("code"))
        found = True

    if _NET_CONTEXT_DEADLINE.search(msg):
        rec.setdefault("error_type", "timeout")
        found = True

    if found:
        m = _NET_ERROR_REASON.search(msg)
        if m:
            rec.setdefault("error_type", m.group("reason").lower().replace(" ", "_"))
        rec.setdefault("level", "ERROR")

    return rec


# ── Второй проход: сырая строка приложения внутри поля записи ───────────────
# Сборщики логов кладут исходную строку приложения в строковое поле конверта:
# docker json-file → log, CloudWatch → @message, GCP Logging → textPayload,
# ECS → event.original, Kibana CSV → колонка message. Внутри лежит
# "2025-01-15 10:30:00,123 - myapp.db - ERROR - Query failed" — и без второго
# прохода timestamp/level/logger остаются замурованными в строке (фильтр по
# уровню в предпросмотре не работает). Симметрично deep_expand (JSON-в-строке),
# этот проход разворачивает ТЕКСТ-в-строке через ту же грамматику головы.
#
# Гейт от прозы: подъём только если в голове значения распознался timestamp —
# «Information about the system» и «Error: disk full» не трогаются.
_RAW_LINE_CARRIERS: tuple[str, ...] = (
    "message", "msg", "log", "text_payload", "textpayload", "event_original",
)


def _lift_raw_line_field(rec: dict[str, Any], key: str) -> None:
    value = rec.get(key)
    if not isinstance(value, str):
        return
    stripped = value.strip()
    if not stripped:
        return
    # Многострочное значение (строка + трейсбек в одной ячейке): голову
    # разбираем по первой строке, хвост сохраняем в remainder.
    first, _sep, rest = stripped.partition("\n")
    parsed = parse_generic_line(first.strip())
    if not parsed or "timestamp" not in parsed:
        return

    remainder = parsed.pop("message", "")
    if rest:
        remainder = f"{remainder}\n{rest}" if remainder else rest
    for k, v in parsed.items():
        rec.setdefault(k, v)

    if key == "message":
        rec["message"] = remainder
    elif "message" not in rec:
        # Носитель без отдельного message — остаток становится message,
        # поле-конверт убираем (читаемый выход без дублей).
        del rec[key]
        rec["message"] = remainder
    else:
        rec[key] = remainder


def expand_raw_line_fields(data: Any, enabled: bool = True) -> Any:
    """Разворачивает сырую лог-строку внутри полей-носителей записи.

    Извлечённые timestamp/level/logger добавляются в запись без перезаписи
    существующих полей (setdefault); значение носителя заменяется чистым
    остатком сообщения. No-op для не-строк, многострочных блоков без головы
    и значений без таймстампа в голове.
    """
    if not enabled:
        return data
    records = data if isinstance(data, list) else [data]
    for rec in records:
        if not isinstance(rec, dict):
            continue
        for key in _RAW_LINE_CARRIERS:
            if key in rec:
                _lift_raw_line_field(rec, key)
    return data


# ── Склейка multiline в потоке ──────────────────────────────────────────────
# Одно общее правило вместо частных случаев: строка без структурной «головы»
# (нет ни таймстампа, ни уровня) — это ПРОДОЛЖЕНИЕ, а не запись. Начало блока
# распознаётся по маркерам исключений (Python/Java/Go); всё headless после
# маркера клеится к блоку до следующей структурной строки. Читаемость выхода:
# message записи остаётся чистой строкой лога, тело блока уходит в traceback,
# извлечённые type/frames — отдельными полями (как у whole-doc парсера).
#
# Обёрнутый заголовок Java-потока не считается началом: маркеры покрывают
# начало исключения, кадры и связки, а НЕ произвольный текст — прозаические
# headless-строки вне блока остаются самостоятельными {"message": ...}.
_BLOCK_START_RE = re.compile(
    r"^(?:Traceback \(most recent call last\):"          # python
    r"|Exception Group Traceback"                         # python 3.11 EG
    r"|During handling of the above exception"            # python chained
    r"|The above exception was the direct cause"          # python chained
    r'|File "'                                            # python frame (отступ снят clean'ом)
    r"|panic: |fatal error: |http: panic serving"         # go
    r"|goroutine \d+ \[[^\]]+\]:"                         # go dump
    r"|\[signal "                                         # go signal line
    r"|Exception in thread \S+"                           # java
    r"|at [\w$.<>/]+\("                                   # java frame
    r"|Caused by: "                                       # java chained
    r"|\.\.\.\s*\d+\s+more\b"                             # java elided
    r"|(?:[A-Za-z_][\w$.]*\.)?[A-Z]\w*(?:Error|Exception)\b)"  # ExcType[: msg]
)


def _apply_block(rec: dict[str, Any], block: list[str]) -> None:
    """Прикрепляет накопленный блок к записи: traceback + type/frames/level."""
    text = "\n".join(block)
    if not text:
        return
    rec["traceback"] = text

    exc_type, exc_msg = _extract_py_exception(block)
    if exc_type:
        rec.setdefault("type", exc_type)
        if exc_msg:
            rec.setdefault("message", exc_msg)

    frames = _extract_frames(text)
    if frames:
        rec.setdefault("frames", frames)

    if _PY_TB_HEADER.search(text) or exc_type:
        rec.setdefault("level", "ERROR")
    elif _GO_PANIC_LINE.search(text) or _GO_GOROUTINE.search(text):
        rec.setdefault("type", "panic")
        rec.setdefault("level", "FATAL")
    else:
        rec.setdefault("level", "ERROR")


def parse_text_stream(lines: list[str]) -> list[dict[str, Any]]:
    """Разбирает поток текстовых строк со склейкой multiline-блоков.

    Правила (в порядке применения к каждой строке):
    1. Строка со структурной головой (parse_generic_line) — новая запись,
       открытый блок закрывается.
    2. Блок открыт — строка клеится к нему (продолжение).
    3. Строка-маркер начала блока (_BLOCK_START_RE) — блок открывается и
       клеится к предыдущей записи (исключение принадлежит строке лога,
       которая его залогировала — семантика Filebeat/Fluentd). Если записей
       ещё нет или у предыдущей уже есть traceback — блок становится
       самостоятельной записью.
    4. Прочие headless-строки — самостоятельные {"message": ...} (проза
       не склеивается в блоки).
    """
    results: list[dict[str, Any]] = []
    block_anchor: Optional[dict[str, Any]] = None
    block_lines: list[str] = []

    def flush() -> None:
        nonlocal block_anchor, block_lines
        if block_anchor is not None:
            _apply_block(block_anchor, block_lines)
        block_anchor = None
        block_lines = []

    for raw in lines:
        line = raw.strip()
        if not line:
            continue
        if is_export_metadata(line):
            continue

        rec = parse_generic_line(line)
        if rec is not None:
            flush()
            results.append(enrich_network_error(rec))
            continue

        if block_anchor is not None:
            block_lines.append(line)
            continue

        if _BLOCK_START_RE.match(line):
            if results and "traceback" not in results[-1]:
                block_anchor = results[-1]
            else:
                block_anchor = {"message": line}
                results.append(block_anchor)
            block_lines.append(line)
            continue

        results.append(enrich_network_error({"message": line}))

    flush()
    return results


# Префикс docker-compose/podman-compose: "web_1  | payload" / "api | payload".
# Разбирается как элемент грамматики головы (а не документный пилер): префикс
# принимается ТОЛЬКО если остаток строки сам разобрался (ts/level/JSON-payload),
# поэтому ложных срабатываний на прозе с '|' не бывает, а имя сервиса
# сохраняется в поле container, не теряясь при снятии.
_COMPOSE_PREFIX_RE = re.compile(r"^(?P<container>[A-Za-z][\w.-]{0,63})\s*\|\s+")

# Маркеры CRI/containerd (kubectl logs без --timestamps=false, crictl logs):
# "<ts> stdout F payload" / "<ts> stderr P partial". Поток — диагностически
# ценное поле (stderr!), маркер фрагмента F/P — служебный шум.
_CRI_MARKER_RE = re.compile(r"^(?P<stream>stdout|stderr)\s+[FP]\s+")


def parse_generic_line(line: str) -> Optional[dict[str, Any]]:
    """Разбирает одну строку текстового лога в структурированную запись.

    Возвращает dict с частью полей {timestamp, level, thread, logger, message}
    либо None, если строка не выглядит как структурированный лог (нет ни
    таймстампа, ни уровня в голове).

    Обёртки контейнерных рантаймов разбираются как часть грамматики головы:
    префикс docker-compose ("web_1 | ...") даёт поле container, маркеры CRI
    ("<ts> stdout F ...") — поле stream; payload после них разбирается обычным
    порядком (в т.ч. подъём JSON-объекта).
    """
    line = line.strip()
    if not line:
        return None

    m = _COMPOSE_PREFIX_RE.match(line)
    if m:
        rest = line[m.end():]
        rec = _parse_generic_core(rest)
        if rec is None:
            # Payload без собственной головы, но целиком JSON-объект
            # ("web_1 | {json}") — поднимаем поля, как в ветке "<ts>\t{json}".
            payload = _json_object_payload(rest)
            if payload is not None:
                payload = _decode_unicode_escapes(_expand_nested_strings(payload))
                rec = {_norm_json_key(k): v for k, v in payload.items()}
        if rec is not None:
            rec.setdefault("container", m.group("container"))
            return rec
        # Префикс не подтвердился содержимым — разбираем строку как есть.

    return _parse_generic_core(line)


def _parse_generic_core(line: str) -> Optional[dict[str, Any]]:
    """Тело разбора головы строки (без обёрток): ts → level → thread → logger."""
    # klog имеет собственную жёсткую грамматику — проверяем первой.
    klog = _parse_klog(line)
    if klog is not None:
        return klog

    rec: dict[str, Any] = {}
    rest = line

    # 1. Таймстамп в начале строки.
    for pat in _TS_PATTERNS:
        m = pat.match(rest)
        if m:
            rec["timestamp"] = m.group("ts").strip()
            rest = rest[m.end():].lstrip(" \t")
            break

    # 1a'. Маркеры CRI/containerd сразу за таймстампом: "<ts> stdout F payload".
    #      Поток сохраняем полем, маркер фрагмента снимаем — payload дальше
    #      разбирается обычным порядком (двойной ts, JSON-объект, level...).
    if "timestamp" in rec:
        m = _CRI_MARKER_RE.match(rest)
        if m:
            rec["stream"] = m.group("stream")
            rest = rest[m.end():].lstrip(" \t")

    # 1a. Повторный таймстамп сразу за первым — типично для контейнеризованных
    #     приложений, где обвязка рантайма (docker/k8s) ставит свой штамп перед
    #     строкой, уже начинающейся с собственного таймстампа приложения (тот
    #     же момент времени дважды). Без этого второй таймстамп и уровень после
    #     него утекали целиком в message, а level/logger терялись.
    if "timestamp" in rec:
        for pat in _TS_PATTERNS:
            m2 = pat.match(rest)
            if m2:
                ts2 = m2.group("ts").strip()
                if ts2 != rec["timestamp"]:
                    rec["timestamp2"] = ts2
                rest = rest[m2.end():].lstrip(" \t")
                break

    # 1b. Остаток — целиком JSON-объект ("<ts>\t{json}", экспорт Loki/Grafana/ECS):
    #     поднимаем поля payload на верх записи, чтобы level/service_name/trace_id
    #     стали колонками (а не прятались в строковом message → ломая фильтр уровня
    #     в предпросмотре). Требуем таймстамп — иначе bare-{json} ловит JSON-детектор.
    if "timestamp" in rec:
        payload = _json_object_payload(rest)
        if payload is not None:
            payload = _decode_unicode_escapes(_expand_nested_strings(payload))
            for key, value in payload.items():
                rec[_norm_json_key(key)] = value
            return rec

    # 2. Уровень логирования.
    m = _LEVEL_RE.match(rest)
    if m:
        full = m.group(0)
        token = m.group("level")
        # Голый уровень БЕЗ таймстампа принимаем только если он в скобках,
        # ALL-CAPS, или сразу за ним двоеточие. Иначе проза вроде «Information
        # about the system» ложно получила бы level=INFO.
        bracketed = "[" in full or "(" in full
        followed_by_colon = rest[m.end():m.end() + 1] == ":"
        if "timestamp" in rec or bracketed or token.isupper() or followed_by_colon:
            rec["level"] = canon_level(token)
            rest = rest[m.end():].lstrip(" \t:|-")

    # 2b. Формат Python logging: "<ts> - <logger> - <LEVEL> - <msg>" — уровень не
    #     в голове, а после имени логгера. Пробуем только если уже есть таймстамп
    #     (иначе можно ошибочно срезать начало обычного сообщения).
    if "level" not in rec and "timestamp" in rec:
        m = _LOGGER_THEN_LEVEL_RE.match(rest)
        if m:
            rec["logger"] = m.group("logger")
            rec["level"] = canon_level(m.group("level"))
            rest = rest[m.end():].lstrip()

    # Если в голове не нашлось ни таймстампа, ни уровня — это не структурированный
    # лог. Пусть вызывающий положит всю строку в message.
    if "timestamp" not in rec and "level" not in rec:
        return None

    # 3. Поток/контекст в [..] (опционально).
    m = _THREAD_RE.match(rest)
    if m:
        rec["thread"] = m.group("thread").strip()
        rest = rest[m.end():].lstrip()

    # 4. Имя логгера с разделителем (опционально, только дотированное).
    m = _LOGGER_RE.match(rest)
    if m:
        rec["logger"] = m.group("logger")
        rest = rest[m.end():].lstrip()

    rec["message"] = rest

    # 5. Известный «хвост» category=.../service_name=.../app=... без кавычек
    #    (см. _KV_TAIL_RE выше). Срабатывает только когда хвост реально есть —
    #    случайный "x=1" в прозе такую структуру не образует.
    tail = _KV_TAIL_RE.match(rec["message"])
    if tail:
        if tail.group("category"):
            rec["category"] = tail.group("category")
        if tail.group("service_name"):
            rec["service_name"] = tail.group("service_name")
        if tail.group("app"):
            rec["app"] = tail.group("app")
        if tail.group("user_id"):
            rec["user_id"] = tail.group("user_id")
        rec["message"] = tail.group("body")

    rec["message"] = _MSG_PREFIX_RE.sub("", rec["message"], count=1)

    return rec
