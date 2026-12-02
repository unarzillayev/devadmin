from contextlib import AbstractAsyncContextManager
from typing import TYPE_CHECKING, Any

if TYPE_CHECKING:
    from devadmin.history.service import ActionCollector, History

_bound: "History | None" = None


def bind(history: "History | None") -> None:
    global _bound
    _bound = history


def bound() -> "History | None":
    return _bound


def _configured() -> "History":
    if _bound is None:
        raise RuntimeError("devadmin is not configured")
    return _bound


def action(
    *,
    actor: Any | None,
    summary: str,
    kind: str = "custom",
    source: str = "code",
    ip: str | None = None,
    meta: dict | None = None,
) -> "AbstractAsyncContextManager[ActionCollector]":
    return _configured().action(actor=actor, summary=summary, kind=kind, source=source, ip=ip, meta=meta)


def snapshot(obj: Any) -> dict:
    return _configured().snapshot(obj)
