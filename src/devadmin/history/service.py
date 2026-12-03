from collections.abc import AsyncIterator, Callable
from contextlib import asynccontextmanager
from contextvars import ContextVar
from dataclasses import dataclass, field, replace
from typing import Any

from devadmin.adapters.base import Adapter, FieldInfo, FieldType, Filter, ModelInfo, Query
from devadmin.history.diff import build_change
from devadmin.history.encoding import copy_tree, safe_text
from devadmin.history.records import ACTION_KINDS, ACTION_SOURCES, ActionRecord, ChangeRecord

SYSTEM_ACTOR = "system"
RESERVED_META = frozenset({"inline", "selected", "links_unrecorded", "revert", "restore"})


@dataclass(frozen=True)
class _Model:
    info: ModelInfo
    fields: list[FieldInfo]
    sensitive: set[str]


@dataclass(eq=False)
class _Pending:
    op: str
    model: _Model
    pk: Any
    repr: str
    before: dict | None
    after: dict | None
    fk_reprs_before: dict[str, str]
    fk_reprs_after: dict[str, str]
    links_before: dict[str, Any] = field(default_factory=dict)
    links_after: dict[str, Any] = field(default_factory=dict)
    linked_from: list[dict[str, Any]] = field(default_factory=list)

    @property
    def key(self) -> tuple[str, str]:
        return self.model.info.key, safe_text(self.pk)

    def build(self) -> ChangeRecord | None:
        return build_change(
            self.op,
            self.model.info,
            self.pk,
            self.repr,
            self.before,
            self.after,
            self.model.fields,
            self.model.sensitive,
            self.fk_reprs_before,
            self.fk_reprs_after,
            self.links_before,
            self.links_after,
            self.linked_from,
        )


