"""
Модуль раскрытия вложенных JSON/Python-dict в поле message.

Продуктовые логи (syslog) часто содержат в поле message вложенную
JSON-строку с полями Python logging, внутри которых лежит продуктовый
payload. Этот модуль раскрывает все уровни вложенности, фильтрует
шумовые поля и нормализует ключи.

Пример преобразования:

    До:
    {
      "timestamp": "Apr 30 11:31:41",
      "host": "nm-prd-app-ms1",
      "app": "audit_service",
      "pid": 143598,
      "message": "{\\"Service\\": \\"audit\\", \\"Name\\": \\"AuditConsumer\\",
                  \\"Levelname\\": \\"INFO\\", \\"Message\\": \\"{'request_id': 'abc', ...}\\"}"
    }

    После:
    {
      "timestamp": "Apr 30 11:31:41",
      "host": "nm-prd-app-ms1",
      "app": "audit_service",
      "pid": 143598,
      "service": "audit",
      "logger_name": "AuditConsumer",
      "level": "INFO",
      "message": {"request_id": "abc", ...}
    }
"""

import ast
import json
import logging
import re
from typing import Any, Optional

logger = logging.getLogger(__name__)

# Шумовые поля Python logging, которые дублируют информацию
DEFAULT_NOISE_FIELDS: frozenset[str] = frozenset({
    "Levelno",
    "Created",
    "Msecs",
    "RelativeCreated",
    "Thread",
    "Process",
})

# Маппинг ключей Python logging → нормализованные ключи
KEY_MAPPING: dict[str, str] = {
    "Service": "service",
    "Name": "logger_name",
    "Levelname": "level",
    "Module": "module",
    "FuncName": "func_name",
    "Asctime": "asctime",
    "ThreadName": "thread_name",
    "Lineno": "lineno",
    "Message": "message",
}

# Поля, которые поднимаются из вложенного logging-объекта в родительскую запись
FLATTEN_FIELDS: frozenset[str] = frozenset(KEY_MAPPING.keys())


def _decode_unicode_escapes(obj: Any) -> Any:
    """
    Рекурсивно декодирует Unicode-escape последовательности в строках.

    Превращает \\u0415\\u0440\\u044b\\u0448\\u0435\\u0432\\u0430 → Ерышева

    Args:
        obj: Строка, dict, list или примитив

    Returns:
        Объект с декодированными Unicode-escape последовательностями
    """
    if isinstance(obj, str):
        try:
            # Пытаемся декодировать unicode-escape, но только если
            # строка содержит \\u последовательности
            if "\\u" in obj:
                # bytes(obj, 'utf-8').decode('unicode_escape') ломает
                # кириллицу которая уже нормально отображается,
                # поэтому декодируем только \\u-паттерны
                decoded = re.sub(
                    r"\\u([0-9a-fA-F]{4})",
                    lambda m: chr(int(m.group(1), 16)),
                    obj,
                )
                # Не-BMP символы (эмодзи и т.п.) приходят суррогатной парой
                # \\uD83D\\uDE00 — поэлементный chr() даёт ДВА одиночных суррогата.
                # json.dumps(...).encode('utf-8') на одиночном суррогате падает
                # (UnicodeEncodeError) и роняет весь ответ /api/parse. Round-trip
                # через utf-16 склеивает пары обратно в символ (😀), а одиночные
                # суррогаты заменяет на U+FFFD — строка гарантированно валидна.
                if any(0xD800 <= ord(c) <= 0xDFFF for c in decoded):
                    decoded = decoded.encode("utf-16", "surrogatepass").decode("utf-16", "replace")
                return decoded
        except Exception:
            logger.debug("Не удалось декодировать unicode-escape: %s...", obj[:50])
        return obj

    if isinstance(obj, dict):
        return {_decode_unicode_escapes(k): _decode_unicode_escapes(v) for k, v in obj.items()}

    if isinstance(obj, list):
        return [_decode_unicode_escapes(item) for item in obj]

    return obj


