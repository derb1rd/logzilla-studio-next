"""Хранилище сохранённых kubeconfig'ов — файлы в data/kubeconfigs/ рядом с app/.

Ленивая инициализация: директория создаётся только при первом обращении
(upload/list), а не при старте сервера — фича опциональна, и её отсутствие не
должно требовать никаких проверок на старте.

data/ содержит секреты (bearer-токены доступа к стендам) — не коммитится
(см. .gitignore) и файлы сохраняются с ограниченными правами доступа.
"""

from __future__ import annotations

import json
import os
import re
import stat
from dataclasses import dataclass
from datetime import datetime, timezone
from pathlib import Path

from .kubeconfig import KubeContext, KubeconfigError, parse_kubeconfig

_DATA_DIR_ENV = "LOGZILLA3000_DATA_DIR"
_SLUG_RE = re.compile(r"[^a-z0-9_-]+")
# Каноничная форма slug (то, что производит _slugify). Валидные slug'и НЕ содержат
# '.', '/', '\\' — поэтому это же выражение служит защитой от path traversal: slug
# приходит и из URL, и из тела запроса (fetch-and-parse), а склеивается в имя файла
# внутри data/kubeconfigs/. Аналог is_relative_to-проверки в server._serve_static,
# но на границе доступа к данным, чтобы закрыть ОБА пути входа.
_SLUG_VALID_RE = re.compile(r"\A[a-z0-9_-]+\Z")


def is_safe_slug(slug: str) -> bool:
    return isinstance(slug, str) and bool(_SLUG_VALID_RE.match(slug))


def data_dir() -> Path:
    env = os.environ.get(_DATA_DIR_ENV)
    if env:
        return Path(env).expanduser()
    return Path(__file__).resolve().parents[2] / "data"


def _kubeconfigs_dir() -> Path:
    return data_dir() / "kubeconfigs"


def _slugify(name: str) -> str:
    slug = _SLUG_RE.sub("-", name.strip().lower()).strip("-")
    return slug or "stand"


def _unique_slug(base: str, existing: set[str]) -> str:
    if base not in existing:
        return base
    i = 2
    while f"{base}-{i}" in existing:
        i += 1
    return f"{base}-{i}"


def _now_iso() -> str:
    return datetime.now(timezone.utc).strftime("%Y-%m-%dT%H:%M:%S.%fZ")


def _chmod_600(path: Path) -> None:
    try:
        os.chmod(path, stat.S_IRUSR | stat.S_IWUSR)
    except OSError:
        pass  # best-effort — на Windows ACL работает иначе, не критичный путь


@dataclass
class StandInfo:
    slug: str
    display_name: str
    default_namespace: str
    context_name: str
    added_at: str
    last_used_at: str | None = None

    def to_dict(self) -> dict:
        return {
            "slug": self.slug,
            "display_name": self.display_name,
            "default_namespace": self.default_namespace,
            "context_name": self.context_name,
            "added_at": self.added_at,
            "last_used_at": self.last_used_at,
        }


def _meta_path(slug: str) -> Path:
    return _kubeconfigs_dir() / f"{slug}.meta.json"


def _yaml_path(slug: str) -> Path:
    return _kubeconfigs_dir() / f"{slug}.yaml"


def list_stands() -> list[StandInfo]:
    d = _kubeconfigs_dir()
    if not d.is_dir():
        return []
    out: list[StandInfo] = []
    for meta_file in sorted(d.glob("*.meta.json")):
        try:
            data = json.loads(meta_file.read_text(encoding="utf-8"))
            out.append(StandInfo(**data))
        except (OSError, json.JSONDecodeError, TypeError):
            continue  # повреждённая мета — пропускаем, не роняем список
    return out


def get_stand(slug: str) -> StandInfo | None:
    if not is_safe_slug(slug):
        return None
    p = _meta_path(slug)
    if not p.is_file():
        return None
    try:
        return StandInfo(**json.loads(p.read_text(encoding="utf-8")))
    except (OSError, json.JSONDecodeError, TypeError):
        return None


def load_context(slug: str) -> KubeContext:
    """KubeContext сохранённого стенда. Бросает KubeconfigError/OSError."""
    if not is_safe_slug(slug):
        raise KubeconfigError(f"Недопустимый идентификатор стенда: {slug!r}")
    text = _yaml_path(slug).read_text(encoding="utf-8")
    return parse_kubeconfig(text)


def save_stand(content: str, display_name: str | None) -> StandInfo:
    """Сохраняет новый kubeconfig. Валидирует его этим же парсером ДО записи на
    диск, чтобы не оставлять файлы, которые потом не сможем прочитать."""
    ctx = parse_kubeconfig(content)  # бросает KubeconfigError, если не разобрался

    kdir = _kubeconfigs_dir()
    kdir.mkdir(parents=True, exist_ok=True)

    existing = {s.slug for s in list_stands()}
    base_slug = _slugify(display_name or ctx.context_name)
    slug = _unique_slug(base_slug, existing)

    _yaml_path(slug).write_text(content, encoding="utf-8")
    _chmod_600(_yaml_path(slug))

    info = StandInfo(
        slug=slug,
        display_name=display_name or ctx.context_name,
        default_namespace=ctx.namespace,
        context_name=ctx.context_name,
        added_at=_now_iso(),
        last_used_at=None,
    )
    _meta_path(slug).write_text(json.dumps(info.to_dict(), ensure_ascii=False), encoding="utf-8")
    _chmod_600(_meta_path(slug))
    return info


def touch_last_used(slug: str) -> None:
    info = get_stand(slug)
    if info is None:
        return
    info.last_used_at = _now_iso()
    _meta_path(slug).write_text(json.dumps(info.to_dict(), ensure_ascii=False), encoding="utf-8")


def delete_stand(slug: str) -> bool:
    if not is_safe_slug(slug):
        return False
    yaml_p, meta_p = _yaml_path(slug), _meta_path(slug)
    existed = yaml_p.is_file() or meta_p.is_file()
    yaml_p.unlink(missing_ok=True)
    meta_p.unlink(missing_ok=True)
    return existed
