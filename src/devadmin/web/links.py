import json
from collections.abc import Iterator, Mapping, Sequence
from dataclasses import dataclass, field, replace
from typing import Any

from starlette.requests import Request

from devadmin.adapters.base import FieldInfo, FieldType, Filter, LinkField, Query, RejectedValue
from devadmin.core.binding import BoundAdmin
from devadmin.core.forms import FormField
from devadmin.core.links import (
    FORM_FIELDS,
    FORM_MARGIN,
    LINK_INPUTS,
    MAX_KEY_TEXT,
    MAX_LINKS,
    MAX_RECORDED_LINKS,
    NO_ROOM,
    OVER_LIMIT,
    TOO_MANY,
    Claim,
    allot,
    bad_keys_message,
    key_text,
    missing_keys_message,
    plan_links,
    read_submitted,
    resolve,
    room_message,
    target_key,
)
from devadmin.core.listing import BadRequest, scoped_rows
from devadmin.core.options import ModelAdmin
from devadmin.history.encoding import copy_tree, encode_links, safe_text
from devadmin.history.records import ChangeRecord
from devadmin.history.render import printable_line
from devadmin.web.deps import Ctx, ctx_of, parse_key

BATCH = 500
HISTORY_LINKS = 2 * MAX_LINKS
SHOWN_PREFIX = "_shown."
NOT_EDITABLE = "You cannot choose rows of the model it links to."
STALE_FIELD = "Nothing was saved, because this field cannot be edited here any more: {reason} Reload the page."


def shown_name(name: str) -> str:
    return SHOWN_PREFIX + name


class LazySchema(Mapping[str, Mapping[str, FieldInfo]]):
    def __init__(self, adapter: Any) -> None:
        self.adapter = adapter
        self._models: dict[str, Any] | None = None
        self._described: dict[str, dict[str, FieldInfo]] = {}

    def _infos(self) -> dict[str, Any]:
        if self._models is None:
            self._models = {info.key: info.model for info in self.adapter.list_models()}
        return self._models

    def model(self, key: str) -> Any:
        return self._infos()[key]

    def __getitem__(self, key: str) -> Mapping[str, FieldInfo]:
        if key not in self._described:
            model = self._infos()[key]
            self._described[key] = {field.name: field for field in self.adapter.describe(model)}
        return self._described[key]

    def __iter__(self) -> Iterator[str]:
        return iter(self._infos())

    def __len__(self) -> int:
        return len(self._infos())

    def pk(self, key: str) -> FieldInfo:
        return next(info for info in self[key].values() if info.pk)


def viewable(request: Request, key: str) -> BoundAdmin | None:
    try:
        admin = ctx_of(request).site.get(key)
    except KeyError:
        return None
    return admin if admin.options.has_view_permission(request) else None


def link_target(request: Request, info: FieldInfo) -> BoundAdmin | None:
    if info.relation is None:
        return None
    return viewable(request, info.relation.target)


async def choosable(request: Request, target: BoundAdmin, keys: list[Any]) -> dict[str, str]:
    ctx = ctx_of(request)
    found: dict[str, str] = {}
    unique = list({key_text(key): key for key in keys}.values())
    for start in range(0, len(unique), BATCH):
        try:
            rows = await scoped_rows(target, ctx.adapter, unique[start : start + BATCH], request)
        except BadRequest:
            continue
        for row in rows:
            if target.options.has_view_permission(request, row):
                found[key_text(ctx.adapter.pk_of(row))] = ctx.adapter.repr_of(row)
    return found


async def names_of(ctx: Ctx, schema: LazySchema, key: str, keys: list[Any]) -> dict[str, str]:
    try:
        model = schema.model(key)
        pk = schema.pk(key)
    except (KeyError, StopIteration):
        return {}
    unique = list({key_text(value): value for value in keys}.values())
    found: dict[str, str] = {}
    for start in range(0, len(unique), BATCH):
        chunk = unique[start : start + BATCH]
        query = Query(filters=[Filter(pk.name, "in", chunk)], search=[], ordering=[], joins=[])
        try:
            rows = await ctx.adapter.query(model, query, 0, len(chunk))
        except RejectedValue:
            continue
        for row in rows:
            found[key_text(ctx.adapter.pk_of(row))] = ctx.adapter.repr_of(row)
    return found