def _try_parse_json(value: str) -> Optional[Any]:
    """
    Пытается распарсить строку как JSON.

    Args:
        value: Строка для парсинга

    Returns:
        Распарсенный объект или None, если строка не является JSON
    """
    if not isinstance(value, str):
        return None

    stripped = value.strip()
    if not stripped:
        return None

    # Быстрая проверка: JSON должен начинаться с { или [
    if stripped[0] not in ('{', '['):
        return None

    try:
        parsed = json.loads(stripped)
    except (json.JSONDecodeError, ValueError, RecursionError):
        return None
    if source_may_exceed_depth(stripped) and object_depth_exceeds(parsed):
        # Патологическая вложенность уронит рекурсивное раскрытие ниже по
        # конвейеру — считаем строку неразбираемой (останется как есть).
        return None
    return parsed


# Паттерн для обнаружения протобаф-подобных блоков: [field: "value"\n...]
_PROTOBUF_BLOCK_PATTERN = re.compile(
    r"\[field:\s*(?:\"[^\"]*\"|'[^']*')",
    re.DOTALL,
)


def _sanitize_protobuf_blocks(value: str) -> tuple[str, dict[str, str]]:
    """
    Заменяет протобаф-подобные блоки [field: "..."\\n...] на строковые
    плейсхолдеры, чтобы ast.literal_eval мог распарсить остальной dict.

    Протобаф-формат: [field: "status"\\nbefore_value: "generated"\\n...]
    не является валидным Python, поэтому его нужно вырезать до парсинга.

    Args:
        value: Строка с возможными протобаф-блоками

    Returns:
        Кортеж (санитизированная строка, словарь плейсхолдеров)
    """
    placeholders: dict[str, str] = {}
    if "[field:" not in value:
        return value, placeholders

    result = value
    idx = 0
    while idx < len(result):
        # Ищем начало протобаф-блока
        pos = result.find("[field:", idx)
        if pos == -1:
            break

        # Находим соответствующую закрывающую скобку
        depth = 0
        end = pos
        in_string = False
        string_char = None

        while end < len(result):
            ch = result[end]

            if in_string:
                if ch == '\\' and end + 1 < len(result):
                    end += 2  # skip escaped char
                    continue
                if ch == string_char:
                    in_string = False
            else:
                if ch in ('"', "'"):
                    in_string = True
                    string_char = ch
                elif ch == '[':
                    depth += 1
                elif ch == ']':
                    depth -= 1
                    if depth == 0:
                        end += 1
                        break
            end += 1

        if depth != 0:
            # Не нашли закрывающую скобку — пропускаем
            idx = pos + 1
            continue

        # Извлекаем блок и заменяем на плейсхолдер
        block = result[pos:end]
        placeholder_key = f"__PROTOBUF_BLOCK_{len(placeholders)}__"
        placeholders[placeholder_key] = block
        result = result[:pos] + repr(placeholder_key) + result[end:]
        idx = pos + len(repr(placeholder_key))

    return result, placeholders


def _restore_protobuf_placeholders(
    obj: Any,
    placeholders: dict[str, str],
) -> Any:
    """
    Восстанавливает протобаф-блоки из плейсхолдеров после парсинга.

    Args:
        obj: Распарсенный объект
        placeholders: Словарь плейсхолдеров

    Returns:
        Объект с восстановленными протобаф-блоками (как строки)
    """
    if not placeholders:
        return obj

    if isinstance(obj, str):
        if obj in placeholders:
            return placeholders[obj]
        return obj

    if isinstance(obj, dict):
        return {
            _restore_protobuf_placeholders(k, placeholders):
            _restore_protobuf_placeholders(v, placeholders)
            for k, v in obj.items()
        }

    if isinstance(obj, list):
        return [_restore_protobuf_placeholders(item, placeholders) for item in obj]

    return obj


