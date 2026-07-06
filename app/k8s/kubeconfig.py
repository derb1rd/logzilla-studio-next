"""Узкий читатель kubeconfig — НЕ универсальный YAML-парсер.

Kubeconfig — единственное место в проекте, где нужен разбор YAML, а проект
принципиально zero-dependency (единственная содержательная зависимость — ядро
logZilla3000 — уже вендорится в vendor/). Тянуть PyYAML ради одного файла
означало бы сломать инвариант «нужен только python3, никакого pip» (см.
run.sh/build_dist.sh). Вместо этого читаем только предсказуемый поднабор YAML,
который реально встречается в kubeconfig (плоские map/list, compact-стиль
«key:\n- ...» на одном отступе, без anchors/alias/блочных скаляров/multi-doc)
— и явно отказываем понятной ошибкой на всём остальном, а не разбираем файл
с секретами доступа тихо и неверно.

Поддерживается только bearer-token авторизация (user.token) — client-cert
(client-certificate-data/client-key-data) даёт понятную ошибку вместо попытки
работать с неполными данными.
"""

from __future__ import annotations

import base64
import binascii
import re
from dataclasses import dataclass

_UNSUPPORTED_LINE_RE = re.compile(r"(^|\s)[&*]\S|:\s*[|>][+-]?\s*$|^---\s*$")


class KubeconfigError(ValueError):
    """kubeconfig не удалось разобрать этим узким ридером, либо он использует
    неподдерживаемую конструкцию YAML/тип авторизации."""


@dataclass
class KubeContext:
    context_name: str
    server: str
    ca_pem: bytes
    token: str
    namespace: str


def _check_supported(text: str) -> None:
    for i, line in enumerate(text.splitlines(), start=1):
        if _UNSUPPORTED_LINE_RE.search(line):
            raise KubeconfigError(
                f"Неподдерживаемая конструкция YAML в строке {i} — anchors/alias/"
                f"блочные скаляры/multi-doc не поддерживаются узким kubeconfig-ридером"
            )


def _indent(line: str) -> int:
    return len(line) - len(line.lstrip(" "))


def _clean(value: str) -> str:
    value = value.strip()
    if len(value) >= 2 and value[0] == value[-1] and value[0] in "\"'":
        value = value[1:-1]
    return value


def _parse_dict(lines: list[str], i: int, indent: int) -> tuple[dict, int]:
    """Разбирает 'key: value' строки на одном отступе. Останавливается на
    строке с меньшим отступом или на элементе списка того же отступа (значит,
    вызывающий на самом деле должен был распознать это как список)."""
    out: dict = {}
    n = len(lines)
    while i < n:
        line = lines[i]
        cur = _indent(line)
        if cur < indent:
            break
        if cur > indent:
            raise KubeconfigError(f"Неожиданный отступ в строке {i + 1}: {line!r}")
        content = line.strip()
        if content.startswith("- "):
            break
        if ":" not in content:
            raise KubeconfigError(f"Не удалось разобрать строку {i + 1}: {line!r}")
        key, _, value = content.partition(":")
        key = key.strip()
        value = value.strip()
        i += 1
        if value and value != "{}":
            out[key] = _clean(value)
            continue
        if value == "{}":
            out[key] = {}
            continue
        # Значение пустое — либо вложенный dict/list ниже, либо null.
        if i < n:
            nxt_indent = _indent(lines[i])
            nxt_is_list = lines[i].strip().startswith("- ")
            if nxt_is_list and nxt_indent >= indent:
                nested, i = _parse_list(lines, i, nxt_indent)
                out[key] = nested
                continue
            if nxt_indent > indent:
                nested, i = _parse_dict(lines, i, nxt_indent)
                out[key] = nested
                continue
        out[key] = None
    return out, i


