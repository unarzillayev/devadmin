import re
from collections.abc import Callable
from dataclasses import dataclass, field, replace
from datetime import tzinfo
from typing import Any

from starlette.requests import Request

from devadmin.adapters.base import FieldInfo, FieldType, Filter, Query, RejectedValue
from devadmin.core.binding import BoundAdmin
from devadmin.core.forms import (
    FormField,
    field_zones,
    form_fields,
    initial_values,
    parse_form,
    resolve_fk_values,
    untouched,
)
from devadmin.core.inlines import BoundInline
from devadmin.core.links import Claim
from devadmin.history.encoding import safe_text
from devadmin.web.deps import ctx_of, url
from devadmin.web.links import BATCH, LazySchema

KEY = "_pk"
MARKER = "_row"
DELETE = "_delete"
TOTAL = "total"
PLACEHOLDER = "__index__"
NO_ROOM = "Too many inputs in this form to edit these rows here; edit them on their own pages."
STALE = "These rows can no longer be edited here, so nothing was saved."
UNREADABLE = "The rows of this section could not be read, so nothing was saved."
LOAD_FAILED = "These rows could not be loaded."
TWICE = "A row was sent twice, so nothing was saved."


@dataclass
class Row:
    index: int | None
    obj: Any | None
    pk: Any | None
    fields: list[FormField]
    initial: dict[str, str]
    zones: dict[str, tzinfo]
    values: dict[str, str]
    raw: dict[str, Any] = field(default_factory=dict)
    errors: dict[str, str] = field(default_factory=dict)
    error: str = ""
    error_link: str | None = None
    editable: bool = False
    deletable: bool = False
    delete: bool = False
    link: str | None = None
    data: dict[str, Any] = field(default_factory=dict)
    touched: bool = False
    outcome: str = "deleted"

    @property
    def in_form(self) -> bool:
        return self.obj is None or self.editable or self.deletable

    @property
    def inputs(self) -> int:
        count = sum(1 for form_field in self.fields if not form_field.readonly)
        if self.obj is None:
            return count + 1
        return count * self.editable + 2 + self.deletable


@dataclass
class InlineState:
    bound: BoundInline
    child: BoundAdmin
    parent_value: Any
    rows: list[Row]
    blank: Row
    count: int
    hidden: int = 0
    over: bool = False
    failed: bool = False
    unset: str = ""
    editable: bool = False
    can_add: bool = False
    extra: int = 0
    capacity: int = 0
    new_rows: list[Row] = field(default_factory=list)
    submitted: bool = False
    note: str = ""
    error: str = ""
    errors: list[str] = field(default_factory=list)
    claim: Claim | None = None

    @property
    def singular(self) -> str:
        return self.child.label

    @property
    def free(self) -> int:
        return max(self.bound.max_num - self.count, 0)

    @property
    def touched_rows(self) -> list[Row]:
        return [row for row in self.new_rows if row.touched]

    @property
    def deletes(self) -> list[Row]:
        return [row for row in self.rows if row.delete]

    @property
    def updates(self) -> list[Row]:
        return [row for row in self.rows if not row.delete and row.data]

    @property
    def changed(self) -> bool:
        return bool(self.deletes or self.updates or self.touched_rows)

    @property
    def has_errors(self) -> bool:
        if self.error or self.errors:
            return True
        return any(row.errors or row.error for row in [*self.rows, *self.touched_rows])


def row_fields(bound: BoundInline, child: BoundAdmin, *, is_new: bool, view_only: bool) -> list[FormField]:
    view = replace(child, form_fields=list(bound.fields), readonly_fields=set(bound.readonly))
    return form_fields(view, child.sensitive, is_new=is_new, view_only=view_only)


def _defaults(fields: list[FormField], zone: tzinfo) -> dict[str, str]:
    values = initial_values(fields, {}, zone)
    for form_field in fields:
        name = form_field.info.name
        options = form_field.options
        if form_field.widget == "select" and options and values[name] not in {value for value, _ in options}:
            values[name] = options[0][0]
    return values