async def encoded(ctx: Ctx, schema: LazySchema, target: str, keys: list[Any]) -> list[dict[str, Any]]:
    names = await names_of(ctx, schema, target, keys)
    return encode_links([(key, names.get(key_text(key))) for key in keys])


async def link_sets(ctx: Ctx, model_key: str, pk: Any, fields: list[FieldInfo]) -> dict[str, Any]:
    schema = LazySchema(ctx.adapter)
    model = schema.model(model_key)
    sets: dict[str, Any] = {}
    for info in fields:
        if info.relation is None:
            continue
        pairs = await ctx.adapter.read_links(model, info.name, [pk], "owner", HISTORY_LINKS + 1)
        if len(pairs) > HISTORY_LINKS:
            sets[info.name] = {"count": len(pairs)}
            continue
        sets[info.name] = await encoded(ctx, schema, info.relation.target, [target for _, target in pairs])
    return sets


async def link_sets_many(ctx: Ctx, model_key: str, pks: list[Any], fields: list[FieldInfo]) -> list[dict[str, Any]]:
    schema = LazySchema(ctx.adapter)
    model = schema.model(model_key)
    sets: list[dict[str, Any]] = [{} for _ in pks]
    texts = [key_text(pk) for pk in pks]
    for info in fields:
        if info.relation is None:
            continue
        limit = len(pks) * (HISTORY_LINKS + 1)
        pairs = await ctx.adapter.read_links(model, info.name, pks, "owner", limit) if pks else []
        if len(pairs) >= limit:
            for index, pk in enumerate(pks):
                sets[index].update(await link_sets(ctx, model_key, pk, [info]))
            continue
        by_owner: dict[str, list[Any]] = {}
        for owner, target in pairs:
            by_owner.setdefault(key_text(owner), []).append(target)
        shown = [target for targets in by_owner.values() if len(targets) <= HISTORY_LINKS for target in targets]
        names = await names_of(ctx, schema, info.relation.target, shown)
        for index, text in enumerate(texts):
            targets = by_owner.get(text, [])
            if len(targets) > HISTORY_LINKS:
                sets[index][info.name] = {"count": HISTORY_LINKS + 1}
            else:
                sets[index][info.name] = encode_links([(key, names.get(key_text(key))) for key in targets])
    return sets


@dataclass
class LinkState:
    info: FieldInfo
    target: BoundAdmin | None
    key: FieldInfo | None
    current: list[Any] = field(default_factory=list)
    names: dict[str, str] = field(default_factory=dict)
    blocked: str | None = None
    room: int = 0
    fixed: bool = False

    @property
    def hidden(self) -> list[Any]:
        return [key for key in self.current if key_text(key) not in self.names]

    @property
    def editable(self) -> bool:
        return self.target is not None and self.key is not None and self.blocked is None


def link_form_fields(fields: list[FormField]) -> list[FormField]:
    return [form_field for form_field in fields if form_field.info.type is FieldType.M2M]


async def load_states(
    request: Request,
    admin: BoundAdmin,
    obj: Any | None,
    fields: list[FormField],
    claims: Sequence[Claim] = (),
) -> dict[str, LinkState]:
    ctx = ctx_of(request)
    schema = LazySchema(ctx.adapter)
    states: dict[str, LinkState] = {}
    others = sum(1 for form_field in fields if not form_field.readonly and form_field.info.type is not FieldType.M2M)
    budget = FORM_FIELDS - FORM_MARGIN - others
    pending: list[tuple[LinkState, Claim]] = []
    for form_field in link_form_fields(fields):
        info = form_field.info
        state = LinkState(info, link_target(request, info), target_key(schema, info), fixed=form_field.readonly)
        if obj is not None:
            pk = ctx.adapter.pk_of(obj)
            pairs = await ctx.adapter.read_links(admin.info.model, info.name, [pk], "owner", MAX_LINKS + 1)
            state.current = [target for _, target in pairs]
        if len(state.current) > MAX_LINKS:
            state.current = state.current[:MAX_LINKS]
            state.blocked = TOO_MANY
        if state.target is not None and state.current:
            state.names = await choosable(request, state.target, state.current)
        if not form_field.readonly and state.editable:
            pending.append((state, Claim(LINK_INPUTS + len(state.names), 1, MAX_LINKS - len(state.current))))
        states[info.name] = state
    allot(budget, [claim for _, claim in pending] + list(claims))
    for state, claim in pending:
        if claim.fits:
            state.room = claim.room
        else:
            state.blocked = NO_ROOM
    return states


