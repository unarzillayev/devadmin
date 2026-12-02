import logging
from collections.abc import Awaitable, Callable
from dataclasses import dataclass, field
from datetime import datetime
from enum import Enum
from typing import Any

from starlette.exceptions import HTTPException
from starlette.requests import Request
from starlette.responses import RedirectResponse, Response

from devadmin.adapters.base import FieldInfo, FieldType, Filter, Query, RejectedValue
from devadmin.core.binding import BoundAdmin
from devadmin.core.forms import UNREADABLE, form_fields, same_value, stored_value
from devadmin.core.listing import scoped_rows
from devadmin.core.undo import InsertPlan, Pending, insert_order
from devadmin.history.diff import CHANGED
from devadmin.history.encoding import SENSITIVE, encode_value, safe_text
from devadmin.history.records import ChangeRecord, HistoryEntry
from devadmin.history.render import display_value, printable_line
from devadmin.web import views_form
from devadmin.web.deps import (
    Ctx,
    client_address,
    ctx_of,
    get_admin,
    get_object,
    parse_key,
    render,
    set_flash,
    short_repr,
    url,
)
from devadmin.web.views_delete import _Models
from devadmin.web.views_history import _object_dependent_view, _when, may_restore, own_save, single_change

logger = logging.getLogger("devadmin")

MAX_ACTION_DIGITS = 18
SENSITIVE_REASON = "Sensitive: its values are never stored."
READ_ONLY_REASON = "Read-only here: the change form does not write it."
REMOVED_REASON = "This field no longer exists."
UNCHANGED_REASON = "It already has this value."
WRITES = "Will be written."
MISSING_TARGET = "The row it refers to (#{key}) does not exist."
TAKEN = "Another row already has this value."
SAME_ACTION = " It was deleted by the same action: restore {subject} first."
MISSING_HIDDEN = "The row it refers to does not exist."
OWN_SAVE = "{plural} are saved by their own save_model, which cannot be given the key to restore."
NOT_IN_FORM = "The add form does not let you set this; it is restored as stored."
FLAG_KEPT_OFF = "Stored as yes, restored as no: the add form does not let you grant access."
NOTHING_TO_REVERT = "Nothing was reverted: no field of that change can be written back."
PUT_BACK = "Will be put back."
PUT_BACK_DIRECTLY = "Will be put back, although the form of that model does not let you edit this field."
GONE_SINCE = "Skipped: that row no longer exists."
SET_SINCE = "Skipped: it has been set again since."
_SKIPPED_KINDS = frozenset({FieldType.M2M})
_UNCHECKED_UNIQUE = frozenset({FieldType.JSON, FieldType.M2M, FieldType.UNSUPPORTED})


class _Refused(Exception):
    def __init__(self, message: str) -> None:
        super().__init__(message)
        self.message = message


def _action_id(raw: str) -> int:
    if not raw.isascii() or not raw.isdigit() or len(raw) > MAX_ACTION_DIGITS:
        raise HTTPException(404)
    return int(raw)


async def _entry_change(
    ctx: Ctx, key: str, object_pk: str, raw_action: str, op: str
) -> tuple[HistoryEntry, ChangeRecord]:
    entry = await ctx.adapter.history.action(_action_id(raw_action))
    change = single_change(entry, key, object_pk, op) if entry is not None else None
    if change is None:
        raise HTTPException(404)
    return entry, change


def _label_entry(change: ChangeRecord, name: str) -> dict:
    labels = change.field_labels if isinstance(change.field_labels, dict) else {}
    entry = labels.get(name)
    return entry if isinstance(entry, dict) else {}


def _stored_label(change: ChangeRecord, name: str, current: FieldInfo | None) -> str:
    label = _label_entry(change, name).get("label")
    if isinstance(label, str) and label:
        return printable_line(label)
    return current.label if current is not None else printable_line(safe_text(name))


def _stored_kind(change: ChangeRecord, name: str, current: FieldInfo | None) -> str | None:
    kind = _label_entry(change, name).get("type")
    if isinstance(kind, str):
        return kind
    return current.type.value if current is not None else None


def _marked_sensitive(change: ChangeRecord, name: str, stored: Any, info: FieldInfo | None) -> bool:
    if _label_entry(change, name).get("sensitive") is True or stored == CHANGED:
        return True
    return stored == SENSITIVE and (info is None or info.type is not FieldType.JSON)


def _entry_meta(entry: HistoryEntry, key: str, object_pk: str) -> dict:
    moment = entry.created_at
    at = moment.isoformat() if isinstance(moment, datetime) else None
    return {"action": entry.action_id, "model": key, "pk": object_pk, "at": at}


def _entry_when(request: Request, entry: HistoryEntry) -> str:
    return _when(entry.created_at, ctx_of(request).site.zone)[0]


def _plain(value: Any) -> Any:
    return value.value if isinstance(value, Enum) else value


def _converter(ctx: Ctx) -> Callable[[FieldInfo, str], Any]:
    return views_form._key_converter(ctx)


@dataclass
class _Row:
    change: ChangeRecord | None
    key: str
    pk: Any
    fields: list[FieldInfo]
    labels: dict[str, str] = field(default_factory=dict)
    data: dict[str, Any] = field(default_factory=dict)
    problems: list[str] = field(default_factory=list)
    values: list["ValueRow"] = field(default_factory=list)