def _target(admin: BoundAdmin, bound: BoundInline) -> FieldInfo:
    return next(info for info in admin.fields if info.name == bound.fk.relation.target_pk)


def parent_value(request: Request, admin: BoundAdmin, bound: BoundInline, obj: Any) -> Any:
    return ctx_of(request).adapter.to_dict(obj).get(_target(admin, bound).column)


def unset_text(admin: BoundAdmin, bound: BoundInline, child: BoundAdmin, saving: bool) -> str:
    subject = f"{_target(admin, bound).label} of this {admin.label.lower()} is empty"
    plural = child.label_plural.lower()
    return f"{subject}, so its {plural} cannot be saved." if saving else f"{subject}, so it has no {plural} here."


async def _children(
    request: Request, admin: BoundAdmin, bound: BoundInline, child: BoundAdmin, obj: Any, value: Any
) -> list[Any] | None:
    adapter = ctx_of(request).adapter
    filters = [*child.options.get_queryset_filters(request), Filter(bound.fk.name, "eq", value)]
    query = Query(filters=filters, search=[], ordering=bound.ordering, joins=[])
    try:
        rows = await adapter.query(child.info.model, query, 0, bound.max_num + 2)
    except RejectedValue:
        return None
    if child.info.key == admin.info.key:
        own = safe_text(adapter.pk_of(obj))
        rows = [row for row in rows if safe_text(adapter.pk_of(row)) != own]
    return rows


async def current_children(request: Request, state: InlineState, pks: list[Any]) -> dict[str, Any]:
    if not pks:
        return {}
    adapter = ctx_of(request).adapter
    child = state.child
    filters = [
        *child.options.get_queryset_filters(request),
        Filter(state.bound.fk.name, "eq", state.parent_value),
        Filter(child.pk.name, "in", list(pks)),
    ]
    try:
        rows = await adapter.query(child.info.model, Query(filters, [], [], []), 0, len(pks))
    except RejectedValue:
        return {}
    return {safe_text(adapter.pk_of(row)): row for row in rows}


async def load_inlines(request: Request, admin: BoundAdmin, obj: Any | None, view_only: bool) -> list[InlineState]:
    states = []
    for bound in admin.inlines:
        state = await _load(request, admin, bound, obj, view_only)
        if state is not None:
            states.append(state)
    return states


async def _load(
    request: Request, admin: BoundAdmin, bound: BoundInline, obj: Any | None, view_only: bool
) -> InlineState | None:
    ctx = ctx_of(request)
    try:
        child = ctx.site.get(bound.model)
    except KeyError:
        return None
    options = child.options
    if not options.has_view_permission(request):
        return None
    zone = ctx.site.zone
    adapter = ctx.adapter
    new_fields = row_fields(bound, child, is_new=True, view_only=False)
    defaults = _defaults(new_fields, zone)
    blank = Row(None, None, None, new_fields, defaults, field_zones(new_fields, {}, zone), dict(defaults))
    value = None
    objs: list[Any] = []
    failed = False
    unset = ""
    if obj is not None:
        value = parent_value(request, admin, bound, obj)
        if value is None:
            unset = unset_text(admin, bound, child, saving=False)
        else:
            found = await _children(request, admin, bound, child, obj, value)
            failed = found is None
            objs = found or []
    over = len(objs) > bound.max_num
    objs = objs[: bound.max_num]
    writable = not view_only and not child.read_only and not over and not failed and not unset
    state = InlineState(bound, child, value, [], blank, len(objs), over=over, failed=failed, unset=unset)
    for child_obj in objs:
        if not (options.has_change_permission(request, child_obj) or options.has_view_permission(request, child_obj)):
            state.hidden += 1
            continue
        change = writable and options.has_change_permission(request, child_obj)
        delete = writable and bound.can_delete and options.has_delete_permission(request, child_obj)
        fields = row_fields(bound, child, is_new=False, view_only=not change)
        raw = adapter.to_dict(child_obj)
        initial = initial_values(fields, raw, zone)
        pk = adapter.pk_of(child_obj)
        state.rows.append(
            Row(
                None,
                child_obj,
                pk,
                fields,
                initial,
                field_zones(fields, raw, zone),
                dict(initial),
                raw=raw,
                editable=change,
                deletable=delete,
                link=url(request, "m", child.info.key, pk, ""),
            )
        )
    width = blank.inputs
    state.can_add = writable and width > 1 and state.free > 0 and options.has_add_permission(request)
    state.extra = min(bound.extra, state.free) if state.can_add else 0
    state.editable = state.can_add or any(row.in_form for row in state.rows)
    if state.editable:
        need = 1 + sum(row.inputs for row in state.rows if row.in_form) + state.extra * width
        limit = state.free - state.extra if state.can_add else 0
        state.claim = Claim(need, max(width, 1), limit, shares=limit > 0)
    state.note = _note(state)
    return state


