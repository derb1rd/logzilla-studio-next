"""Хранилище снэпшотов fetch'ей — история для сравнения "до/после".

Каждый fetch сохраняется как отдельный снэпшот (не перетирает предыдущие).
Лимит на стенд — старые вытесняются автоматически при превышении, без фоновых
процессов/демонов.
"""

from __future__ import annotations

import json
import re
from dataclasses import dataclass
from datetime import datetime, timezone
from pathlib import Path
from uuid import uuid4

from .store import data_dir

MAX_SNAPSHOTS_PER_STAND = 50

# snapshot_id всегда вида "s-<hex>" (см. save_snapshot). Строгая проверка перед
# склейкой с путём закрывает path traversal: id приходит из URL, а delete_snapshot
# рекурсивно чистит директорию — на traversal-id это был бы примитив удаления
# произвольного каталога. См. store.is_safe_slug.
_SNAPSHOT_ID_RE = re.compile(r"\As-[a-z0-9]+\Z")


def _is_safe_id(snapshot_id: str) -> bool:
    return isinstance(snapshot_id, str) and bool(_SNAPSHOT_ID_RE.match(snapshot_id))


def _snapshots_dir() -> Path:
    return data_dir() / "snapshots"


@dataclass
class SnapshotMeta:
    snapshot_id: str
    slug: str
    namespace: str
    pods: list[str]
    since_seconds: int
    label: str
    created_at: str
    record_count: int
    errors: int
    warnings: int

    def to_dict(self) -> dict:
        return {
            "snapshot_id": self.snapshot_id, "slug": self.slug, "namespace": self.namespace,
            "pods": self.pods, "since_seconds": self.since_seconds, "label": self.label,
            "created_at": self.created_at, "record_count": self.record_count,
            "errors": self.errors, "warnings": self.warnings,
        }


def _now_iso() -> str:
    # Микросекундная точность: несколько снэпшотов одного стенда легко попадают в
    # одну и ту же секунду (пользователь тестирует один сценарий помногу раз подряд)
    # — секундного разрешения не хватило бы для надёжной сортировки "самый старый"
    # при ротации (см. _rotate).
    return datetime.now(timezone.utc).strftime("%Y-%m-%dT%H:%M:%S.%fZ")


def save_snapshot(
    slug: str, namespace: str, pods: list[str], since_seconds: int, label: str,
    result_dict: dict, errors: int, warnings: int,
) -> SnapshotMeta:
    snapshot_id = "s-" + uuid4().hex[:8]
    d = _snapshots_dir() / snapshot_id
    d.mkdir(parents=True, exist_ok=True)

    meta = SnapshotMeta(
        snapshot_id=snapshot_id, slug=slug, namespace=namespace, pods=pods,
        since_seconds=since_seconds, label=label, created_at=_now_iso(),
        record_count=len(result_dict.get("records", [])), errors=errors, warnings=warnings,
    )
    (d / "meta.json").write_text(json.dumps(meta.to_dict(), ensure_ascii=False), encoding="utf-8")
    (d / "result.json").write_text(json.dumps(result_dict, ensure_ascii=False), encoding="utf-8")

    _rotate(slug)
    return meta


def _rotate(slug: str) -> None:
    snaps = list_snapshots(slug=slug)
    if len(snaps) <= MAX_SNAPSHOTS_PER_STAND:
        return
    snaps.sort(key=lambda s: s.created_at)
    for s in snaps[: len(snaps) - MAX_SNAPSHOTS_PER_STAND]:
        delete_snapshot(s.snapshot_id)


def list_snapshots(slug: str | None = None) -> list[SnapshotMeta]:
    d = _snapshots_dir()
    if not d.is_dir():
        return []
    out: list[SnapshotMeta] = []
    for sub in d.iterdir():
        meta_file = sub / "meta.json"
        if not meta_file.is_file():
            continue
        try:
            data = json.loads(meta_file.read_text(encoding="utf-8"))
            meta = SnapshotMeta(**data)
        except (OSError, json.JSONDecodeError, TypeError):
            continue
        if slug is not None and meta.slug != slug:
            continue
        out.append(meta)
    out.sort(key=lambda s: s.created_at, reverse=True)
    return out


def load_snapshot_result(snapshot_id: str) -> dict | None:
    if not _is_safe_id(snapshot_id):
        return None
    p = _snapshots_dir() / snapshot_id / "result.json"
    if not p.is_file():
        return None
    try:
        return json.loads(p.read_text(encoding="utf-8"))
    except (OSError, json.JSONDecodeError, ValueError):
        return None


def delete_snapshot(snapshot_id: str) -> bool:
    if not _is_safe_id(snapshot_id):
        return False
    d = _snapshots_dir() / snapshot_id
    if not d.is_dir():
        return False
    for f in d.iterdir():
        f.unlink(missing_ok=True)
    d.rmdir()
    return True


def delete_snapshots_for_slug(slug: str) -> int:
    """Удаляет все снэпшоты стенда. Вызывается при удалении самого стенда, иначе
    снэпшоты (в них — выгруженные логи) осиротели бы на диске навсегда, а стенд с
    тем же именем позже унаследовал бы чужую историю (slug выводится из имени)."""
    removed = 0
    for meta in list_snapshots(slug=slug):
        if delete_snapshot(meta.snapshot_id):
            removed += 1
    return removed