async def _found(ctx: Ctx, models: _Models, key: str, name: str, values: list[Any]) -> list[tuple[Any, Any]] | None:
    if not values:
        return []
    try:
        model = models.info(key).model
    except KeyError:
        return []
    column = next((info.column for info in models.fields(key) if info.name == name), None)
    if column is None:
        return []
    query = Query(filters=[Filter(name, "in", list(values))], search=[], ordering=[], joins=[])
    try:
        rows = await ctx.adapter.query(model, query, 0, 2 * len(values))
    except RejectedValue:
        return None
    return [(_plain(ctx.adapter.to_dict(row).get(column)), ctx.adapter.pk_of(row)) for row in rows]


async def _lookups(
    ctx: Ctx, models: _Models, rows: list[_Row], satisfied: Callable[[int, FieldInfo], bool]
) -> dict[int, dict[str, str]]:
    found: dict[int, dict[str, str]] = {position: {} for position in range(len(rows))}
    targets: dict[tuple[str, str], dict[Any, list[tuple[int, str]]]] = {}
    unique: dict[tuple[str, str], dict[Any, list[tuple[int, str]]]] = {}
    for position, row in enumerate(rows):
        for info in row.fields:
            value = _plain(row.data.get(info.name))
            if value is None:
                continue
            if info.type is FieldType.FK and info.relation is not None and not satisfied(position, info):
                group = targets.setdefault((info.relation.target, info.relation.target_pk), {})
                group.setdefault(value, []).append((position, info.name))
            if info.unique and not info.pk and info.type not in _UNCHECKED_UNIQUE:
                unique.setdefault((row.key, info.name), {}).setdefault(value, []).append((position, info.name))
    for (target, target_pk), by_value in targets.items():
        pairs = await _found(ctx, models, target, target_pk, list(by_value))
        present = {value for value, _ in pairs or []}
        for value, users in by_value.items():
            if pairs is not None and value in present:
                continue
            for position, name in users:
                found[position][name] = MISSING_TARGET.format(key=printable_line(safe_text(value)))
    for (key, name), by_value in unique.items():
        pairs = await _found(ctx, models, key, name, list(by_value))
        holders: dict[Any, set[Any]] = {}
        for value, pk in pairs or []:
            holders.setdefault(value, set()).add(pk)
        for value, users in by_value.items():
            for position, field_name in users:
                if holders.get(value, set()) - {rows[position].pk}:
                    found[position][field_name] = TAKEN
    return found


@dataclass(frozen=True)
class RevertRow:
    label: str
    current: str
    target: str
    note: str
    hidden: bool
    removed: bool
    writes: bool
    error: bool


@dataclass
class _RevertPlan:
    rows: list[RevertRow]
    data: dict[str, Any]
    errors: dict[str, str]


def _stored_names(change: ChangeRecord, position: dict[str, int]) -> list[str]:
    stored = change.changes if isinstance(change.changes, dict) else {}
    names = [name for name in stored if isinstance(name, str)]
    present = sorted((name for name in names if name in position), key=position.__getitem__)
    return present + [name for name in names if name not in position]


async def _revert_plan(request: Request, admin: BoundAdmin, obj: Any, change: ChangeRecord) -> _RevertPlan:
    ctx = ctx_of(request)
    zone = ctx.site.zone
    models = _Models(ctx)
    current = {info.name: info for info in admin.fields if info.type not in _SKIPPED_KINDS}
    position = {info.name: index for index, info in enumerate(admin.fields)}
    writable = {
        field.info.name
        for field in form_fields(admin, admin.sensitive, is_new=False, view_only=False)
        if not field.readonly
    }
    stored = change.changes if isinstance(change.changes, dict) else {}
    names = _stored_names(change, position)
    raw = ctx.adapter.to_dict(obj)
    convert = _converter(ctx)
    reasons: dict[str, str] = {}
    errors: dict[str, str] = {}
    values: dict[str, Any] = {}
    for name in names:
        entry = stored[name]
        info = current.get(name)
        if name in admin.sensitive or _marked_sensitive(change, name, entry, info):
            reasons[name] = SENSITIVE_REASON
        elif info is None:
            reasons[name] = REMOVED_REASON
        elif name not in writable:
            reasons[name] = READ_ONLY_REASON
        elif not (isinstance(entry, dict) and "old" in entry):
            errors[name] = UNREADABLE
        else:
            try:
                value = stored_value(info, entry["old"], convert)
            except ValueError as exc:
                errors[name] = str(exc)
                continue
            if same_value(info, value, raw.get(info.column)):
                reasons[name] = UNCHANGED_REASON
            else:
                values[name] = value
    subject = _Row(None, admin.info.key, ctx.adapter.pk_of(obj), [current[name] for name in values], data=values)
    checked = await _lookups(ctx, models, [subject], lambda position, info: False)
    errors.update(checked[0])
    data = {name: value for name, value in values.items() if name not in errors}
    reprs = await ctx.adapter.fk_reprs(obj)
    rows = []
    for name in names:
        info = current.get(name)
        hidden = reasons.get(name) == SENSITIVE_REASON
        entry = stored[name]
        old = entry.get("old") if isinstance(entry, dict) else None
        if hidden or info is None:
            shown_now = ""
        else:
            visible = views_form._viewable_target(request, info) is not None
            fk_repr = reprs.get(name) if visible else None
            shown_now = display_value(encode_value(raw.get(info.column), info, fk_repr), info.type.value, zone)
        error = errors.get(name)
        rows.append(
            RevertRow(
                label=_stored_label(change, name, info),
                current=shown_now,
                target="" if hidden else display_value(old, _stored_kind(change, name, info), zone),
                note=error or reasons.get(name) or WRITES,
                hidden=hidden,
                removed=info is None,
                writes=error is None and name in data,
                error=error is not None,
            )
        )
    return _RevertPlan(rows, data, errors)