def settle(states: list[InlineState]) -> None:
    for state in states:
        claim = state.claim
        if claim is None:
            continue
        if claim.fits:
            state.capacity = state.extra + claim.room
            continue
        state.editable = False
        state.can_add = False
        state.extra = 0
        state.capacity = 0
        for row in state.rows:
            if row.in_form:
                row.editable = row.deletable = False
                row.fields = [replace(form_field, readonly=True) for form_field in row.fields]
        state.note = " ".join(part for part in (state.note, NO_ROOM) if part)


def _plural(count: int, state: InlineState) -> str:
    return f"1 {state.child.label.lower()}" if count == 1 else f"{count} {state.child.label_plural.lower()}"


def _note(state: InlineState) -> str:
    parts = [state.unset] if state.unset else []
    bound = state.bound
    if state.failed:
        parts.append(LOAD_FAILED)
    if state.over:
        parts.append(
            f"There are more than {_plural(bound.max_num, state)}, so the first {bound.max_num} are shown"
            " and none can be changed here."
        )
    if state.hidden:
        verb = "is" if state.hidden == 1 else "are"
        parts.append(f"{_plural(state.hidden, state)} you may not open {verb} not shown.")
    return " ".join(parts)


def list_link(request: Request, state: InlineState) -> str | None:
    if not state.over or state.parent_value is None:
        return None
    child = state.child
    target = child.filters.get(state.bound.fk.name)
    if isinstance(target, FieldInfo) and target.name == state.bound.fk.name and state.bound.fk.name in child.filter_targets:
        return url(request, "m", child.info.key, "", **{state.bound.fk.name: safe_text(state.parent_value)})
    return url(request, "m", child.info.key, "")


def _sub(form: Any, prefix: str, fields: list[FormField]) -> dict[str, Any]:
    return {form_field.info.name: form.get(prefix + form_field.info.name) for form_field in fields}


def read_inline(request: Request, state: InlineState, form: Any, convert: Callable[[FieldInfo, str], Any]) -> None:
    prefix = state.bound.prefix
    raw_total = form.get(f"{prefix}-{TOTAL}")
    if raw_total is None:
        return
    state.submitted = True
    if not state.editable:
        state.error = STALE
        return
    if not (isinstance(raw_total, str) and raw_total.isascii() and raw_total.isdigit()):
        state.error = UNREADABLE
        return
    total = int(raw_total)
    if total > state.bound.max_num:
        state.error = UNREADABLE
        return
    zone = ctx_of(request).site.zone
    by_key = {safe_text(row.pk): row for row in state.rows if row.in_form}
    seen: set[str] = set()
    blank = state.blank
    pattern = re.compile(re.escape(prefix) + r"-([0-9]+)-(?:" + MARKER + "|" + KEY + ")$")
    present = {int(match[1]) for name in form.keys() if (match := pattern.match(name))}
    for index in range(total):
        if index not in present:
            continue
        row_prefix = f"{prefix}-{index}-"
        key = form.get(row_prefix + KEY)
        if key is not None and not isinstance(key, str):
            state.error = UNREADABLE
            continue
        if key:
            row = by_key.get(key)
            if row is None:
                shown = key[:50] + ("…" if len(key) > 50 else "")
                state.errors.append(
                    f"The {state.child.label.lower()} #{shown} no longer belongs here: it was deleted or moved"
                    " since the page was loaded, so nothing was saved."
                )
                continue
            if key in seen:
                state.error = TWICE
                continue
            seen.add(key)
            if row.deletable and form.get(row_prefix + DELETE):
                row.delete = True
            if row.editable:
                result = parse_form(row.fields, _sub(form, row_prefix, row.fields), row.initial, zone, row.zones)
                resolve_fk_values(row.fields, result, convert)
                row.values = {**row.initial, **result.raw}
                if not row.delete:
                    row.errors = result.errors
                    row.data = result.data
            continue
        if not state.can_add:
            continue
        submitted = _sub(form, row_prefix, blank.fields)
        result = parse_form(blank.fields, submitted, None, zone, blank.zones)
        resolve_fk_values(blank.fields, result, convert)
        row = Row(None, None, None, blank.fields, blank.initial, blank.zones, {**blank.initial, **result.raw})
        if not untouched(blank.fields, submitted, blank.initial, zone, blank.zones):
            row.touched = True
            row.errors = result.errors
            row.data = result.data
        state.new_rows.append(row)
    if len(state.touched_rows) > state.free:
        state.error = (
            f"At most {state.bound.max_num} {state.child.label_plural.lower()} can be here;"
            f" this form adds {len(state.touched_rows)} to {state.count}, so nothing was saved."
        )