def _try_parse_python_repr(value: str) -> Optional[Any]:
    """
    Пытается распарсить строку как Python dict repr.

    Python logging часто формирует repr(dict) с одинарными кавычками,
    True/False/None — это не валидный JSON, но ast.literal_eval справляется.

    Если строка содержит протобаф-подобные блоки [field: "..."\\n...],
    они предварительно заменяются на плейсхолдеры и восстанавливаются
    после парсинга как строки.

    Args:
        value: Строка для парсинга

    Returns:
        Распарсенный объект или None, если строка не является Python repr
    """
    if not isinstance(value, str):
        return None

    stripped = value.strip()
    if not stripped:
        return None

    # Быстрая проверка: должен начинаться с { или [
    if stripped[0] not in ('{', '[',):
        return None

    # Проверяем наличие признаков Python repr:
    # одинарные кавычки, True/False/None
    has_single_quotes = "'" in stripped
    has_python_literals = any(
        word in stripped
        for word in ("True", "False", "None")
    )

    if not (has_single_quotes or has_python_literals):
        return None

    # Санитизация протобаф-подобных блоков
    sanitized, placeholders = _sanitize_protobuf_blocks(stripped)

    try:
        result = ast.literal_eval(sanitized)
        # Убеждаемся, что результат — dict или list
        if isinstance(result, (dict, list)):
            if source_may_exceed_depth(sanitized) and object_depth_exceeds(result):
                # См. _try_parse_json: не пускаем бомбу вложенности в конвейер.
                return None
            # Восстанавливаем плейсхолдеры
            result = _restore_protobuf_placeholders(result, placeholders)
            return result
        return None
    except (ValueError, SyntaxError, RecursionError, MemoryError):
        return None


DEPTH_LIMIT = 150


def source_may_exceed_depth(text: str, limit: int = DEPTH_LIMIT) -> bool:
    """Дешёвый предфильтр перед object_depth_exceeds: вложенность распарсенного
    объекта не может превышать число открывающих скобок в исходной строке.
    Обычные лог-строки содержат единицы скобок — полный обход не нужен."""
    return text.count("{") + text.count("[") > limit


def object_depth_exceeds(obj: Any, limit: int = DEPTH_LIMIT) -> bool:
    """True, если вложенность dict/list глубже limit (итеративно, без рекурсии).

    Общий предохранитель для всего конвейера: раскрытие/нормализация вложенных
    структур рекурсивны, и патологическая вложенность (например, JSON-бомба
    '{"a":{"a":{... x1000}}}') роняла весь парс RecursionError'ом. Реальные
    логи глубже пары десятков уровней не бывают — такое значение честнее
    оставить строкой, чем уронить файл.
    """
    stack = [(obj, 1)]
    while stack:
        node, depth = stack.pop()
        if depth > limit:
            return True
        if isinstance(node, dict):
            stack.extend((v, depth + 1) for v in node.values())
        elif isinstance(node, list):
            stack.extend((v, depth + 1) for v in node)
    return False


def _try_parse_string_value(value: str) -> Any:
    """
    Пытается раскрыть строковое значение: сначала JSON, потом Python repr.

    Args:
        value: Строка для раскрытия

    Returns:
        Раскрытый объект или исходная строка
    """
    # Сначала пробуем JSON (самый частый случай)
    parsed = _try_parse_json(value)
    if parsed is not None:
        return parsed

    # Потом пробуем Python dict repr
    parsed = _try_parse_python_repr(value)
    if parsed is not None:
        return parsed

    # Не удалось распарсить — возвращаем как есть
    return value


def _normalize_key(key: str) -> str:
    """
    Нормализует ключ: применяет маппинг для известных полей,
    для остальных — приводит к snake_case.

    Args:
        key: Исходный ключ

    Returns:
        Нормализованный ключ
    """
    if key in KEY_MAPPING:
        return KEY_MAPPING[key]

    # Для неизвестных ключей: CamelCase → snake_case
    # Например: RequestId → request_id
    snake = re.sub(r"([A-Z]+)([A-Z][a-z])", r"\1_\2", key)
    snake = re.sub(r"([a-z\d])([A-Z])", r"\1_\2", snake)
    return snake.lower()