def _history_url(request: Request, key: str, pk: Any) -> str:
    return url(request, "m", key, pk, "history")


async def _revert_page(
    request: Request,
    admin: BoundAdmin,
    key: str,
    obj: Any,
    entry: HistoryEntry,
    plan: _RevertPlan,
    status_code: int = 200,
    form_error: str = "",
) -> Response:
    ctx = ctx_of(request)
    pk = ctx.adapter.pk_of(obj)
    writes = [row for row in plan.rows if row.writes]
    return render(
        request,
        "revert.html",
        status_code,
        admin=admin,
        key=key,
        object_repr=short_repr(ctx.adapter.repr_of(obj)),
        object_link=url(request, "m", key, pk, ""),
        history_link=_history_url(request, key, pk),
        when=_entry_when(request, entry),
        actor=printable_line(entry.actor_repr),
        action_id=entry.action_id,
        rows=plan.rows,
        has_errors=bool(plan.errors),
        can_submit=bool(writes) and not plan.errors,
        form_error=form_error,
        action=url(request, "m", key, pk, "history", entry.action_id, "revert"),
        zone=ctx.site.zone_name,
    )


async def revert_page(request: Request, key: str, raw_pk: str, raw_action: str) -> Response:
    ctx = ctx_of(request)
    admin = get_admin(request, key)
    obj = await get_object(request, admin, raw_pk)
    if not admin.options.has_change_permission(request, obj):
        raise HTTPException(404 if request.method == "GET" else 403)
    pk = ctx.adapter.pk_of(obj)
    entry, change = await _entry_change(ctx, key, str(pk), raw_action, "update")
    plan = await _revert_plan(request, admin, obj, change)
    if request.method == "GET":
        return await _revert_page(request, admin, key, obj, entry, plan)
    if plan.errors:
        return await _revert_page(request, admin, key, obj, entry, plan, 400)
    if not plan.data:
        return _redirect(request, _history_url(request, key, pk), NOTHING_TO_REVERT)
    meta = {"revert": _entry_meta(entry, key, str(pk))}
    try:
        saved = await views_form._write(request, admin, obj, plan.data, meta, "reverted")
    except views_form._Rejected as rejected:
        return await _revert_page(request, admin, key, obj, entry, plan, 400, rejected.message)
    return _redirect(request, _history_url(request, key, pk), saved.message)


def _redirect(request: Request, target: str, message: str) -> Response:
    response = RedirectResponse(target, status_code=303)
    set_flash(response, request, message)
    return response


@dataclass(frozen=True)
class ValueRow:
    label: str
    value: str
    note: str
    hidden: bool
    removed: bool


@dataclass(frozen=True)
class Section:
    title: str
    items: list[str]


@dataclass(frozen=True)
class GroupView:
    label: str
    texts: list[str]


@dataclass(frozen=True)
class ReferenceView:
    text: str
    note: str


@dataclass
class _Reference:
    change: ChangeRecord
    key: str
    pk: Any
    info: FieldInfo
    value: Any
    cleared: Any
    old: Any = None
    problem: str | None = None
    skip: str | None = None
    note: str = PUT_BACK
    left: bool = False


@dataclass
class _Checked:
    problems: list[str]
    plan: InsertPlan | None


@dataclass
class _Part:
    rows: list[_Row] = field(default_factory=list)
    references: list[_Reference] = field(default_factory=list)
    problems: list[str] = field(default_factory=list)

    @property
    def applicable(self) -> list[_Reference]:
        return [reference for reference in self.references if reference.skip is None]

    @property
    def present(self) -> bool:
        return bool(self.rows or self.applicable)


def _key_text(value: Any) -> str:
    if isinstance(value, dict) and "pk" in value:
        value = value["pk"]
    return safe_text(value)


def _cleared(value: Any) -> Any:
    if isinstance(value, dict) and "pk" in value:
        return value["pk"]
    return value


def _unstored(reason: str, info: FieldInfo) -> str:
    return f"{reason}; it gets its default." if info.has_default else f"{reason}; it is left empty."


def _reason(sensitive: bool, present: bool) -> str:
    if sensitive:
        return "Sensitive, so its value was not stored"
    if not present:
        return "Not in the stored row"
    return "This field type cannot be restored"


def _plural(count: int, one: str, many: str) -> str:
    return f"the {one}" if count == 1 else f"the {count} {many}"


def _references_text(count: int, which: str) -> str:
    return "put back " + _plural(
        count, f"reference to {which} that was cleared", f"references to {which} that were cleared"
    )