def number_rows(state: InlineState) -> None:
    index = 0
    for row in state.rows:
        row.index = None
        if row.in_form and state.editable:
            row.index = index
            index += 1
    if state.can_add and (not state.submitted or state.error):
        blank = state.blank
        missing = state.extra - sum(1 for row in state.new_rows if not row.touched)
        missing = min(missing, max(state.capacity, state.extra) - len(state.new_rows))
        state.new_rows += [
            Row(None, None, None, blank.fields, blank.initial, blank.zones, dict(blank.initial))
            for _ in range(max(missing, 0))
        ]
    if not state.editable:
        state.new_rows = []
    for row in state.new_rows:
        row.index = index
        index += 1


async def key_names(request: Request, state: InlineState) -> list[dict[str, str]]:
    names: list[dict[str, str]] = [{} for _ in state.rows]
    keys = [
        form_field.info
        for form_field in state.blank.fields
        if form_field.info.type is FieldType.FK and form_field.info.relation is not None
    ]
    if not keys or not state.rows:
        return names
    adapter = ctx_of(request).adapter
    schema = LazySchema(adapter)
    for info in keys:
        relation = info.relation
        try:
            model = schema.model(relation.target)
            column = schema[relation.target][relation.target_pk].column
        except KeyError:
            continue
        values = list(dict.fromkeys(row.raw.get(info.column) for row in state.rows if row.raw.get(info.column) is not None))
        found: dict[Any, str] = {}
        for start in range(0, len(values), BATCH):
            chunk = values[start : start + BATCH]
            query = Query(filters=[Filter(relation.target_pk, "in", chunk)], search=[], ordering=[], joins=[])
            try:
                rows = await adapter.query(model, query, 0, len(chunk))
            except RejectedValue:
                continue
            for target in rows:
                found[adapter.to_dict(target).get(column)] = adapter.repr_of(target)
        for position, row in enumerate(state.rows):
            value = row.raw.get(info.column)
            if value is not None and value in found:
                names[position][info.name] = found[value]
    return names


_DELETE_VERBS = {
    "deleted": ("deleted", "deleted"),
    "changed": ("changed by its delete routine", "changed by their delete routine"),
    "unchanged": ("left unchanged by its delete routine", "left unchanged by their delete routine"),
}


def summary(states: list[InlineState]) -> str:
    parts = []
    for state in states:
        counts = [(len(state.touched_rows), "added"), (len(state.updates), "changed")]
        for outcome, (one, many) in _DELETE_VERBS.items():
            count = sum(1 for row in state.deletes if row.outcome == outcome)
            counts.append((count, one if count == 1 else many))
        for count, verb in counts:
            if count:
                parts.append(f"{_plural(count, state)} {verb}")
    if not parts:
        return ""
    return parts[0] if len(parts) == 1 else ", ".join(parts[:-1]) + " and " + parts[-1]