@dataclass(frozen=True)
class LinkChange:
    info: FieldInfo
    add: list[Any]
    remove: list[Any]


@dataclass
class LinkCheck:
    changes: dict[str, LinkChange] = field(default_factory=dict)
    errors: dict[str, str] = field(default_factory=dict)
    wanted: dict[str, list[str]] = field(default_factory=dict)
    names: dict[str, dict[str, str]] = field(default_factory=dict)
    shown: dict[str, list[str]] = field(default_factory=dict)


def _shown(form: Any, name: str) -> list[str] | None:
    raw = form.get(shown_name(name))
    if not isinstance(raw, str) or len(raw) > (MAX_KEY_TEXT + 8) * MAX_LINKS:
        return None
    try:
        value = json.loads(raw)
    except (ValueError, RecursionError):
        return None
    if not isinstance(value, list) or len(value) > MAX_LINKS or not all(isinstance(item, str) for item in value):
        return None
    return list(dict.fromkeys(value))


def _edited(form: Any, name: str, state: LinkState) -> bool:
    values = [value for value in form.getlist(name) if not isinstance(value, str) or value.strip() != ""]
    if not form.getlist(name):
        return False
    posted = _shown(form, name)
    if posted is None:
        return False
    return set(values) != set(posted)


def shown_value(texts: list[str]) -> str:
    return json.dumps(texts, ensure_ascii=False)


async def check_links(
    request: Request, states: Mapping[str, LinkState], fields: list[FormField], form: Any
) -> LinkCheck:
    check = LinkCheck()
    for form_field in link_form_fields(fields):
        name = form_field.info.name
        state = states.get(name)
        if state is None or state.fixed:
            continue
        if form_field.readonly or not state.editable:
            if _edited(form, name, state):
                check.errors[name] = STALE_FIELD.format(reason=state.blocked or NOT_EDITABLE)
            continue
        known = {key_text(key): key for key in state.current}
        submitted = read_submitted(list(form.getlist(name)), state.key, known)
        if not submitted.present:
            continue
        posted = _shown(form, name)
        seen = set(state.names) if posted is None else set(posted)
        check.shown[name] = list(state.names) if posted is None else posted
        linked = set(known)
        pending = [
            candidate
            for candidates in submitted.entries
            for candidate in candidates
            if key_text(candidate) not in linked and key_text(candidate) not in seen
        ]
        found = await choosable(request, state.target, pending) if pending else {}
        keys, missing = resolve(submitted.entries, lambda text: text in linked or text in seen or text in found)
        check.wanted[name] = [key_text(key) for key in keys]
        check.names[name] = found
        if submitted.bad:
            check.errors[name] = bad_keys_message(submitted.bad)
            continue
        if missing:
            check.errors[name] = missing_keys_message(missing)
            continue
        plan = plan_links(state.current, set(state.names), keys, lambda key: key_text(key) in found, seen)
        if len(plan.final) > MAX_LINKS:
            check.errors[name] = OVER_LIMIT
            continue
        if len(plan.add) > state.room:
            check.errors[name] = room_message(state.room)
            continue
        if plan.add or plan.remove:
            check.changes[name] = LinkChange(form_field.info, plan.add, plan.remove)
    return check


async def apply_links(ctx: Ctx, model: Any, pk: Any, changes: Mapping[str, LinkChange]) -> None:
    for name, change in changes.items():
        await ctx.adapter.remove_links(model, name, pk, change.remove)
        await ctx.adapter.add_links(model, name, pk, change.add)


@dataclass
class DeletedLinks:
    forward: dict[tuple[str, str], dict[str, Any]] = field(default_factory=dict)
    reverse: dict[tuple[str, str], list[dict[str, Any]]] = field(default_factory=dict)
    unrecorded: list[tuple[str, str]] = field(default_factory=list)

    def of(self, key: str, pk: Any) -> dict[str, Any]:
        return self.forward.get((key, safe_text(pk)), {})

    def to(self, key: str, pk: Any) -> list[dict[str, Any]]:
        return self.reverse.get((key, safe_text(pk)), [])


def _sensitive(ctx: Ctx, key: str) -> set[str]:
    try:
        return ctx.site.sensitive_fields(key)
    except KeyError:
        return set()


@dataclass
class _Job:
    side: str
    link: LinkField
    key: str
    pks: list[Any]
    counts: dict[str, int]


def _stored_count(count: int) -> int:
    return count if count <= MAX_LINKS else 0