def _closure_text(part: _Part) -> str:
    pieces = []
    if part.rows:
        pieces.append(f"restore {_plural(len(part.rows), 'row removed with it', 'rows removed with it')}")
    if part.applicable:
        which = "it" if not part.rows else "them"
        pieces.append(_references_text(len(part.applicable), which))
    return "Also " + " and ".join(pieces)


def _others_text(part: _Part) -> str:
    pieces = []
    if part.rows:
        one = "other row that action deleted independently of this one"
        many = "other rows that action deleted independently of this one"
        pieces.append(f"restore {_plural(len(part.rows), one, many)}")
    if part.applicable:
        pieces.append(_references_text(len(part.applicable), "them"))
    return "Also " + " and ".join(pieces)


class _Restore:
    def __init__(
        self, request: Request, admin: BoundAdmin, key: str, pk: Any, entry: HistoryEntry, change: ChangeRecord
    ) -> None:
        self.request = request
        self.ctx = ctx_of(request)
        self.admin = admin
        self.key = key
        self.pk = pk
        self.entry = entry
        self.change = change
        self.models = _Models(self.ctx)
        self.zone = self.ctx.site.zone
        self.deletes = [
            change
            for change in entry.changes
            if change.op == "delete" and isinstance(change.model_key, str) and isinstance(change.object_pk, str)
        ]
        self.index = self._index()
        self.firsts: dict[str, str | None] = {}

    def _index(self) -> dict[tuple[str, str, str], int]:
        index: dict[tuple[str, str, str], int] = {}
        for position, change in enumerate(self.deletes):
            if isinstance(change.snapshot, dict):
                for name, value in change.snapshot.items():
                    index.setdefault((change.model_key, safe_text(name), _key_text(value)), position)
        return index

    def fields(self, key: str) -> list[FieldInfo]:
        try:
            return self.models.fields(key)
        except KeyError:
            return []

    def visible(self, key: str) -> BoundAdmin | None:
        target = self.models.admin(key)
        return target if target is not None and target.options.has_view_permission(self.request) else None

    def name(self, key: str) -> str:
        target = self.visible(key)
        return target.label_plural if target is not None else printable_line(key)

    def subject(self, change: ChangeRecord) -> str:
        key = printable_line(safe_text(change.object_pk))
        if self.visible(change.model_key) is None:
            return f"{printable_line(change.model_key)} #{key}"
        text = short_repr(printable_line(change.object_repr)) if change.object_repr else f"#{key}"
        return f"{self.name(change.model_key)} {text}"

    def text(self, change: ChangeRecord) -> str:
        key = printable_line(safe_text(change.object_pk))
        if self.visible(change.model_key) is None or not change.object_repr:
            return f"#{key}"
        return short_repr(printable_line(change.object_repr))

    def admin_problem(self, key: str) -> str | None:
        target = self.models.admin(key)
        if target is None:
            return f"{printable_line(key)} is not in the panel, so its rows cannot be restored here."
        options = target.options
        if not options.has_view_permission(self.request) or not options.has_add_permission(self.request):
            name = target.label_plural.lower() if self.visible(key) is not None else printable_line(key)
            return f"You are not allowed to add {name}."
        if _object_dependent_view(target):
            return f"{target.label_plural} limit their rows per user, so their deleted rows cannot be restored here."
        if own_save(target):
            return OWN_SAVE.format(plural=target.label_plural)
        return None

    def add_form(self, key: str) -> set[str]:
        target = self.models.admin(key)
        if target is None:
            return set()
        fields = form_fields(target, target.sensitive, is_new=True, view_only=False)
        return {field.info.name for field in fields if not field.readonly}

    def row(self, change: ChangeRecord, pk: Any) -> _Row:
        key = change.model_key
        fields = [info for info in self.fields(key) if info.type not in _SKIPPED_KINDS]
        row = _Row(change, key, pk, fields)
        config = self.ctx.config
        sensitive = self.ctx.site.sensitive_fields(key)
        editable = self.add_form(key)
        snapshot = change.snapshot if isinstance(change.snapshot, dict) else {}
        convert = _converter(self.ctx)
        visible = self.visible(key) is not None
        for info in fields:
            name = info.name
            label = _stored_label(change, name, info) if visible else printable_line(name)
            row.labels[name] = label
            present = name in snapshot
            stored = snapshot.get(name)
            hidden = name in sensitive or (present and _marked_sensitive(change, name, stored, info))
            if info.pk:
                row.data[name] = pk
                row.values.append(ValueRow(label, printable_line(safe_text(pk)), "The original key.", False, False))
                continue
            shown = "" if hidden or not present else display_value(stored, _stored_kind(change, name, info), self.zone)
            if present and not hidden and info.type is not FieldType.UNSUPPORTED:
                try:
                    value = stored_value(info, stored, convert)
                except ValueError as exc:
                    row.problems.append(f"{label}: {exc}")
                    row.values.append(ValueRow(label, shown, str(exc), False, False))
                    continue
                note = "" if name in editable else NOT_IN_FORM
                if key == config.user_model and name == config.access_flag and value is True and name not in editable:
                    value = False
                    note = FLAG_KEPT_OFF
                row.data[name] = value
                row.values.append(ValueRow(label, shown, note, False, False))
                continue
            reason = _reason(hidden, present)
            if info.nullable or info.has_default:
                row.values.append(ValueRow(label, shown, _unstored(reason, info), hidden, False))
                continue
            message = f"{reason}, and the field is required and has no default."
            row.problems.append(f"{label}: {message}")
            row.values.append(ValueRow(label, shown, message, hidden, False))
        known = {info.name for info in fields}
        for name, stored in snapshot.items():
            if not isinstance(name, str) or name in known:
                continue
            label = _stored_label(change, name, None) if visible else printable_line(name)
            hidden = _marked_sensitive(change, name, stored, None)
            shown = "" if hidden else display_value(stored, _stored_kind(change, name, None), self.zone)
            row.problems.append(f"{label}: {REMOVED_REASON}")
            row.values.append(ValueRow(label, shown, REMOVED_REASON, hidden, True))
        return row

    def parents(self, position: int) -> set[int]:
        change = self.deletes[position]
        snapshot = change.snapshot if isinstance(change.snapshot, dict) else {}
        found = set()
        for info in self.fields(change.model_key):
            stored = snapshot.get(info.name)
            if info.type is not FieldType.FK or info.relation is None:
                continue
            if not isinstance(stored, dict) or "pk" not in stored:
                continue
            parent = self.index.get((info.relation.target, info.relation.target_pk, _key_text(stored)))
            if parent is not None and parent != position:
                found.add(parent)
        return found

    def selected(self) -> set[int]:
        meta = self.entry.meta if isinstance(self.entry.meta, dict) else {}
        chosen = meta.get("selected")
        if not isinstance(chosen, dict) or not isinstance(chosen.get("pks"), list):
            return set()
        model = chosen.get("model")
        if not isinstance(model, str) or not all(isinstance(pk, str) for pk in chosen["pks"]):
            return set()
        keys = {(model, pk) for pk in chosen["pks"]}
        return {
            position
            for position, change in enumerate(self.deletes)
            if (change.model_key, change.object_pk) in keys
        }

    def closure(self) -> set[int]:
        start = next(position for position, change in enumerate(self.deletes) if change is self.change)
        members = {start}
        selected = self.selected() - members
        parents = {position: self.parents(position) for position in range(len(self.deletes))}
        grown = True
        while grown:
            grown = False
            for position in range(len(self.deletes)):
                if position not in members and position not in selected and parents[position] & members:
                    members.add(position)
                    grown = True
        return members

    def parts(self) -> tuple[_Part, _Part, list[ReferenceView]]:
        members = self.closure()
        closure, others = _Part(), _Part()
        checked: dict[str, str | None] = {}
        for position, change in enumerate(self.deletes):
            if change is self.change:
                continue
            part = closure if position in members else others
            key = change.model_key
            if key not in checked:
                checked[key] = self.admin_problem(key)
            if checked[key] is not None and checked[key] not in part.problems:
                part.problems.append(checked[key])
            try:
                pk = self.ctx.adapter.parse_pk(self.models.info(key).model, change.object_pk)
            except (KeyError, ValueError, TypeError):
                part.problems.append(f"{self.subject(change)}: its key cannot be read.")
                continue
            row = self.row(change, pk)
            part.problems.extend(f"{self.subject(change)}: {problem}" for problem in row.problems)
            part.rows.append(row)
        unstored: list[ReferenceView] = []
        deleted_models = {change.model_key for change in self.deletes}
        listed = {id(change) for change in self.deletes}
        for change in self.entry.changes:
            if change.op != "update" or not isinstance(change.model_key, str) or not isinstance(change.changes, dict):
                continue
            before = len(unstored)
            references = self.references(change, unstored, deleted_models)
            if references or len(unstored) > before:
                listed.add(id(change))
            for reference in references:
                relation = reference.info.relation
                target = self.index[(relation.target, relation.target_pk, _key_text(reference.old))]
                (closure if target in members else others).references.append(reference)
        self.untouched = sum(1 for change in self.entry.changes if id(change) not in listed)
        self.other_changes = sum(1 for change in self.entry.changes if change is not self.change)
        return closure, others, unstored

    def points_at_target(self, position: int) -> bool:
        start = next(index for index, change in enumerate(self.deletes) if change is self.change)
        seen = {position}
        pending = [position]
        while pending:
            for parent in self.parents(pending.pop()):
                if parent == start:
                    return True
                if parent not in seen:
                    seen.add(parent)
                    pending.append(parent)
        return False

    def references(
        self, change: ChangeRecord, unstored: list[ReferenceView], deleted_models: set[str]
    ) -> list[_Reference]:
        key = change.model_key
        try:
            fields = {info.name: info for info in self.models.fields(key)}
            pk = self.ctx.adapter.parse_pk(self.models.info(key).model, change.object_pk)
        except (KeyError, ValueError, TypeError):
            return []
        sensitive = self.ctx.site.sensitive_fields(key)
        convert = _converter(self.ctx)
        found = []
        for name, entry in change.changes.items():
            info = fields.get(name)
            if info is None or info.type is not FieldType.FK or info.relation is None:
                continue
            if name in sensitive or _marked_sensitive(change, name, entry, info):
                if info.relation.target in deleted_models:
                    text = f"{self.subject(change)}: {self.field_label(change, info)}"
                    unstored.append(ReferenceView(text, "Not stored, so it cannot be put back."))
                continue
            old = entry.get("old") if isinstance(entry, dict) else None
            if not isinstance(old, dict) or "pk" not in old:
                continue
            if (info.relation.target, info.relation.target_pk, _key_text(old)) not in self.index:
                continue
            reference = _Reference(change, key, pk, info, None, _cleared(entry.get("new")), old)
            try:
                reference.value = stored_value(info, old, convert)
            except ValueError:
                reference.problem = UNREADABLE
            found.append(reference)
        return found

    def field_label(self, change: ChangeRecord, info: FieldInfo) -> str:
        return info.label if self.visible(change.model_key) is not None else printable_line(info.name)

    async def check_references(self, parts: list[_Part]) -> None:
        by_key: dict[str, list[tuple[_Part, _Reference]]] = {}
        for part in parts:
            for reference in part.references:
                by_key.setdefault(reference.key, []).append((part, reference))
        for key, group in by_key.items():
            pks = list(dict.fromkeys(reference.pk for _, reference in group))
            current = await self.models.fetch(key, pks)
            target = self.models.admin(key)
            reachable: set[Any] = set()
            writable: set[str] = set()
            if target is not None and not own_save(target) and target.options.has_view_permission(self.request):
                rows = await scoped_rows(target, self.ctx.adapter, [pk for pk in pks if pk in current], self.request)
                reachable = {self.ctx.adapter.pk_of(row) for row in rows}
                fields = form_fields(target, target.sensitive, is_new=False, view_only=False)
                writable = {field.info.name for field in fields if not field.readonly}
            for part, reference in group:
                obj = current.get(reference.pk)
                if obj is None:
                    reference.skip = GONE_SINCE
                    continue
                now = self.ctx.adapter.to_dict(obj).get(reference.info.column)
                if (now is None) != (reference.cleared is None) or safe_text(now) != safe_text(reference.cleared):
                    reference.skip = SET_SINCE
                    continue
                if reference.problem is None:
                    reference.problem = self.reference_problem(target, reference, obj, reachable)
                if reference.problem is not None:
                    reference.skip = f"Left cleared: {reference.problem}"
                    reference.left = True
                elif reference.info.name not in writable:
                    reference.note = PUT_BACK_DIRECTLY

    def reference_problem(
        self, target: BoundAdmin | None, reference: _Reference, obj: Any, reachable: set[Any]
    ) -> str | None:
        if target is None:
            return f"{printable_line(reference.key)} is not in the panel, so it cannot be changed here."
        if not target.options.has_view_permission(self.request):
            return "You are not allowed to change it."
        if own_save(target):
            return f"{self.name(reference.key)} are saved by their own save_model."
        if reference.pk not in reachable:
            return "It is outside the rows you can change."
        if not target.options.has_change_permission(self.request, obj):
            return "You are not allowed to change it."
        return None

    async def check(self, rows: list[_Row]) -> _Checked:
        index: dict[tuple[str, str, str], int] = {}
        for position, row in enumerate(rows):
            for name, value in row.data.items():
                if value is not None:
                    index.setdefault((row.key, name, safe_text(_plain(value))), position)
        found: dict[int, list[str]] = {position: list(row.problems) for position, row in enumerate(rows)}
        by_key: dict[str, list[int]] = {}
        for position, row in enumerate(rows):
            by_key.setdefault(row.key, []).append(position)
        for key, positions in by_key.items():
            pk_name = next(info.name for info in rows[positions[0]].fields if info.pk)
            pairs = await _found(self.ctx, self.models, key, pk_name, [rows[position].pk for position in positions])
            present = {pk for _, pk in pairs or []}
            for position in positions:
                if rows[position].pk in present:
                    text = printable_line(safe_text(rows[position].pk))
                    found[position].append(f"A row with the key {text} exists again.")
        needs: list[dict[str, int]] = []
        for row in rows:
            wanted = {}
            for info in row.fields:
                value = row.data.get(info.name)
                if info.type is FieldType.FK and info.relation is not None and value is not None:
                    target = index.get((info.relation.target, info.relation.target_pk, safe_text(_plain(value))))
                    if target is not None:
                        wanted[info.name] = target
            needs.append(wanted)
        checked = await _lookups(self.ctx, self.models, rows, lambda position, info: info.name in needs[position])
        for position, row in enumerate(rows):
            visible = self.visible(row.key) is not None
            for name, message in checked[position].items():
                hint = ""
                info = next(item for item in row.fields if item.name == name)
                if message != TAKEN and not visible:
                    message = MISSING_HIDDEN
                elif message != TAKEN and info.relation is not None:
                    target = (info.relation.target, info.relation.target_pk, safe_text(_plain(row.data[name])))
                    hint = self.first(self.index[target], row) if target in self.index else ""
                found[position].append(f"{row.labels.get(name, name)}: {message}{hint}")
        problems: list[str] = []
        for position, row in enumerate(rows):
            prefix = "" if row.change is self.change else f"{self.subject(row.change)}: "
            problems.extend(prefix + problem for problem in found[position])
        pendings = [
            Pending(needs[position], frozenset(info.name for info in row.fields if info.nullable))
            for position, row in enumerate(rows)
        ]
        plan = insert_order(pendings)
        if plan is None:
            problems.append("These rows refer to each other through required fields, so they cannot be inserted.")
        return _Checked(problems, plan)

    def first(self, position: int, row: _Row) -> str:
        change = self.deletes[position]
        target_admin = self.visible(change.model_key)
        if target_admin is None:
            subject = self.subject(change)
        else:
            subject = f"{target_admin.label.lower()} {self.text(change)}"
        if row.change is self.change and subject not in self.firsts and not self.points_at_target(position):
            target = self.models.admin(change.model_key)
            link = None
            if may_restore(self.request, target) and single_change(
                self.entry, change.model_key, change.object_pk, "delete"
            ) is change:
                parts = ("m", change.model_key, change.object_pk, "history", self.entry.action_id, "restore")
                link = url(self.request, *parts)
            self.firsts[subject] = link
        return SAME_ACTION.format(subject=subject)

    def has_links(self, rows: list[_Row]) -> bool:
        linked = self.models.with_links()
        return any(row.key in linked for row in rows)

    async def apply(self, rows: list[_Row], plan: InsertPlan, references: list[_Reference]) -> list[_Reference]:
        adapter = self.ctx.adapter
        history = self.ctx.history
        for position in plan.order:
            row = rows[position]
            deferred = plan.deferred.get(position, [])
            data = {name: None if name in deferred else value for name, value in row.data.items()}
            await self.write(adapter.restore(self.models.info(row.key).model, data))
        for position, names in plan.deferred.items():
            row = rows[position]
            obj = await adapter.get(self.models.info(row.key).model, row.pk)
            await self.write(adapter.update(obj, {name: row.data[name] for name in names}))
        changed = []
        late = []
        for reference in references:
            model = self.models.info(reference.key).model
            obj = await adapter.get(model, reference.pk)
            if obj is None:
                late.append(reference)
                continue
            before = history.snapshot(obj)
            written = await self.write(
                adapter.set_if(model, reference.pk, reference.info.name, reference.cleared, reference.value)
            )
            if written:
                changed.append((reference, before))
            else:
                late.append(reference)
        meta = {"restore": _entry_meta(self.entry, self.key, str(self.pk))}
        async with history.action(
            actor=self.ctx.actor,
            summary="",
            kind="create",
            source="panel",
            ip=client_address(self.request),
            meta=meta,
        ) as act:
            for position in plan.order:
                row = rows[position]
                await act.record_create(await adapter.get(self.models.info(row.key).model, row.pk))
            for reference, before in changed:
                obj = await adapter.get(self.models.info(reference.key).model, reference.pk)
                await act.record_update(obj, before=before)
        return late

    async def write(self, pending: Awaitable[Any]) -> Any:
        adapter = self.ctx.adapter
        try:
            return await pending
        except adapter.write_errors as exc:
            message = adapter.rejection_message(exc)
            logger.warning("the database rejected a restore of %s: %s", self.key, message)
            raise _Refused(f"The database rejected this restore: {message}") from None


