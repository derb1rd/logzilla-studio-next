"""HTTP-клиент к Kubernetes API-серверу — напрямую, без shell-обёртки над kubectl.

stdlib-only (urllib + ssl): bearer-token из kubeconfig в заголовке Authorization,
CA-сертификат кластера — в SSLContext. См. app/k8s/kubeconfig.py за разбором
самого kubeconfig.
"""

from __future__ import annotations

import json
import re
import ssl
import urllib.error
import urllib.parse
import urllib.request
from dataclasses import dataclass

from .kubeconfig import KubeContext

_LIST_PODS_TIMEOUT = 10
_FETCH_LOGS_TIMEOUT = 30
# Потолок логов на под за один fetch — защита от случайно огромного дампа
# (см. проектное решение: тестовые стенды, окно 3-15 минут).
MAX_LOG_BYTES = 10 * 1024 * 1024

# `timestamps=true` (см. fetch_pod_logs) заставляет K8s подставлять перед каждой
# строкой лога RFC3339Nano-метку времени контейнера: "2026-07-06T08:24:41.79...Z <строка>".
_K8S_TS_PREFIX_RE = re.compile(
    r"^(\d{4}-\d{2}-\d{2}T\d{2}:\d{2}:\d{2}(?:\.\d+)?(?:Z|[+-]\d{2}:?\d{2}))\s(.*)$",
    re.DOTALL,
)


def split_k8s_timestamp(line: str) -> tuple[str, str | None]:
    """Отделяет k8s-инжектированную метку времени от собственного содержимого строки.

    Критично для структурированных JSON-логов приложения: если оставить префикс
    внутри значения (timestamp + '{...}'), строка перестаёт НАЧИНАТЬСЯ с '{' —
    и парсер ядра (expand_message) больше не распознаёт и не разворачивает
    вложенный JSON-payload в отдельные поля, весь объект остаётся необработанным
    текстом. Возвращает (содержимое_без_префикса, метка_времени_или_None).
    """
    m = _K8S_TS_PREFIX_RE.match(line)
    if not m:
        return line, None
    return m.group(2), m.group(1)


def build_log_record(pod: str, line: str) -> dict:
    """Строку сырого лога пода → один JSON-объект для NDJSON-склейки нескольких подов.

    Если содержимое строки (после отделения k8s-таймстампа) само является
    JSON-объектом — сливаем container_name/k8s_ts ПЛОСКИМИ полями в него, а не
    оборачиваем в {"log": ...}: иначе ядро больше не видит, что строка начинается
    с '{', и не разворачивает вложенный payload в отдельные поля (level/
    service_name/req_id/...) — вся запись остаётся необработанным текстом.
    Для не-JSON строк (plain-text логи) — оборачиваем как раньше.
    """
    content, k8s_ts = split_k8s_timestamp(line)
    try:
        parsed = json.loads(content)
    except (json.JSONDecodeError, ValueError):
        parsed = None
    if isinstance(parsed, dict):
        record = parsed
        record.setdefault("container_name", pod)
        if k8s_ts:
            record.setdefault("k8s_ts", k8s_ts)
        return record
    record = {"container_name": pod, "log": content}
    if k8s_ts:
        record["k8s_ts"] = k8s_ts
    return record


class K8sClientError(Exception):
    """Ошибка обращения к Kubernetes API. code/http_status — для маппинга в HTTP-ответ."""

    def __init__(self, code: str, message: str, http_status: int = 502):
        super().__init__(message)
        self.code = code
        self.http_status = http_status


@dataclass
class PodSummary:
    name: str
    phase: str
    containers: list[str]
    restarts: int

    def to_dict(self) -> dict:
        return {
            "name": self.name, "phase": self.phase,
            "containers": self.containers, "restarts": self.restarts,
        }


def _ssl_context(ca_pem: bytes) -> ssl.SSLContext:
    ctx = ssl.create_default_context(cadata=ca_pem.decode("ascii"))
    # Начиная с OpenSSL 3.2, create_default_context() включает VERIFY_X509_STRICT
    # по умолчанию, который требует Authority Key Identifier на CA-сертификате.
    # Множество реальных кластерных CA (в т.ч. сгенерированные kubeadm) исторически
    # не содержат это расширение — со строгим режимом обращение к ним падает с
    # "Missing Authority Key Identifier" ещё до похода в сеть. Мы уже явно доверяем
    # этому CA (он из kubeconfig, который пользователь сам загрузил) — ослабляем
    # RFC5280-профильную строгость, а не саму цепочку доверия.
    ctx.verify_flags &= ~ssl.VERIFY_X509_STRICT
    return ctx


