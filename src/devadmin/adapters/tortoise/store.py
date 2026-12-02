from collections import defaultdict
from datetime import datetime
from typing import Any

from tortoise import connections, timezone
from tortoise.backends.base.client import BaseDBAsyncClient
from tortoise.expressions import Subquery
from tortoise.transactions import in_transaction

from devadmin.adapters.tortoise.models import DevadminAction, DevadminChange
from devadmin.history.records import (
    ACTION_KINDS,
    ACTION_SOURCES,
    CHANGE_OPS,
    ActionRecord,
    ChangeRecord,
    HistoryEntry,
)

TEXT_LENGTH = 255
ACTOR_ID_LENGTH = 64
IP_LENGTH = 45


class TortoiseHistoryStore:
    def __init__(self, connection_name: str | None = None) -> None:
        self.connection_name = connection_name

    def _connection_name(self) -> str | None:
        return self.connection_name or DevadminAction._meta.default_connection

    async def insert(self, action: ActionRecord, changes: list[ChangeRecord]) -> int:
        action_row = _action_row(action)
        change_rows = [_change_row(change) for change in changes]
        async with in_transaction(self._connection_name()) as connection:
            saved = await DevadminAction.create(using_db=connection, **action_row)
            if change_rows:
                await DevadminChange.bulk_create(
                    [DevadminChange(action_id=saved.id, **row) for row in change_rows], using_db=connection
                )
        return saved.id

    async def object_history(
        self, model_key: str, object_pk: str, offset: int, limit: int
    ) -> list[HistoryEntry]:
        connection = connections.get(self._connection_name())
        touched = DevadminChange.filter(model_key=model_key, object_pk=object_pk).values("action_id")
        actions = (
            await DevadminAction.filter(id__in=Subquery(touched))
            .using_db(connection)
            .order_by("-id")
            .offset(offset)
            .limit(limit)
        )
        return await _entries(connection, actions, {"model_key": model_key, "object_pk": object_pk})

    async def recent(self, offset: int, limit: int) -> list[HistoryEntry]:
        connection = connections.get(self._connection_name())
        actions = await DevadminAction.all().using_db(connection).order_by("-id").offset(offset).limit(limit)
        return await _entries(connection, actions, {})

    async def action(self, action_id: int) -> HistoryEntry | None:
        connection = connections.get(self._connection_name())
        actions = await DevadminAction.filter(id=action_id).using_db(connection)
        found = await _entries(connection, actions, {})
        return found[0] if found else None

    async def purge(self, older_than: datetime, batch: int = 500) -> int:
        if older_than.utcoffset() is None:
            raise ValueError("older_than must be an aware datetime")
        if batch < 1:
            raise ValueError("batch must be at least 1")
        cutoff = older_than.astimezone(timezone.now().tzinfo)
        removed = 0
        while True:
            async with in_transaction(self._connection_name()) as connection:
                ids = (
                    await DevadminAction.filter(created_at__lt=cutoff)
                    .using_db(connection)
                    .order_by("id")
                    .limit(batch)
                    .values_list("id", flat=True)
                )
                if ids:
                    await DevadminChange.filter(action_id__in=ids).using_db(connection).delete()
                    await DevadminAction.filter(id__in=ids).using_db(connection).delete()
            removed += len(ids)
            if len(ids) < batch:
                return removed


async def _entries(
    connection: BaseDBAsyncClient, actions: list[DevadminAction], only: dict[str, str]
) -> list[HistoryEntry]:
    if not actions:
        return []
    rows = (
        await DevadminChange.filter(action_id__in=[action.id for action in actions], **only)
        .using_db(connection)
        .order_by("id")
    )
    changes: dict[int, list[ChangeRecord]] = defaultdict(list)
    for row in rows:
        changes[row.action_id].append(
            ChangeRecord(
                model_key=row.model_key,
                object_pk=row.object_pk,
                object_repr=row.object_repr,
                op=row.op,
                changes=row.changes,
                snapshot=row.snapshot,
                field_labels=row.field_labels,
            )
        )
    return [
        HistoryEntry(
            action_id=action.id,
            created_at=action.created_at,
            actor_repr=action.actor_repr,
            kind=action.kind,
            summary=action.summary,
            source=action.source,
            changes=changes[action.id],
            meta=action.meta if isinstance(action.meta, dict) else {},
        )
        for action in actions
    ]


def _bounded(value: str | None, length: int, name: str) -> str | None:
    if value is not None and len(value) > length:
        raise ValueError(f"{name} is longer than {length} characters")
    return value


def _action_row(action: ActionRecord) -> dict[str, Any]:
    if action.kind not in ACTION_KINDS:
        raise ValueError(f"unknown action kind {action.kind!r}")
    if action.source not in ACTION_SOURCES:
        raise ValueError(f"unknown action source {action.source!r}")
    return {
        "actor_id": _bounded(action.actor_id, ACTOR_ID_LENGTH, "actor_id"),
        "actor_repr": action.actor_repr[:TEXT_LENGTH],
        "kind": action.kind,
        "summary": action.summary,
        "source": action.source,
        "ip": _bounded(action.ip, IP_LENGTH, "ip"),
        "meta": action.meta if action.meta is not None else {},
    }


def _change_row(change: ChangeRecord) -> dict[str, Any]:
    if change.op not in CHANGE_OPS:
        raise ValueError(f"unknown change op {change.op!r}")
    return {
        "model_key": _bounded(change.model_key, TEXT_LENGTH, "model_key"),
        "object_pk": _bounded(change.object_pk, TEXT_LENGTH, "object_pk"),
        "object_repr": change.object_repr[:TEXT_LENGTH],
        "op": change.op,
        "changes": change.changes,
        "snapshot": change.snapshot,
        "field_labels": change.field_labels,
    }