def _expand_nested_strings(obj: Any) -> Any:
    """
    Рекурсивно раскрывает строковые значения внутри dict/list,
    которые содержат JSON или Python dict repr.

    Args:
        obj: Объект для раскрытия

    Returns:
        Объект с раскрытыми вложенными строками
    """
    if isinstance(obj, dict):
        result = {}
        for key, value in obj.items():
            if isinstance(value, str):
                parsed = _try_parse_string_value(value)
                if isinstance(parsed, (dict, list)):
                    result[key] = _expand_nested_strings(parsed)
                else:
                    result[key] = parsed
            elif isinstance(value, (dict, list)):
                result[key] = _expand_nested_strings(value)
            else:
                result[key] = value
        return result

    if isinstance(obj, list):
        return [_expand_nested_strings(item) for item in obj]

    return obj


def _expand_logging_message(
    record: dict[str, Any],
    noise_fields: frozenset[str] = DEFAULT_NOISE_FIELDS,
) -> dict[str, Any]:
    """
    Раскрывает вложенный Python logging JSON в поле message записи.

    Стратегия:
    1. Раскрыть JSON в message → получить поля logging
    2. Отфильтровать шумовые поля
    3. Нормализовать ключи
    4. Поднять поля logging в родительскую запись (flatten)
    5. message = продуктовый payload (раскрытый из внутреннего Message)

    Args:
        record: Запись лога с полем message
        noise_fields: Множество шумовых полей для фильтрации

    Returns:
        Запись с раскрытым message
    """
    if "message" not in record:
        return record

    message_value = record["message"]
    if not isinstance(message_value, str):
        return record

    # Шаг 1: Раскрыть JSON в message
    parsed = _try_parse_json(message_value)
    if not isinstance(parsed, dict):
        # Не JSON — пробуем Python repr
        parsed = _try_parse_python_repr(message_value)
        if not isinstance(parsed, dict):
            # Не удалось распарсить — оставляем как есть
            return record

    # Шаг 2: Раскрыть вложенные строковые значения внутри parsed
    parsed = _expand_nested_strings(parsed)

    # Шаг 3: Декодировать unicode-escape
    parsed = _decode_unicode_escapes(parsed)

    # Шаг 4: Разделить на logging-поля и продуктовый payload
    logging_fields = {}
    product_payload = {}

    for key, value in parsed.items():
        if key in noise_fields:
            # Шумовое поле — пропускаем
            continue
        if key in FLATTEN_FIELDS:
            # Поле logging — поднимаем наверх
            normalized_key = _normalize_key(key)
            logging_fields[normalized_key] = value
        else:
            # Продуктовое поле — оставляем в message
            product_payload[key] = value

    # Шаг 5: Собрать итоговую запись
    result = dict(record)  # копируем исходную запись

    # Удаляем исходное message — оно будет заменено
    del result["message"]

    # Добавляем logging-поля (flatten)
    result.update(logging_fields)

    # message = продуктовый payload
    if "message" in logging_fields:
        # Внутренний Message уже обработан — это продуктовый payload
        inner_message = logging_fields["message"]
        if isinstance(inner_message, (dict, list)):
            result["message"] = inner_message
        elif isinstance(inner_message, str):
            # Попробуем раскрыть строковый Message ещё раз
            expanded = _try_parse_string_value(inner_message)
            if isinstance(expanded, (dict, list)):
                expanded = _expand_nested_strings(expanded)
                expanded = _decode_unicode_escapes(expanded)
                result["message"] = expanded
            else:
                result["message"] = expanded
        else:
            result["message"] = inner_message
        # Прочие продуктовые поля рядом с Message (напр. кастомный trace_id) НЕ
        # теряем: поднимаем на верхний уровень, не затирая уже поднятые поля.
        for key, value in product_payload.items():
            result.setdefault(_normalize_key(key), value)
    elif product_payload:
        # Если внутреннего Message нет, но есть другие продуктовые поля
        result["message"] = product_payload
    else:
        # Нет ни Message, ни продуктовых полей
        result["message"] = ""

    return result