@dataclass
class LinkBudget:
    used: int = 0
    unrecorded: list[tuple[str, str]] = field(default_factory=list)


async def deleted_links(ctx: Ctx, rows: Mapping[str, list[Any]], budget: LinkBudget | None = None) -> DeletedLinks:
    schema = LazySchema(ctx.adapter)
    found = DeletedLinks()
    links = [link for link in ctx.adapter.link_fields() if link.removed_with_ends]
    jobs: list[_Job] = []
    for key, pks in rows.items():
        if not pks:
            continue
        sensitive = _sensitive(ctx, key)
        for link in links:
            if link.model_key == key:
                if link.field in sensitive:
                    jobs.append(_Job("hidden", link, key, pks, {}))
                else:
                    jobs.append(_Job("owner", link, key, pks, await _counts(ctx, schema, link, pks, "owner")))
            if link.target == key and link.field not in _sensitive(ctx, link.model_key):
                jobs.append(_Job("target", link, key, pks, await _counts(ctx, schema, link, pks, "target")))
    totals: dict[tuple[str, str], int] = {}
    for job in jobs:
        for pk in job.pks:
            mark = (job.key, safe_text(pk))
            totals[mark] = totals.get(mark, 0) + _stored_count(job.counts.get(key_text(pk), 0))
    admitted: set[tuple[str, str]] = set()
    used = budget.used if budget is not None else 0
    for key, pks in rows.items():
        for pk in pks:
            mark = (key, safe_text(pk))
            total = totals.get(mark, 0)
            if used + total > MAX_RECORDED_LINKS:
                found.unrecorded.append(mark)
            else:
                used += total
                admitted.add(mark)
    if budget is not None:
        budget.used = used
        budget.unrecorded.extend(found.unrecorded)
    for job in jobs:
        pks = [pk for pk in job.pks if (job.key, safe_text(pk)) in admitted]
        if not pks:
            continue
        if job.side == "hidden":
            for pk in pks:
                found.forward.setdefault((job.key, safe_text(pk)), {})[job.link.field] = []
        elif job.side == "owner":
            await _forward(ctx, schema, found, job.link, pks, job.counts)
        else:
            await _reverse(ctx, schema, found, job.link, pks, job.counts)
    return found


async def _counts(ctx: Ctx, schema: LazySchema, link: LinkField, pks: list[Any], side: str) -> dict[str, int]:
    counts = await ctx.adapter.count_links(schema.model(link.model_key), link.field, pks, side)
    return {key_text(key): count for key, count in counts.items()}


async def _grouped(
    ctx: Ctx, schema: LazySchema, link: LinkField, pks: list[Any], side: str, counts: dict[str, int]
) -> dict[str, list[Any]]:
    small = [pk for pk in pks if 0 < counts.get(key_text(pk), 0) <= MAX_LINKS]
    total = sum(counts[key_text(pk)] for pk in small)
    grouped: dict[str, list[Any]] = {}
    if small:
        model = schema.model(link.model_key)
        for owner, target in await ctx.adapter.read_links(model, link.field, small, side, total):
            mine, theirs = (owner, target) if side == "owner" else (target, owner)
            grouped.setdefault(key_text(mine), []).append(theirs)
    return grouped


async def _forward(
    ctx: Ctx, schema: LazySchema, found: DeletedLinks, link: LinkField, pks: list[Any], counts: dict[str, int]
) -> None:
    grouped = await _grouped(ctx, schema, link, pks, "owner", counts)
    names = await names_of(ctx, schema, link.target, [key for keys in grouped.values() for key in keys])
    for pk in pks:
        count = counts.get(key_text(pk), 0)
        if count > MAX_LINKS:
            value: Any = {"count": count}
        else:
            value = encode_links([(key, names.get(key_text(key))) for key in grouped.get(key_text(pk), [])])
        found.forward.setdefault((link.model_key, safe_text(pk)), {})[link.field] = value


async def _reverse(
    ctx: Ctx, schema: LazySchema, found: DeletedLinks, link: LinkField, pks: list[Any], counts: dict[str, int]
) -> None:
    grouped = await _grouped(ctx, schema, link, pks, "target", counts)
    names = await names_of(ctx, schema, link.model_key, [key for keys in grouped.values() for key in keys])
    for pk in pks:
        count = counts.get(key_text(pk), 0)
        if not count:
            continue
        entry: dict[str, Any] = {"model": link.model_key, "field": link.field}
        if count > MAX_LINKS:
            entry["count"] = count
        else:
            owners = grouped.get(key_text(pk), [])
            entry["rows"] = encode_links([(owner, names.get(key_text(owner))) for owner in owners])
        found.reverse.setdefault((link.target, safe_text(pk)), []).append(entry)


