"""HTTP/JSON-сервер на stdlib (zero-dependency).

Реализует границу UI ↔ ядро как HTTP — самый отлаживаемый слой: любой баг =
сохранённый JSON-запрос, воспроизводимый одним curl. Обработчик намеренно тонкий —
вся логика в сервисном слое, поэтому позже его легко заменить на FastAPI без
изменения контракта.

Эндпоинты:
  GET  /                 → web/index.html
  GET  /<static>         → файлы из web/
  GET  /api/health       → {"status":"ok", ...}
  POST /api/parse        → ParseRequest  → ParseResult
  POST /api/export       → ExportRequest → файл (с заголовком Content-Disposition)

  K8s Fetch (отдельный опциональный bounded context, см. app/k8s/):
  GET    /api/k8s/kubeconfigs                    → список сохранённых стендов
  POST   /api/k8s/kubeconfigs                     → сохранить новый kubeconfig
  DELETE /api/k8s/kubeconfigs/{slug}               → удалить стенд
  GET    /api/k8s/kubeconfigs/{slug}/pods          → список подов namespace'а стенда
  POST   /api/k8s/fetch-and-parse                  → забрать логи + распарсить (снэпшот)
  GET    /api/k8s/snapshots[?slug=]                → история снэпшотов
  GET    /api/k8s/snapshots/{id}                   → ParseResult сохранённого снэпшота
  DELETE /api/k8s/snapshots/{id}                    → удалить снэпшот
"""

from __future__ import annotations

import argparse
import json
import logging
import mimetypes
import re
import urllib.parse
from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer
from pathlib import Path
from uuid import uuid4

from . import __version__
from .contract import ContractError, ExportRequest, ParseRequest, Source
from .export_service import export
from .k8s import client as k8s_client
from .k8s import snapshot_store as k8s_snapshots
from .k8s import store as k8s_store
from .k8s.client import K8sClientError
from .k8s.kubeconfig import KubeconfigError
from .k8s_contract import FetchAndParseRequest, KubeconfigUploadRequest
from .logging_setup import log_event, setup_logging
from .parse_service import parse, parse_all_records

logger = logging.getLogger("logzilla3000.server")
logger_k8s = logging.getLogger("logzilla3000.k8s")

_WEB_DIR = Path(__file__).resolve().parents[1] / "web"
_MAX_BODY = 64 * 1024 * 1024  # 64 МБ — защита от чрезмерного ввода (MVP)

# Символьные классы намеренно узкие (без '.', '/', '\\', '%') — первый барьер против
# path traversal ещё на маршрутизации; окончательная проверка slug/id — в слое
# хранилища (store.is_safe_slug / snapshot_store), т.к. slug в fetch-and-parse
# приходит из тела запроса, а не из URL.
_K8S_PODS_RE = re.compile(r"^/api/k8s/kubeconfigs/([a-z0-9_-]+)/pods$")
_K8S_KUBECONFIG_SLUG_RE = re.compile(r"^/api/k8s/kubeconfigs/([a-z0-9_-]+)$")
_K8S_SNAPSHOT_ID_RE = re.compile(r"^/api/k8s/snapshots/([a-z0-9-]+)$")


