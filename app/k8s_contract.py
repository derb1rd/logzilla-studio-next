"""Контракты HTTP-эндпоинтов /api/k8s/* — симметрично app/contract.py.

Переиспользует ContractError/ParseOptions из основного контракта: одна и та
же семантика 400 на всей границе, те же опции парсинга, что и ручной ввод.
"""

from __future__ import annotations

from dataclasses import dataclass, field
from typing import Any

from .contract import ContractError, ParseOptions

MAX_SINCE_SECONDS = 900  # 15 минут — согласованный потолок


def _require_dict(value: Any, name: str) -> dict[str, Any]:
    if not isinstance(value, dict):
        raise ContractError(f"Поле '{name}' должно быть объектом")
    return value


def _as_str(value: Any, name: str, default: str = "") -> str:
    if value is None:
        return default
    if not isinstance(value, str):
        raise ContractError(f"Поле '{name}' должно быть строкой")
    return value


def _as_int(value: Any, name: str, default: int) -> int:
    if value is None:
        return default
    if isinstance(value, bool) or not isinstance(value, int):
        raise ContractError(f"Поле '{name}' должно быть целым числом")
    return value


@dataclass
class KubeconfigUploadRequest:
    content: str
    display_name: str | None = None

    @classmethod
    def from_dict(cls, d: Any) -> "KubeconfigUploadRequest":
        d = _require_dict(d, "KubeconfigUploadRequest")
        content = d.get("content")
        if not isinstance(content, str) or not content.strip():
            raise ContractError("Поле 'content' должно быть непустой строкой (текст kubeconfig)")
        display_name = d.get("display_name")
        if display_name is not None and not isinstance(display_name, str):
            raise ContractError("Поле 'display_name' должно быть строкой")
        return cls(content=content, display_name=(display_name or None))


@dataclass
class FetchAndParseRequest:
    slug: str
    pods: list[str]
    since_seconds: int
    container: str | None = None
    snapshot_label: str = ""
    parse_options: ParseOptions = field(default_factory=ParseOptions)

    @classmethod
    def from_dict(cls, d: Any) -> "FetchAndParseRequest":
        d = _require_dict(d, "FetchAndParseRequest")
        slug = _as_str(d.get("slug"), "slug")
        if not slug:
            raise ContractError("Поле 'slug' обязательно")
        pods = d.get("pods")
        if not isinstance(pods, list) or not pods or not all(isinstance(p, str) and p for p in pods):
            raise ContractError("Поле 'pods' должно быть непустым списком строк")
        since_seconds = _as_int(d.get("since_seconds"), "since_seconds", 300)
        if since_seconds < 1 or since_seconds > MAX_SINCE_SECONDS:
            raise ContractError(f"Поле 'since_seconds' должно быть в диапазоне 1..{MAX_SINCE_SECONDS}")
        container = d.get("container")
        if container is not None and not isinstance(container, str):
            raise ContractError("Поле 'container' должно быть строкой")
        return cls(
            slug=slug,
            pods=pods,
            since_seconds=since_seconds,
            container=(container or None),
            snapshot_label=_as_str(d.get("snapshot_label"), "snapshot_label", ""),
            parse_options=ParseOptions.from_dict(d.get("parse_options")),
        )