def _groups(restore: _Restore, rows: list[_Row]) -> list[GroupView]:
    grouped: dict[str, list[str]] = {}
    for row in rows:
        grouped.setdefault(row.key, []).append(restore.text(row.change))
    return [GroupView(f"{restore.name(key)} ({len(texts)})", texts) for key, texts in grouped.items()]


def _skipped(*parts: _Part) -> list[_Reference]:
    return [reference for part in parts for reference in part.references if reference.skip is not None]


def _reference_views(restore: _Restore, references: list[_Reference]) -> list[ReferenceView]:
    views = []
    for reference in references:
        text = f"{restore.subject(reference.change)}: {restore.field_label(reference.change, reference.info)}"
        views.append(ReferenceView(text, reference.skip or reference.problem or reference.note))
    return views


def _new(items: list[str], shown: set[str]) -> list[str]:
    fresh = [item for item in dict.fromkeys(items) if item not in shown]
    shown.update(fresh)
    return fresh


async def restore_page(request: Request, key: str, raw_pk: str, raw_action: str) -> Response:
    ctx = ctx_of(request)
    admin = get_admin(request, key)
    if _object_dependent_view(admin) or own_save(admin):
        raise HTTPException(404)
    if not may_restore(request, admin):
        raise HTTPException(404 if request.method == "GET" else 403)
    try:
        pk = parse_key(request, admin, raw_pk)
    except ValueError:
        raise HTTPException(404) from None
    entry, change = await _entry_change(ctx, key, str(pk), raw_action, "delete")
    existing = await ctx.adapter.get(admin.info.model, pk)
    if existing is not None:
        return _exists_again(request, admin, key, pk, existing)
    restore = _Restore(request, admin, key, pk, entry, change)
    target = restore.row(change, pk)
    closure, others, unstored = restore.parts()
    await restore.check_references([closure, others])
    alone = await restore.check([target])
    with_closure = await restore.check([target, *closure.rows]) if closure.present else alone
    closure_problems = [*with_closure.problems, *closure.problems] if closure.present else []
    everything_rows = [target, *closure.rows, *others.rows]
    everything = await restore.check(everything_rows) if others.present else with_closure
    everything_problems = [*everything.problems, *closure.problems, *others.problems] if others.present else []
    posted = request.method == "POST"
    default_closure = closure.present and (not closure_problems or bool(alone.problems))
    can_submit = not (closure_problems if default_closure else alone.problems)
    together = not can_submit and others.present and not everything_problems
    want_closure = closure.present and (ctx.form.get("_related") == "1" if posted else default_closure)
    want_others = others.present and posted and ctx.form.get("_others") == "1"
    sections: list[Section] = []
    if posted:
        rows = [target, *(closure.rows if want_closure else []), *(others.rows if want_others else [])]
        put_back = [*(closure.applicable if want_closure else []), *(others.applicable if want_others else [])]
        chosen = await restore.check(rows)
        problems = [
            *chosen.problems,
            *(closure.problems if want_closure else []),
            *(others.problems if want_others else []),
        ]
        if not problems and chosen.plan is not None:
            try:
                async with ctx.adapter.atomic():
                    late = await restore.apply(rows, chosen.plan, put_back)
            except _Refused as refused:
                problems = [refused.message]
            else:
                written = len(put_back) - len(late)
                chosen_parts = [part for part, wanted in ((closure, want_closure), (others, want_others)) if wanted]
                left = sum(1 for part in chosen_parts for reference in part.references if reference.left)
                message = _restored_message(admin, restore.text(change), len(rows) - 1, written, len(late), left)
                return _redirect(request, url(request, "m", key, pk, ""), message)
        sections.append(Section("Nothing was restored:", list(dict.fromkeys(problems))))
    else:
        shown: set[str] = set()
        alone_title = "This object cannot be restored"
        alone_title += " on its own:" if closure.present else ":"
        for title, items in (
            (alone_title, alone.problems),
            ("Restoring it with the rows removed with it is not possible:", closure_problems),
            ("Restoring the other rows of that action with it is not possible:", everything_problems),
        ):
            fresh = _new(items, shown)
            if fresh:
                sections.append(Section(title, fresh))
    return render(
        request,
        "restore.html",
        400 if posted else 200,
        firsts=[] if can_submit else list(restore.firsts.items()),
        together_text=_together_text(closure, others) if together else "",
        untouched_text=_untouched_text(restore.untouched),
        other_changes=restore.other_changes,
        show_closure=closure.present,
        show_others=others.present,
        admin=admin,
        key=key,
        object_text=restore.text(change),
        object_key=printable_line(str(pk)),
        history_link=_history_url(request, key, pk),
        when=_entry_when(request, entry),
        actor=printable_line(entry.actor_repr),
        action_id=entry.action_id,
        values=target.values,
        has_closure=closure.present,
        has_others=others.present,
        with_closure=want_closure,
        with_others=want_others,
        closure_text=_closure_text(closure) if closure.present else "",
        others_text=_others_text(others) if others.present else "",
        closure_groups=_groups(restore, closure.rows),
        other_groups=_groups(restore, others.rows),
        closure_references=_reference_views(restore, closure.applicable),
        other_references=_reference_views(restore, others.applicable),
        unstored_references=[*_reference_views(restore, _skipped(closure, others)), *unstored],
        sections=sections,
        can_submit=can_submit,
        links_note=restore.has_links(everything_rows),
        action=url(request, "m", key, pk, "history", entry.action_id, "restore"),
        zone=ctx.site.zone_name,
    )