class ActionCollector:
    def __init__(self, history: "History") -> None:
        self.history = history
        self.closed = False
        self.meta: dict[str, Any] = {}
        self._items: list[_Pending | ChangeRecord] = []
        self._built: list[ChangeRecord] | None = None
        self._open: dict[tuple[str, str], _Pending] = {}

    async def record_create(self, obj: Any, *, links: dict[str, Any] | None = None) -> None:
        self._ensure_open()
        after = self.history.snapshot(obj)
        self._create(obj, after, links, await self.history.adapter.fk_reprs(obj))

    async def _record_creates(self, items: list[tuple[Any, dict[str, Any] | None]]) -> None:
        self._ensure_open()
        reprs = await self.history.adapter.fk_reprs_many([obj for obj, _ in items])
        for (obj, links), fk_reprs_after in zip(items, reprs, strict=True):
            self._create(obj, self.history.snapshot(obj), links, fk_reprs_after)

    def _create(self, obj: Any, after: dict, links: dict[str, Any] | None, fk_reprs_after: dict[str, str]) -> None:
        adapter = self.history.adapter
        model = self.history._model(type(obj))
        pending = _Pending("create", model, adapter.pk_of(obj), adapter.repr_of(obj), None, after, {}, fk_reprs_after)
        pending.links_after = dict(links or {})
        self._merge(pending)

    async def record_update(
        self,
        obj: Any,
        *,
        before: dict,
        fk_reprs_before: dict[str, str] | None = None,
        links_before: dict[str, Any] | None = None,
        links_after: dict[str, Any] | None = None,
    ) -> None:
        self._ensure_open()
        await self._update(obj, before, fk_reprs_before, links_before, links_after, None)

    async def _record_updates(
        self, items: list[tuple[Any, dict, dict[str, Any] | None, dict[str, Any] | None]]
    ) -> None:
        self._ensure_open()
        reprs = await self.history.adapter.fk_reprs_many([item[0] for item in items])
        for (obj, before, links_before, links_after), fk_reprs_after in zip(items, reprs, strict=True):
            await self._update(obj, before, None, links_before, links_after, fk_reprs_after)

    async def _update(
        self,
        obj: Any,
        before: dict,
        fk_reprs_before: dict[str, str] | None,
        links_before: dict[str, Any] | None,
        links_after: dict[str, Any] | None,
        fk_reprs_after: dict[str, str] | None,
    ) -> None:
        adapter = self.history.adapter
        model = self.history._model(type(obj))
        pk = adapter.pk_of(obj)
        after = self.history.snapshot(obj)
        probe = build_change(
            "update",
            model.info,
            pk,
            "",
            before,
            after,
            model.fields,
            model.sensitive,
            {},
            {},
            links_before,
            links_after,
        )
        if probe is None and (model.info.key, safe_text(pk)) not in self._open:
            return
        changed = set(probe.changes) if probe is not None else set()
        if fk_reprs_after is None:
            fk_reprs_after = await adapter.fk_reprs(obj)
        if fk_reprs_before is None:
            fk_reprs_before = await self.history._old_fk_reprs(model, before, changed)
        unchanged = {name: text for name, text in fk_reprs_after.items() if name not in changed}
        self._merge(
            _Pending(
                op="update",
                model=model,
                pk=pk,
                repr=adapter.repr_of(obj),
                before=before,
                after=after,
                fk_reprs_before=unchanged | fk_reprs_before,
                fk_reprs_after=fk_reprs_after,
                links_before=dict(links_before or {}),
                links_after=dict(links_after or {}),
            )
        )

    async def record_delete(
        self,
        info: ModelInfo,
        pk: Any,
        repr: str,
        before: dict,
        fk_reprs_before: dict[str, str] | None = None,
        *,
        links: dict[str, Any] | None = None,
        linked_from: list[dict[str, Any]] | None = None,
    ) -> None:
        self._ensure_open()
        model = self.history._model(info.model)
        pending = _Pending("delete", model, pk, repr, before, None, dict(fk_reprs_before or {}), {})
        pending.links_before = dict(links or {})
        pending.linked_from = list(linked_from or [])
        self._merge(pending)

    def set_meta(self, name: str, value: Any) -> None:
        if name in RESERVED_META:
            raise ValueError(f"{name!r} is a meta name the panel keeps for its own actions")
        self._set_meta(name, value)

    def _set_meta(self, name: str, value: Any) -> None:
        self._ensure_open()
        self.meta[name] = value

    def add(self, change: ChangeRecord) -> None:
        self._ensure_open()
        self._items.append(change)
        if self._built is not None:
            self._built.append(change)

    def _ensure_open(self) -> None:
        if self.closed:
            raise RuntimeError("this history action has already ended")

    def _merge(self, pending: _Pending) -> None:
        self._built = None
        current = self._open.get(pending.key)
        if current is None:
            self._items.append(pending)
            if pending.op != "delete":
                self._open[pending.key] = pending
            return
        if pending.op == "create":
            raise ValueError(f"{pending.key[0]} {pending.key[1]} is already recorded in this action")
        if pending.op == "update":
            current.after = pending.after
            current.fk_reprs_after = pending.fk_reprs_after
            current.repr = pending.repr
            current.links_before = pending.links_before | current.links_before
            current.links_after = current.links_after | pending.links_after
            return
        del self._open[pending.key]
        if current.op == "create":
            self._items = [item for item in self._items if item is not current]
            return
        current.op = "delete"
        current.after = None
        current.fk_reprs_after = {}
        current.repr = pending.repr
        current.links_before = pending.links_before | current.links_before
        current.links_after = {}
        current.linked_from = pending.linked_from

    def _absorb(self, child: "ActionCollector") -> None:
        self._ensure_open()
        self._built = None
        self.meta.update(child.meta)
        for item in child._items:
            if isinstance(item, ChangeRecord):
                self._items.append(item)
            else:
                self._merge(item)

    def _records(self) -> list[ChangeRecord]:
        if self._built is not None:
            return list(self._built)
        records = []
        for item in self._items:
            record = item if isinstance(item, ChangeRecord) else item.build()
            if record is not None:
                records.append(record)
        self._built = records
        return list(records)


