from dataclasses import dataclass, field
from datetime import datetime
from typing import Literal

ACTION_KINDS = frozenset({"create", "update", "delete", "action", "custom", "login", "login_failed", "export"})
ACTION_SOURCES = frozenset({"panel", "code"})
CHANGE_OPS = frozenset({"create", "update", "delete"})


@dataclass
class ChangeRecord:
    model_key: str
    object_pk: str
    object_repr: str
    op: Literal["create", "update", "delete"]
    changes: dict
    snapshot: dict
    field_labels: dict


def related_only(change: ChangeRecord) -> bool:
    return change.op == "update" and not change.changes


@dataclass
class ActionRecord:
    actor_id: str | None
    actor_repr: str
    kind: str
    summary: str
    source: Literal["panel", "code"]
    ip: str | None
    meta: dict


@dataclass
class HistoryEntry:
    action_id: int
    created_at: datetime
    actor_repr: str
    kind: str
    summary: str
    source: str
    changes: list[ChangeRecord]
    meta: dict = field(default_factory=dict)
    unreadable: bool = False
    total: int | None = None
    repeated: frozenset[tuple[str, str, str]] = frozenset()