class Handler(BaseHTTPRequestHandler):
    server_version = f"logzilla3000/{__version__}"

    # --- утилиты ответа ------------------------------------------------- #
    def _send_json(self, obj: dict, status: int = 200) -> None:
        try:
            body = json.dumps(obj, ensure_ascii=False).encode("utf-8")
        except UnicodeEncodeError:
            # Одиночные суррогаты в данных (битый/двойно-экранированный ввод) не
            # кодируются в utf-8 и иначе уронили бы весь ответ. Отступаем на
            # ensure_ascii=True — суррогаты экранируются как \\udXXX (валидный JSON).
            body = json.dumps(obj, ensure_ascii=True).encode("utf-8")
        self.send_response(status)
        self.send_header("Content-Type", "application/json; charset=utf-8")
        self.send_header("Content-Length", str(len(body)))
        self.end_headers()
        self.wfile.write(body)

    def _send_error_json(self, status: int, code: str, message: str) -> None:
        self._send_json({"status": "error", "error": {"code": code, "message": message}}, status)

    def _read_body(self) -> dict:
        length = int(self.headers.get("Content-Length", 0))
        if length <= 0:
            raise ContractError("Пустое тело запроса")
        if length > _MAX_BODY:
            raise ContractError("Тело запроса слишком большое")
        raw = self.rfile.read(length)
        try:
            data = json.loads(raw.decode("utf-8"))
        except (json.JSONDecodeError, UnicodeDecodeError) as e:
            raise ContractError(f"Невалидный JSON: {e}") from e
        if not isinstance(data, dict):
            raise ContractError("Тело запроса должно быть JSON-объектом")
        return data

    # --- маршрутизация -------------------------------------------------- #
    def do_GET(self) -> None:  # noqa: N802 (имя задано BaseHTTPRequestHandler)
        path = self.path.split("?", 1)[0]
        if path == "/api/health":
            self._send_json({"status": "ok", "service": "logzilla3000", "version": __version__})
            return
        if path == "/api/k8s/kubeconfigs":
            self._handle_k8s_list_stands()
            return
        m = _K8S_PODS_RE.match(path)
        if m:
            self._handle_k8s_list_pods(m.group(1))
            return
        if path == "/api/k8s/snapshots":
            self._handle_k8s_list_snapshots()
            return
        m = _K8S_SNAPSHOT_ID_RE.match(path)
        if m:
            self._handle_k8s_get_snapshot(m.group(1))
            return
        self._serve_static(path)

    def do_POST(self) -> None:  # noqa: N802
        path = self.path.split("?", 1)[0]
        if path == "/api/parse":
            self._handle_parse()
        elif path == "/api/export":
            self._handle_export()
        elif path == "/api/client-log":
            self._handle_client_log()
        elif path == "/api/k8s/kubeconfigs":
            self._handle_k8s_upload_kubeconfig()
        elif path == "/api/k8s/fetch-and-parse":
            self._handle_k8s_fetch_and_parse()
        else:
            self._send_error_json(404, "NOT_FOUND", f"Неизвестный путь: {path}")

    def do_DELETE(self) -> None:  # noqa: N802
        path = self.path.split("?", 1)[0]
        m = _K8S_KUBECONFIG_SLUG_RE.match(path)
        if m:
            self._handle_k8s_delete_stand(m.group(1))
            return
        m = _K8S_SNAPSHOT_ID_RE.match(path)
        if m:
            self._handle_k8s_delete_snapshot(m.group(1))
            return
        self._send_error_json(404, "NOT_FOUND", f"Неизвестный путь: {path}")

    def _corr(self) -> str | None:
        return self.headers.get("X-Correlation-Id")

    def _reject_file_source(self, req: ParseRequest) -> bool:
        """HIGH-2: запрещаем source.kind='file' на HTTP-границе (LFI-примитив).

        Через HTTP можно было прочитать любой файл процесса (`{"kind":"file","path":
        "/etc/passwd"}`) — при запуске на 0.0.0.0 это неаутентифицированное чтение
        произвольных файлов. UI всегда шлёт 'inline' (читает файл в браузере), а
        file-источник остаётся только для in-process вызовов (CLI/тесты). Возвращает
        True, если запрос отклонён (ответ уже отправлен).
        """
        if req.source.kind == "file":
            log_event(
                logger, "file_source_rejected", level=logging.WARNING,
                correlation_id=self._corr(), client=self.client_address[0],
            )
            self._send_error_json(
                403, "FILE_SOURCE_FORBIDDEN",
                "Источник kind='file' запрещён через HTTP API. "
                "Передавайте содержимое файла как kind='inline'.",
            )
            return True
        return False

    # --- обработчики ---------------------------------------------------- #
    def _handle_parse(self) -> None:
        try:
            body = self._read_body()
            req = ParseRequest.from_dict(body)
        except ContractError as e:
            self._send_error_json(400, "CONTRACT_ERROR", str(e))
            return
        if self._reject_file_source(req):
            return
        result = parse(req, correlation_id=self._corr())
        self._send_json(result.to_dict())

    def _handle_export(self) -> None:
        try:
            body = self._read_body()
            req = ExportRequest.from_dict(body)
        except ContractError as e:
            self._send_error_json(400, "CONTRACT_ERROR", str(e))
            return
        if self._reject_file_source(req.parse_request):
            return

        run_id = "x-" + uuid4().hex[:8]
        try:
            records, truncated, total = parse_all_records(req.parse_request)
            payload, mime, ext = export(records, req.options)
        except Exception as e:  # noqa: BLE001 — граница
            log_event(logger, "export_failed", level=logging.ERROR, run_id=run_id, error=str(e))
            self._send_error_json(500, "EXPORT_ERROR", str(e))
            return

        log_event(
            logger, "export_done", run_id=run_id, correlation_id=self._corr(),
            format="json", gzip=req.options.gzip, records=len(records), bytes=len(payload),
            truncated=truncated, total_records=total,
        )
        self.send_response(200)
        self.send_header("Content-Type", mime)
        self.send_header("Content-Length", str(len(payload)))
        self.send_header("Content-Disposition", f'attachment; filename="logzilla_export.{ext}"')
        # HIGH-1: если результат обрезан — сигналим явно, чтобы UI предупредил пользователя,
        # а не отдавал неполный файл молча.
        if truncated:
            self.send_header("X-Truncated", "true")
            self.send_header("X-Total-Records", str(total))
            self.send_header("X-Exported-Records", str(len(records)))
        self.end_headers()
        self.wfile.write(payload)

    def _handle_client_log(self) -> None:
        """Принимает события фронта (JS-ошибки, action log) в ОБЩИЙ структурный лог.

        Закрывает слепую зону «JS-ошибки не попадают в Python-лог».
        Размеры полей ограничены, чтобы лог нельзя было залить с клиента.
        """
        try:
            body = self._read_body()
        except ContractError as e:
            self._send_error_json(400, "CONTRACT_ERROR", str(e))
            return

        kind = str(body.get("kind", "unknown"))[:32]
        is_error = kind in ("js_error", "unhandledrejection", "network_error")
        actions = body.get("recent_actions")
        log_event(
            logger, "client_event",
            level=logging.WARNING if is_error else logging.INFO,
            session_id=str(body.get("session_id", ""))[:64],
            kind=kind,
            message=str(body.get("message", ""))[:2000],
            stack=(str(body.get("stack"))[:4000] if body.get("stack") else None),
            recent_actions=(actions[:50] if isinstance(actions, list) else None),
            correlation_id=self._corr(),
        )
        self._send_json({"status": "ok"})

    # --- K8s Fetch -------------------------------------------------------- #
    def _handle_k8s_list_stands(self) -> None:
        stands = k8s_store.list_stands()
        self._send_json({"kubeconfigs": [s.to_dict() for s in stands]})

    def _handle_k8s_upload_kubeconfig(self) -> None:
        try:
            body = self._read_body()
            req = KubeconfigUploadRequest.from_dict(body)
        except ContractError as e:
            self._send_error_json(400, "CONTRACT_ERROR", str(e))
            return
        try:
            info = k8s_store.save_stand(req.content, req.display_name)
        except KubeconfigError as e:
            self._send_error_json(422, "KUBECONFIG_PARSE_ERROR", str(e))
            return
        log_event(logger_k8s, "kubeconfig_added", slug=info.slug, correlation_id=self._corr())
        self._send_json(info.to_dict())

    def _handle_k8s_delete_stand(self, slug: str) -> None:
        existed = k8s_store.delete_stand(slug)
        if not existed:
            self._send_error_json(404, "KUBECONFIG_NOT_FOUND", f"Стенд '{slug}' не найден")
            return
        # Каскад: снэпшоты стенда (в них выгруженные логи) удаляем вместе с ним,
        # иначе они осиротеют, а одноимённый стенд позже унаследует чужую историю.
        removed = k8s_snapshots.delete_snapshots_for_slug(slug)
        log_event(
            logger_k8s, "kubeconfig_deleted", slug=slug,
            snapshots_removed=removed, correlation_id=self._corr(),
        )
        self._send_json({"status": "ok"})

    def _handle_k8s_list_pods(self, slug: str) -> None:
        stand = k8s_store.get_stand(slug)
        if stand is None:
            self._send_error_json(404, "KUBECONFIG_NOT_FOUND", f"Стенд '{slug}' не найден")
            return
        try:
            ctx = k8s_store.load_context(slug)
        except (KubeconfigError, OSError) as e:
            self._send_error_json(422, "KUBECONFIG_PARSE_ERROR", str(e))
            return
        try:
            pods = k8s_client.list_pods(ctx, ctx.namespace)
        except K8sClientError as e:
            self._send_error_json(e.http_status, e.code, str(e))
            return
        self._send_json({"namespace": ctx.namespace, "pods": [p.to_dict() for p in pods]})

    def _handle_k8s_list_snapshots(self) -> None:
        qs = urllib.parse.parse_qs(urllib.parse.urlsplit(self.path).query)
        slug = (qs.get("slug") or [None])[0]
        snaps = k8s_snapshots.list_snapshots(slug=slug)
        self._send_json({"snapshots": [s.to_dict() for s in snaps]})

    def _handle_k8s_get_snapshot(self, snapshot_id: str) -> None:
        result = k8s_snapshots.load_snapshot_result(snapshot_id)
        if result is None:
            self._send_error_json(404, "NOT_FOUND", f"Снэпшот '{snapshot_id}' не найден")
            return
        self._send_json(result)

    def _handle_k8s_delete_snapshot(self, snapshot_id: str) -> None:
        existed = k8s_snapshots.delete_snapshot(snapshot_id)
        if not existed:
            self._send_error_json(404, "NOT_FOUND", f"Снэпшот '{snapshot_id}' не найден")
            return
        self._send_json({"status": "ok"})

    def _handle_k8s_fetch_and_parse(self) -> None:
        try:
            body = self._read_body()
            req = FetchAndParseRequest.from_dict(body)
        except ContractError as e:
            self._send_error_json(400, "CONTRACT_ERROR", str(e))
            return

        stand = k8s_store.get_stand(req.slug)
        if stand is None:
            self._send_error_json(404, "KUBECONFIG_NOT_FOUND", f"Стенд '{req.slug}' не найден")
            return
        try:
            ctx = k8s_store.load_context(req.slug)
        except (KubeconfigError, OSError) as e:
            self._send_error_json(422, "KUBECONFIG_PARSE_ERROR", str(e))
            return

        # Склейка нескольких подов в NDJSON — см. k8s_client.build_log_record за
        # тем, как строки лога превращаются в записи (плоское слияние container_name
        # для JSON-логов, обёртка {"log": ...} для plain-text). container_name уже
        # в списке распознаваемых ключей источника на фронте (web/core.js SRC_KEYS)
        # — фильтр «ИСТОЧНИКИ» подхватывает поды автоматически.
        lines: list[str] = []
        partial_errors: list[str] = []
        for pod in req.pods:
            try:
                raw = k8s_client.fetch_pod_logs(ctx, ctx.namespace, pod, req.container, req.since_seconds)
            except K8sClientError as e:
                if len(req.pods) > 1:
                    partial_errors.append(f"{pod}: {e}")
                    continue
                self._send_error_json(e.http_status, e.code, str(e))
                return
            for line in raw.splitlines():
                if not line.strip():
                    continue
                record = k8s_client.build_log_record(pod, line)
                lines.append(json.dumps(record, ensure_ascii=False))

        if not lines:
            if partial_errors:
                self._send_error_json(502, "K8S_UNREACHABLE", "; ".join(partial_errors))
            else:
                self._send_error_json(404, "K8S_POD_NOT_FOUND", "Логи не получены ни для одного пода")
            return

        raw_text = "\n".join(lines)
        parse_req = ParseRequest(source=Source(kind="inline", text=raw_text), options=req.parse_options)
        result = parse(parse_req, correlation_id=self._corr())

        # raw_text кладём В САМ снэпшот, а не только в ответ: иначе повторно открытый
        # из истории снэпшот приходит без источника, фронт не может пересобрать
        # ParseRequest, и экспорт такого снэпшота падает с «Сначала выполните
        # парсинг». Для сравнения «до/после» открытие старого снэпшота — основной
        # сценарий, поэтому он обязан быть полноценным, а не только просматриваемым.
        out = result.to_dict()
        out["raw_text"] = raw_text

        k8s_store.touch_last_used(req.slug)
        snap_meta = k8s_snapshots.save_snapshot(
            slug=req.slug, namespace=ctx.namespace, pods=req.pods,
            since_seconds=req.since_seconds, label=req.snapshot_label,
            result_dict=out, errors=result.metrics.errors, warnings=result.metrics.warnings,
        )
        log_event(
            logger_k8s, "fetch_and_parse_done", slug=req.slug, pods=req.pods,
            since_seconds=req.since_seconds, snapshot_id=snap_meta.snapshot_id,
            records=result.metrics.filtered, correlation_id=self._corr(),
        )
        out["snapshot_id"] = snap_meta.snapshot_id
        if partial_errors:
            out["k8s_partial_errors"] = partial_errors
        self._send_json(out)

    # --- статика -------------------------------------------------------- #
    def _serve_static(self, path: str) -> None:
        rel = "index.html" if path == "/" else path.lstrip("/")
        target = (_WEB_DIR / rel).resolve()
        # Защита от path traversal: target обязан лежать ВНУТРИ _WEB_DIR.
        # Сравниваем по границе пути (is_relative_to), а не префиксом строки —
        # иначе соседний каталог вроде «../web-secret/...» прошёл бы startswith.
        if not target.is_relative_to(_WEB_DIR.resolve()) or not target.is_file():
            self._send_error_json(404, "NOT_FOUND", f"Файл не найден: {path}")
            return
        ctype = mimetypes.guess_type(str(target))[0] or "application/octet-stream"
        data = target.read_bytes()
        self.send_response(200)
        self.send_header("Content-Type", ctype)
        self.send_header("Content-Length", str(len(data)))
        # Не кэшируем статику: локальный инструмент, файлы крошечные, а кэш браузера
        # приводил к тому, что правки JS/CSS не подхватывались без жёсткой перезагрузки.
        self.send_header("Cache-Control", "no-store")
        self.end_headers()
        self.wfile.write(data)

    # --- логирование запросов через структурный логгер ------------------ #
    def log_message(self, fmt: str, *args) -> None:  # noqa: A003
        log_event(
            logger, "http_request", level=logging.DEBUG,
            client=self.address_string(), request=fmt % args,
        )


def run(host: str = "127.0.0.1", port: int = 8765) -> None:
    setup_logging()
    httpd = ThreadingHTTPServer((host, port), Handler)
    log_event(logger, "server_started", host=host, port=port, url=f"http://{host}:{port}")
    try:
        httpd.serve_forever()
    except KeyboardInterrupt:
        log_event(logger, "server_stopped")
        httpd.server_close()


def main() -> None:
    import os
    ap = argparse.ArgumentParser(description="logzilla3000 HTTP-сервер")
    ap.add_argument("--host", default="127.0.0.1")
    ap.add_argument("--port", type=int, default=int(os.environ.get("PORT", 8765)))
    args = ap.parse_args()
    run(host=args.host, port=args.port)


if __name__ == "__main__":
    main()