_active: ContextVar[ActionCollector | None] = ContextVar("devadmin_history_action", default=None)


class History:
    def __init__(self, adapter: Adapter, sensitive_for: Callable[[str], set[str]]) -> None:
        self.adapter = adapter
        self.sensitive_for = sensitive_for
        self._registry: dict[str, ModelInfo] | None = None
        self._models: dict[Any, _Model] = {}

    def snapshot(self, obj: Any) -> dict:
        return copy_tree(self.adapter.to_dict(obj))

    @asynccontextmanager
    async def action(
        self,
        *,
        actor: Any | None,
        summary: str,
        kind: str = "custom",
        source: str = "code",
        ip: str | None = None,
        meta: dict | None = None,
    ) -> AsyncIterator[ActionCollector]:
        if kind not in ACTION_KINDS:
            raise ValueError(f"unknown action kind {kind!r}")
        if source not in ACTION_SOURCES:
            raise ValueError(f"unknown action source {source!r}")
        parent = _active.get()
        if parent is not None and parent.history is not self:
            parent = None
        record = self._action_record(actor, summary, kind, source, ip, meta)
        collector = ActionCollector(self)
        token = _active.set(collector)
        try:
            yield collector
        finally:
            _active.reset(token)
            collector.closed = True
        if parent is not None and not parent.closed:
            parent._absorb(collector)
            return
        changes = collector._records()
        if changes:
            if collector.meta:
                record = replace(record, meta={**record.meta, **collector.meta})
            await self.adapter.history.insert(record, changes)

    def _action_record(
        self, actor: Any | None, summary: str, kind: str, source: str, ip: str | None, meta: dict | None
    ) -> ActionRecord:
        if actor is None:
            actor_id, actor_repr = None, SYSTEM_ACTOR
        else:
            actor_id, actor_repr = str(self.adapter.pk_of(actor)), self.adapter.repr_of(actor)
        return ActionRecord(
            actor_id=actor_id,
            actor_repr=actor_repr,
            kind=kind,
            summary=summary,
            source=source,
            ip=ip,
            meta=meta if meta is not None else {},
        )

    def _model(self, model: Any) -> _Model:
        described = self._models.get(model)
        if described is None:
            info = next((info for info in self._infos().values() if info.model is model), None)
            if info is None:
                raise ValueError(f"{model!r} is not a registered model")
            described = _Model(info, self.adapter.describe(model), set(self.sensitive_for(info.key)))
            self._models[model] = described
        return described

    def _infos(self) -> dict[str, ModelInfo]:
        if self._registry is None:
            self._registry = {info.key: info for info in self.adapter.list_models()}
        return self._registry

    async def _old_fk_reprs(self, model: _Model, before: dict, changed: set[str]) -> dict[str, str]:
        wanted: dict[str, dict[str, dict[Any, list[str]]]] = {}
        for field in model.fields:
            if field.type is not FieldType.FK or field.name not in changed or field.name in model.sensitive:
                continue
            old = before.get(field.column)
            if old is None:
                continue
            by_key = wanted.setdefault(field.relation.target, {}).setdefault(field.relation.target_pk, {})
            by_key.setdefault(old, []).append(field.name)
        reprs: dict[str, str] = {}
        for target_key, by_field in wanted.items():
            target = self._model(self._infos()[target_key].model)
            columns = {field.name: field.column for field in target.fields}
            group = [Filter(path=name, op="in", value=list(keys)) for name, keys in by_field.items()]
            query = Query(filters=[], search=[group], ordering=[], joins=[])
            size = sum(len(keys) for keys in by_field.values())
            for row in await self.adapter.query(target.info.model, query, 0, size):
                raw = self.adapter.to_dict(row)
                for name, keys in by_field.items():
                    for field_name in keys.get(raw.get(columns[name]), []):
                        reprs[field_name] = self.adapter.repr_of(row)
        return reprs