def expand_message_fields(
    data: Any,
    enabled: bool = True,
    noise_fields: Optional[set[str]] = None,
) -> Any:
    """
    Рекурсивно обходит структуру данных и раскрывает вложенные
    JSON/Python-dict в полях message.

    Args:
        data: Структура данных (dict, list или примитив)
        enabled: Включено ли раскрытие message
        noise_fields: Набор шумовых полей для фильтрации
            (None = использовать DEFAULT_NOISE_FIELDS)

    Returns:
        Структура данных с раскрытыми message-полями
    """
    if not enabled:
        return data

    noise = frozenset(noise_fields) if noise_fields else DEFAULT_NOISE_FIELDS

    if isinstance(data, dict):
        # Проверяем, есть ли поле message для раскрытия
        if "message" in data and isinstance(data["message"], str):
            return _expand_logging_message(data, noise_fields=noise)
        # Рекурсивно обходим вложенные dict/list
        result = {}
        for key, value in data.items():
            if isinstance(value, (dict, list)):
                result[key] = expand_message_fields(value, enabled=True, noise_fields=noise)
            else:
                result[key] = value
        return result

    if isinstance(data, list):
        return [expand_message_fields(item, enabled=True, noise_fields=noise) for item in data]

    return data


# Потолок глубины рекурсивного вскрытия — защита от патологически вложенных данных
# и переполнения стека. 8 уровней с запасом покрывают реальные экспорты
# (csv→event.original→logging-envelope→payload).
_MAX_RECOVER_DEPTH = 8


def deep_expand(data: Any, enabled: bool = True) -> Any:
    """Рекурсивное «вскрытие структуры»: единый приём против «structure buried under
    wrappers».

    Любое СТРОКОВОЕ значение, которое целиком является JSON-объектом/массивом (или
    Python-repr dict), парсится и раскрывается дальше — пока не упрёмся в примитивы.
    Так одна операция вытаскивает структуру из CSV-колонки с JSON, из event.original,
    из _source, из вложенного JSON-в-строке, из Loki-payload — независимо от того,
    сколько слоёв обёртки сверху.

    Консервативно: разворачиваем только строку, ЦЕЛИКОМ являющуюся JSON (начинается с
    `{`/`[`), а не любой текст с фрагментом {…} внутри — иначе ловили бы ложные
    срабатывания в сообщениях. Глубина ограничена _MAX_RECOVER_DEPTH.
    """
    if not enabled:
        return data
    return _recover(data, 0)


def _recover(obj: Any, depth: int) -> Any:
    if depth > _MAX_RECOVER_DEPTH:
        return obj
    if isinstance(obj, dict):
        return {k: _recover(_maybe_structure(v), depth + 1) for k, v in obj.items()}
    if isinstance(obj, list):
        return [_recover(_maybe_structure(v), depth + 1) for v in obj]
    return obj


def _maybe_structure(value: Any) -> Any:
    """Строка-целиком-JSON → распарсенная структура (с декодом \\uXXXX), иначе как есть."""
    if not isinstance(value, str):
        return value
    parsed = _try_parse_string_value(value)   # JSON, затем Python-repr; требует ведущий {/[
    if isinstance(parsed, (dict, list)):
        return _decode_unicode_escapes(parsed)
    return value


# --- Свёртка инфраструктурных/служебных полей в _meta ----------------------
# Запись лога сервиса важна, а оркестрация/транспорт (k8s, docker, под, неймспейс)
# и дубль event.original — шум для прикладного анализа. Не удаляем (ничего не
# теряем), а группируем под один вложенный ключ _meta — наверху остаётся лог
# сервиса. Активируется только когда такие поля реально есть → для обычных логов
# это no-op. Ключи подобраны консервативно (по именам, однозначно инфраструктурным):
# id/type/index/score НЕ трогаем — это частые прикладные имена.
_INFRA_PREFIXES: tuple[str, ...] = ("kubernetes", "container_", "docker", "pod_")
_INFRA_EXACT: frozenset[str] = frozenset({
    "event_original", "namespace_name", "namespace", "service_instance",
    # Транспорт сборщика логов (fluent-bit/vector): не данные сервиса.
    "_p", "p", "version", "tags",
})


def _is_infra_key(key: str) -> bool:
    kl = key.lower()
    return kl in _INFRA_EXACT or kl.startswith(_INFRA_PREFIXES)