def _parse_list(lines: list[str], i: int, indent: int) -> tuple[list, int]:
    """Разбирает список '- key: value' элементов на одном отступе (compact-стиль
    kubeconfig: список стоит на том же отступе, что и его родительский ключ)."""
    items: list = []
    n = len(lines)
    while i < n:
        line = lines[i]
        cur = _indent(line)
        if cur != indent or not line.strip().startswith("- "):
            break
        content = line.strip()[2:]
        item_indent = cur + 2
        if ":" not in content:
            raise KubeconfigError(f"Не удалось разобрать элемент списка в строке {i + 1}: {line!r}")
        key, _, value = content.partition(":")
        key = key.strip()
        value = value.strip()
        item: dict = {}
        i += 1
        if value and value != "{}":
            item[key] = _clean(value)
        elif value == "{}":
            item[key] = {}
        elif i < n and _indent(lines[i]) >= item_indent:
            if lines[i].strip().startswith("- "):
                nested, i = _parse_list(lines, i, _indent(lines[i]))
            else:
                nested, i = _parse_dict(lines, i, _indent(lines[i]))
            item[key] = nested
        else:
            item[key] = None
        rest, i = _parse_dict(lines, i, item_indent)
        item.update(rest)
        items.append(item)
    return items, i


def parse_kubeconfig(text: str) -> KubeContext:
    """Разбирает kubeconfig и возвращает контекст, соответствующий current-context.

    Поддерживает ровно один кластер/пользователь/контекст на файл (проектные
    вводные: один kubeconfig на стенд). Бросает KubeconfigError на неподдерживаемых
    конструкциях YAML или client-cert-авторизации вместо bearer-token.
    """
    _check_supported(text)
    lines = [
        ln.rstrip() for ln in text.splitlines()
        if ln.strip() and not ln.strip().startswith("#")
    ]
    try:
        doc, _ = _parse_dict(lines, 0, 0)
    except KubeconfigError:
        raise
    except Exception as e:  # noqa: BLE001 — граница узкого парсера
        raise KubeconfigError(f"Не удалось разобрать kubeconfig: {e}") from e

    current_context = doc.get("current-context")
    if not current_context:
        raise KubeconfigError("В kubeconfig не указан current-context")

    contexts = doc.get("contexts") or []
    ctx_entry = next((c for c in contexts if c.get("name") == current_context), None)
    if ctx_entry is None:
        raise KubeconfigError(f"Контекст '{current_context}' не найден в contexts")
    ctx = ctx_entry.get("context") or {}
    cluster_name = ctx.get("cluster")
    user_name = ctx.get("user")
    namespace = ctx.get("namespace") or "default"

    clusters = doc.get("clusters") or []
    cluster_entry = next((c for c in clusters if c.get("name") == cluster_name), None)
    if cluster_entry is None:
        raise KubeconfigError(f"Кластер '{cluster_name}' не найден в clusters")
    cluster = cluster_entry.get("cluster") or {}
    server = cluster.get("server")
    ca_data = cluster.get("certificate-authority-data")
    if not server:
        raise KubeconfigError("В cluster отсутствует поле 'server'")
    if not ca_data:
        raise KubeconfigError(
            "В cluster отсутствует 'certificate-authority-data' — "
            "kubeconfig без CA-сертификата не поддерживается"
        )
    try:
        ca_pem = base64.b64decode(ca_data, validate=True)
    except (binascii.Error, ValueError) as e:
        raise KubeconfigError(f"Некорректный base64 в certificate-authority-data: {e}") from e
    if b"-----BEGIN CERTIFICATE-----" not in ca_pem:
        raise KubeconfigError(
            "certificate-authority-data не содержит валидный PEM-сертификат "
            "после декодирования base64"
        )

    users = doc.get("users") or []
    user_entry = next((u for u in users if u.get("name") == user_name), None)
    if user_entry is None:
        raise KubeconfigError(f"Пользователь '{user_name}' не найден в users")
    user = user_entry.get("user") or {}
    token = user.get("token")
    if not token:
        if user.get("client-certificate-data") or user.get("client-key-data"):
            raise KubeconfigError(
                "Поддерживается только bearer-token авторизация (user.token). "
                "client-certificate-data/client-key-data не поддерживаются."
            )
        raise KubeconfigError("В user отсутствует поле 'token'")

    return KubeContext(
        context_name=current_context,
        server=server.rstrip("/"),
        ca_pem=ca_pem,
        token=token,
        namespace=namespace,
    )