def _overrides(admin: BoundAdmin, name: str) -> bool:
    options = admin.options
    return getattr(type(options), name) is not getattr(ModelAdmin, name) or name in vars(options)


def object_dependent(admin: BoundAdmin) -> bool:
    return _overrides(admin, "has_view_permission") or _overrides(admin, "get_queryset_filters")


def _items(value: Any) -> list[dict[str, Any]]:
    if not isinstance(value, list):
        return []
    return [item for item in value if isinstance(item, dict) and "pk" in item]


def _link_targets(change: ChangeRecord, fields: Mapping[str, FieldInfo]) -> list[tuple[str | None, list[dict]]]:
    found: list[tuple[str | None, list[dict]]] = []
    stored = change.snapshot if change.op == "delete" else change.changes
    labels = change.field_labels if isinstance(change.field_labels, dict) else {}
    for name, value in (stored.items() if isinstance(stored, dict) else []):
        info = fields.get(name) if isinstance(name, str) else None
        label = labels.get(name) if isinstance(name, str) else None
        stored_kind = label.get("type") if isinstance(label, dict) else None
        if (info.type if info is not None else stored_kind) != FieldType.M2M.value:
            continue
        target = info.relation.target if info is not None and info.relation is not None else None
        if isinstance(value, dict) and ("old" in value or "new" in value):
            found.append((target, _items(value.get("old")) + _items(value.get("new"))))
        else:
            found.append((target, _items(value)))
    if change.op == "delete" and isinstance(change.changes, dict):
        for entry in change.changes.get("linked_from") or []:
            if isinstance(entry, dict) and isinstance(entry.get("model"), str):
                found.append((entry["model"], _items(entry.get("rows"))))
    return found


class LinkNames:
    def __init__(self, request: Request) -> None:
        self.request = request
        self.shown_keys: dict[str, set[str] | None] = {}

    async def prepare(self, changes: list[tuple[ChangeRecord, Mapping[str, FieldInfo]]]) -> None:
        wanted: dict[str, set[str]] = {}
        for change, fields in changes:
            for target, items in _link_targets(change, fields):
                if target is not None:
                    wanted.setdefault(target, set()).update(safe_text(item["pk"]) for item in items)
        for target, texts in wanted.items():
            if target in self.shown_keys:
                continue
            self.shown_keys[target] = await self._allowed(target, texts)

    async def _allowed(self, target: str, texts: set[str]) -> set[str] | None:
        admin = viewable(self.request, target)
        if admin is None:
            return set()
        if not object_dependent(admin):
            return None
        keys = []
        for text in texts:
            try:
                keys.append(parse_key(self.request, admin, text))
            except ValueError:
                continue
        allowed: set[str] = set()
        adapter = ctx_of(self.request).adapter
        for start in range(0, len(keys), BATCH):
            try:
                rows = await scoped_rows(admin, adapter, keys[start : start + BATCH], self.request)
            except BadRequest:
                continue
            for row in rows:
                if admin.options.has_view_permission(self.request, row):
                    allowed.add(safe_text(adapter.pk_of(row)))
        return allowed

    def shown(self, target: str | None, text: str) -> bool:
        if target is None or target not in self.shown_keys:
            return False
        allowed = self.shown_keys[target]
        return allowed is None or text in allowed

    def redact(self, change: ChangeRecord, fields: Mapping[str, FieldInfo]) -> ChangeRecord:
        copied = replace(
            change,
            changes=copy_tree(change.changes),
            snapshot=copy_tree(change.snapshot),
            field_labels=copy_tree(change.field_labels),
        )
        for target, items in _link_targets(copied, fields):
            for item in items:
                if not self.shown(target, safe_text(item["pk"])):
                    item["repr"] = None
        return copied

    def source_label(self, model_key: str, field_name: str) -> str:
        admin = viewable(self.request, model_key)
        if admin is None:
            return f"Linked from {printable_line(model_key)} ({printable_line(field_name)})"
        label = next((info.label for info in admin.fields if info.name == field_name), printable_line(field_name))
        return f"Linked from {admin.label_plural} ({label})"
