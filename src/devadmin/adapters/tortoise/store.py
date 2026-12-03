from collections import defaultdict
from datetime import datetime
from typing import Any

from pypika_tortoise import Criterion, Table
from pypika_tortoise.analytics import Count as WindowCount
from pypika_tortoise.analytics import RowNumber
from pypika_tortoise.functions import Count
from tortoise import connections, timezone
from tortoise.backends.base.client import BaseDBAsyncClient
from tortoise.exceptions import FieldError
from tortoise.expressions import Subquery
from tortoise.transactions import in_transaction

from devadmin.adapters.tortoise.models import UNREADABLE, DevadminAction, DevadminChange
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

    async def recent(self, offset: int, limit: int, per_action: int | None = None) -> list[HistoryEntry]:
        connection = connections.get(self._connection_name())
        actions = await DevadminAction.all().using_db(connection).order_by("-id").offset(offset).limit(limit)
        if per_action is None:
            return await _entries(connection, actions, {})
        return await _capped(connection, actions, per_action, None)

    async def actions(
        self, action_ids: list[int], per_action: int, skip: tuple[str, str] | None = None
    ) -> list[HistoryEntry]:
        if not action_ids:
            return []
        connection = connections.get(self._connection_name())
        actions = await DevadminAction.filter(id__in=list(action_ids)).using_db(connection).order_by("-id")
        return await _capped(connection, actions, per_action, skip)

    async def action(self, action_id: int, only: tuple[str, str] | None = None) -> HistoryEntry | None:
        connection = connections.get(self._connection_name())
        actions = await DevadminAction.filter(id=action_id).using_db(connection)
        wanted = {} if only is None else {"model_key": only[0], "object_pk": only[1]}
        found = await _entries(connection, actions, wanted)
        return found[0] if found else None

    async def change_count(self, action_id: int) -> int:
        connection = connections.get(self._connection_name())
        return await DevadminChange.filter(action_id=action_id).using_db(connection).count()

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
    spoiled: set[int] = set()
    for row in rows:
        stored = {name: getattr(row, name) for name in _JSON_COLUMNS}
        _collect(changes, spoiled, row.action_id, row.model_key, row.object_pk, row.object_repr, row.op, stored)
    return _built(actions, changes, spoiled)


_JSON_COLUMNS = ("changes", "snapshot", "field_labels")
_KEY_BATCH = 400


def _collect(
    changes: dict[int, list[ChangeRecord]],
    spoiled: set[int],
    action_id: int,
    model_key: str,
    object_pk: str,
    object_repr: str,
    op: Any,
    stored: dict[str, Any],
) -> None:
    if any(value is UNREADABLE for value in stored.values()):
        spoiled.add(action_id)
        stored = {name: {} for name in stored}
    changes[action_id].append(
        ChangeRecord(model_key=model_key, object_pk=object_pk, object_repr=object_repr, op=op, **stored)
    )


def _built(
    actions: list[DevadminAction],
    changes: dict[int, list[ChangeRecord]],
    spoiled: set[int],
    totals: dict[int, int] | None = None,
    repeated: dict[int, set[tuple[str, str, str]]] | None = None,
) -> list[HistoryEntry]:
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
            unreadable=action.meta is UNREADABLE or action.id in spoiled,
            total=None if totals is None else totals.get(action.id, 0),
            repeated=frozenset((repeated or {}).get(action.id, ())),
        )
        for action in actions
    ]


def _inline_key(action: DevadminAction) -> tuple[str, str] | None:
    meta = action.meta if isinstance(action.meta, dict) else {}
    marker = meta.get("inline")
    if action.source != "panel" or not isinstance(marker, dict):
        return None
    model_key, object_pk = marker.get("model"), marker.get("pk")
    if not isinstance(model_key, str) or not isinstance(object_pk, str):
        return None
    return model_key, object_pk


async def _rows(connection: BaseDBAsyncClient, statement: Any) -> list[dict[str, Any]]:
    return await connection.execute_query_dict(*statement.get_parameterized_sql())


async def _capped(
    connection: BaseDBAsyncClient, actions: list[DevadminAction], per_action: int, skip: tuple[str, str] | None
) -> list[HistoryEntry]:
    if not actions:
        return []
    table = Table(DevadminChange._meta.db_table)
    query = connection.query_class
    condition = table.action_id.isin([action.id for action in actions])
    if skip is not None:
        condition &= ~((table.model_key == skip[0]) & (table.object_pk == skip[1]))
    columns = ["id", "action_id", "model_key", "object_pk", "object_repr", "op", *_JSON_COLUMNS]
    numbered = (
        query.from_(table)
        .select(
            table.id,
            RowNumber().over(table.action_id).orderby(table.id).as_("position"),
            WindowCount(table.id).over(table.action_id).as_("total"),
        )
        .where(condition)
    )
    window = (
        query.from_(table)
        .join(numbered)
        .on(table.id == numbered.id)
        .select(*[table.field(name) for name in columns], numbered.total)
        .where(numbered.position <= per_action)
    )
    found = {int(row["id"]): row for row in await _rows(connection, window)}
    totals = {int(row["action_id"]): int(row["total"]) for row in found.values()}
    markers = []
    for action in actions:
        key = _inline_key(action)
        if key is not None and key != skip and totals.get(action.id, 0) > per_action:
            markers.append((table.action_id == action.id) & (table.model_key == key[0]) & (table.object_pk == key[1]))
    if markers:
        marked = query.from_(table).select(*[table.field(name) for name in columns]).where(Criterion.any(markers))
        for row in await _rows(connection, marked):
            found.setdefault(int(row["id"]), row)
    loaded: dict[int, int] = defaultdict(int)
    for row in found.values():
        loaded[int(row["action_id"])] += 1
    partial = [action_id for action_id, total in totals.items() if total > loaded[action_id]]
    repeated: dict[int, set[tuple[str, str, str]]] = defaultdict(set)
    keys = sorted({row["object_pk"] for row in found.values() if int(row["action_id"]) in partial})
    for start in range(0, len(keys), _KEY_BATCH):
        grouped = (
            query.from_(table)
            .select(table.action_id, table.model_key, table.object_pk, table.op)
            .where(condition & table.action_id.isin(partial) & table.object_pk.isin(keys[start : start + _KEY_BATCH]))
            .groupby(table.action_id, table.model_key, table.object_pk, table.op)
            .having(Count(table.action_id) > 1)
        )
        for row in await _rows(connection, grouped):
            repeated[int(row["action_id"])].add((row["model_key"], row["object_pk"], row["op"]))
    changes: dict[int, list[ChangeRecord]] = defaultdict(list)
    spoiled: set[int] = set()
    fields = DevadminChange._meta.fields_map
    for row_id in sorted(found):
        row = found[row_id]
        stored = {name: _decoded(fields[name], row[name]) for name in _JSON_COLUMNS}
        action_id = int(row["action_id"])
        _collect(changes, spoiled, action_id, row["model_key"], row["object_pk"], row["object_repr"], row["op"], stored)
    return _built(actions, changes, spoiled, totals, repeated)


def _decoded(field: Any, value: Any) -> Any:
    try:
        return field.to_python_value(value)
    except FieldError:
        return UNREADABLE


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