# Конверт результата OpenSearch/Elastic: id/type/index/score (+sort/highlight)
# вокруг документа. Сами по себе id/type — частые прикладные имена, поэтому
# демотим их ТОЛЬКО когда присутствует вся характерная четвёрка — это однозначно
# обёртка экспорта, а не прикладные поля.
_OPENSEARCH_ENVELOPE: frozenset[str] = frozenset({"id", "type", "index", "score"})
_OPENSEARCH_EXTRA: frozenset[str] = frozenset({"sort", "highlight"})


def _envelope_keys(rec: dict) -> frozenset[str]:
    keys_lower = {k.lower() for k in rec}
    if _OPENSEARCH_ENVELOPE.issubset(keys_lower):
        return _OPENSEARCH_ENVELOPE | _OPENSEARCH_EXTRA
    return frozenset()


def group_infra_fields(data: Any, enabled: bool = True) -> Any:
    """Сворачивает инфраструктурные поля записи в вложенный _meta.

    Применяется только к спискам записей лога (list[dict]) — не к произвольным
    JSON-объектам. Порядок прикладных полей сохраняется; _meta добавляется в конец.
    """
    if not enabled or not isinstance(data, list):
        return data
    result = []
    for rec in data:
        if not isinstance(rec, dict):
            result.append(rec)
            continue
        envelope = _envelope_keys(rec)
        app: dict[str, Any] = {}
        meta: dict[str, Any] = {}
        for key, value in rec.items():
            is_meta = _is_infra_key(key) or key.lower() in envelope
            (meta if is_meta else app)[key] = value
        if meta:
            app["_meta"] = meta
        result.append(app)
    return result


# --- Удаление k8s-шума (тогл «strip k8s») -----------------------------------
# Поля, не несущие диагностической ценности для анализа лога сервиса: идентификаторы
# пода/контейнера/образа, плоские kubernetes_* из flatten, вложенный kubernetes-объект
# из event.original. namespace, host и labels по умолчанию тоже убираем — они
# дублируют то, что есть в service_name/service_instance и не меняются внутри одного
# job-запуска. Применяется POST-group_infra_fields, т.е. работает с уже собранным _meta.

_K8S_META_PREFIXES: tuple[str, ...] = (
    "kubernetes_",          # плоские: kubernetes_pod_name, kubernetes_labels_*, …
)
_K8S_META_EXACT: frozenset[str] = frozenset({
    # Эти поля оседают в _meta без prefix'а (при некоторых путях expand):
    "host",                 # k8s node hostname
    "pod_name", "pod_id", "pod_ip",
    "namespace", "namespace_name",
    "container_name", "container_hash", "container_image",
    "docker_id",
})


def _is_k8s_noise_meta_key(key: str) -> bool:
    kl = key.lower()
    return kl.startswith(_K8S_META_PREFIXES) or kl in _K8S_META_EXACT


def strip_k8s_fields(data: Any) -> Any:
    """Удаляет k8s-инфраструктурный шум из уже сгруппированных записей.

    Убирает:
    - плоские kubernetes_* ключи из _meta (pod_name, labels_*, docker_id, …)
    - ключ 'kubernetes' внутри _meta.event_original (вложенный объект)
    - отдельные точечные поля (host, pod_ip, container_hash, …) из _meta

    Оставляет всё прикладное (level, msg, timestamp, sql, …) нетронутым.
    Для записей без _meta и без kubernetes-* полей — no-op.
    """
    if not isinstance(data, list):
        return data
    result = []
    for rec in data:
        if not isinstance(rec, dict):
            result.append(rec)
            continue
        new_rec = {k: v for k, v in rec.items() if k != "_meta"}
        meta = rec.get("_meta")
        if isinstance(meta, dict):
            # Убираем плоские k8s-поля из _meta
            new_meta = {k: v for k, v in meta.items()
                        if not _is_k8s_noise_meta_key(k)}
            # Убираем вложенный kubernetes-объект из event_original (если там dict)
            ev_orig = new_meta.get("event_original")
            if isinstance(ev_orig, dict) and "kubernetes" in ev_orig:
                ev_orig = {k: v for k, v in ev_orig.items() if k != "kubernetes"}
                new_meta = dict(new_meta, event_original=ev_orig)
            if new_meta:
                new_rec["_meta"] = new_meta
        result.append(new_rec)
    return result