def _map_http_error(e: urllib.error.HTTPError, *, pod: str | None = None, namespace: str | None = None) -> K8sClientError:
    body = e.read().decode("utf-8", "replace")
    if e.code in (401, 403):
        return K8sClientError(
            "K8S_AUTH_FAILED", "Доступ отклонён — токен в kubeconfig истёк или невалиден", 502,
        )
    if e.code == 404:
        what = f"под '{pod}'" if pod else "ресурс"
        where = f" в namespace '{namespace}'" if namespace else ""
        return K8sClientError("K8S_POD_NOT_FOUND", f"Не найден: {what}{where}", 404)
    return K8sClientError("K8S_UNREACHABLE", f"Kubernetes API вернул ошибку {e.code}: {body[:300]}", 502)


def _map_url_error(e: urllib.error.URLError) -> K8sClientError:
    reason = str(e.reason)
    if "timed out" in reason.lower():
        return K8sClientError("K8S_TIMEOUT", "Таймаут при обращении к Kubernetes API", 504)
    return K8sClientError("K8S_UNREACHABLE", f"Кластер недоступен: {reason}", 502)


def list_pods(ctx: KubeContext, namespace: str) -> list[PodSummary]:
    path = f"/api/v1/namespaces/{urllib.parse.quote(namespace)}/pods"
    req = urllib.request.Request(ctx.server + path, headers={
        "Authorization": f"Bearer {ctx.token}", "Accept": "application/json",
    })
    try:
        with urllib.request.urlopen(req, timeout=_LIST_PODS_TIMEOUT, context=_ssl_context(ctx.ca_pem)) as resp:
            body = resp.read()
    except urllib.error.HTTPError as e:
        raise _map_http_error(e, namespace=namespace) from e
    except urllib.error.URLError as e:
        raise _map_url_error(e) from e
    except TimeoutError as e:
        raise K8sClientError("K8S_TIMEOUT", "Таймаут при обращении к Kubernetes API", 504) from e
    except ssl.SSLError as e:
        raise K8sClientError("KUBECONFIG_PARSE_ERROR", f"Некорректный CA-сертификат в kubeconfig: {e}", 422) from e

    # Ответ 200, но тело — не JSON (напр. HTML-страница логина прокси/API-gateway
    # перед кластером): без явной обработки JSONDecodeError уронил бы нить-обработчик
    # ThreadingHTTPServer, а фронт получил бы «Failed to fetch» без объяснения.
    try:
        data = json.loads(body.decode("utf-8"))
    except (json.JSONDecodeError, UnicodeDecodeError) as e:
        raise K8sClientError(
            "K8S_UNREACHABLE", "Неожиданный (не JSON) ответ от Kubernetes API — "
            "проверьте адрес сервера в kubeconfig", 502,
        ) from e

    out: list[PodSummary] = []
    for item in data.get("items", []):
        meta = item.get("metadata", {})
        spec = item.get("spec", {})
        status = item.get("status", {})
        containers = [c.get("name", "") for c in spec.get("containers", [])]
        restarts = sum(cs.get("restartCount", 0) for cs in status.get("containerStatuses", []))
        out.append(PodSummary(
            name=meta.get("name", ""),
            phase=status.get("phase", "Unknown"),
            containers=containers,
            restarts=restarts,
        ))
    return out


def fetch_pod_logs(
    ctx: KubeContext, namespace: str, pod: str, container: str | None, since_seconds: int,
) -> str:
    q: dict[str, object] = {"sinceSeconds": since_seconds, "timestamps": "true", "limitBytes": MAX_LOG_BYTES}
    if container:
        q["container"] = container
    path = (
        f"/api/v1/namespaces/{urllib.parse.quote(namespace)}/pods/"
        f"{urllib.parse.quote(pod)}/log?{urllib.parse.urlencode(q)}"
    )
    # Без Accept: /log отдаёт сырой текст лога напрямую, в обход обычного
    # content-negotiation апи-сервера (используется для структурированных объектов
    # вроде Pod/ConfigMap). Явный "Accept: text/plain" на части кластеров (в т.ч.
    # за строгими прокси/API-gateway) ловил 406 NotAcceptable, т.к. негошиэйтор
    # знает только application/json|yaml|vnd.kubernetes.protobuf — тот же путь,
    # что использует kubectl (не задаёт Accept для этого эндпоинта).
    req = urllib.request.Request(ctx.server + path, headers={
        "Authorization": f"Bearer {ctx.token}",
    })
    try:
        with urllib.request.urlopen(req, timeout=_FETCH_LOGS_TIMEOUT, context=_ssl_context(ctx.ca_pem)) as resp:
            return resp.read(MAX_LOG_BYTES).decode("utf-8", "replace")
    except urllib.error.HTTPError as e:
        raise _map_http_error(e, pod=pod, namespace=namespace) from e
    except urllib.error.URLError as e:
        raise _map_url_error(e) from e
    except TimeoutError as e:
        raise K8sClientError("K8S_TIMEOUT", "Таймаут при получении логов", 504) from e
    except ssl.SSLError as e:
        raise K8sClientError("KUBECONFIG_PARSE_ERROR", f"Некорректный CA-сертификат в kubeconfig: {e}", 422) from e