def _together_text(closure: _Part, others: _Part) -> str:
    count = len(closure.rows) + len(others.rows)
    references = len(closure.applicable) + len(others.applicable)
    text = "Restore it together with " + _plural(count, "other row of that action", "other rows of that action")
    if references:
        text += " and put back " + _plural(references, "reference that was cleared", "references that were cleared")
    return text


def _untouched_text(count: int) -> str:
    if not count:
        return ""
    if count == 1:
        return "That action also made 1 other change, which a restore does not touch."
    return f"That action also made {count} other changes, which a restore does not touch."


def _exists_again(request: Request, admin: BoundAdmin, key: str, pk: Any, existing: Any) -> Response:
    ctx = ctx_of(request)
    text = short_repr(ctx.adapter.repr_of(existing))
    link = url(request, "m", key, pk, "")
    if request.method == "POST":
        return _redirect(request, link, f'{admin.label} "{text}" already exists, so nothing was restored.')
    return render(
        request,
        "error.html",
        404,
        title="Not Found",
        message="A row with this key exists again, so there is nothing to restore.",
        object_link=link,
        object_label=f"Open {admin.label.lower()} {text}",
    )


def _restored_message(
    admin: BoundAdmin, text: str, others: int, references: int, late: int, left: int = 0
) -> str:
    message = f'{admin.label} "{text}" was restored'
    tail = []
    if others:
        tail.append(f"with {'1 related row' if others == 1 else f'{others} related rows'}")
    if references:
        tail.append(f"{'1 reference' if references == 1 else f'{references} references'} put back")
    message += (", " + " and ".join(tail) if tail else "") + "."
    if left == 1:
        message += " 1 reference was left cleared."
    elif left:
        message += f" {left} references were left cleared."
    if late == 1:
        message += " 1 reference had been set again or removed meanwhile and was left as it is."
    elif late:
        message += f" {late} references had been set again or removed meanwhile and were left as they are."
    return message


ENTRY_VIEWS: dict[str, Callable[[Request, str, str, str], Awaitable[Response]]] = {
    "revert": revert_page,
    "restore": restore_page,
}
