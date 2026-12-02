import logging
from collections.abc import Awaitable, Callable
from dataclasses import dataclass, field, replace
from datetime import datetime
from typing import Any

from starlette.exceptions import HTTPException
from starlette.requests import Request
from starlette.responses import RedirectResponse, Response

from devadmin.adapters.base import FieldInfo, FieldType, Filter, Query, RejectedValue
from devadmin.core.binding import BoundAdmin
from devadmin.core.forms import (
    UNREADABLE,
    FormField,
    field_zones,
    form_fields,
    initial_values,
    parse_form,
    resolve_fk_values,
    stored_text,
    writable_field,
)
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
from devadmin.web.views_history import _object_dependent_view, _when

logger = logging.getLogger("devadmin")

MAX_ACTION_DIGITS = 18
SENSITIVE_REASON = "Sensitive: its values are never stored."
READ_ONLY_REASON = "Read-only here: the change form does not write it."
REMOVED_REASON = "This field no longer exists."
UNCHANGED_REASON = "It already has this value."
WRITES = "Will be written."
MISSING_TARGET = "The row it refers to (#{key}) does not exist."
TAKEN = "Another row already has this value."
OWN_SAVE = "{plural} are saved by their own save_model, which cannot be given the key to restore."
NOTHING_TO_REVERT = "Nothing was reverted: no field of that change can be written back."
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
    if entry is None:
        raise HTTPException(404)
    found = [
        change
        for change in entry.changes
        if change.model_key == key and change.object_pk == object_pk and change.op == op
    ]
    if len(found) != 1:
        raise HTTPException(404)
    return entry, found[0]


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


async def _existing(ctx: Ctx, models: _Models, key: str, name: str, values: list[Any]) -> set[Any] | None:
    if not values:
        return set()
    try:
        model = models.info(key).model
    except KeyError:
        return set()
    column = next((info.column for info in models.fields(key) if info.name == name), None)
    if column is None:
        return set()
    query = Query(filters=[Filter(name, "in", list(values))], search=[], ordering=[], joins=[])
    try:
        rows = await ctx.adapter.query(model, query, 0, len(values))
    except RejectedValue:
        return None
    return {ctx.adapter.to_dict(row).get(column) for row in rows}


async def _missing_targets(
    ctx: Ctx,
    models: _Models,
    fields: list[FieldInfo],
    data: dict[str, Any],
    satisfied: Callable[[FieldInfo, Any], bool],
) -> dict[str, str]:
    wanted: dict[tuple[str, str], dict[Any, list[str]]] = {}
    for info in fields:
        value = data.get(info.name)
        if info.type is not FieldType.FK or info.relation is None or value is None or satisfied(info, value):
            continue
        by_value = wanted.setdefault((info.relation.target, info.relation.target_pk), {})
        by_value.setdefault(value, []).append(info.name)
    errors = {}
    for (target, target_pk), by_value in wanted.items():
        found = await _existing(ctx, models, target, target_pk, list(by_value))
        for value, names in by_value.items():
            if found is not None and value in found:
                continue
            for name in names:
                errors[name] = MISSING_TARGET.format(key=printable_line(safe_text(value)))
    return errors


async def _taken(
    ctx: Ctx, models: _Models, key: str, fields: list[FieldInfo], data: dict[str, Any], own_pk: Any
) -> dict[str, str]:
    errors = {}
    model = models.info(key).model
    for info in fields:
        value = data.get(info.name)
        if not info.unique or info.pk or info.type in _UNCHECKED_UNIQUE or value is None:
            continue
        query = Query(filters=[Filter(info.name, "eq", value)], search=[], ordering=[], joins=[])
        try:
            rows = await ctx.adapter.query(model, query, 0, 2)
        except RejectedValue:
            continue
        if any(ctx.adapter.pk_of(row) != own_pk for row in rows):
            errors[info.name] = TAKEN
    return errors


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
        field.info.name: field
        for field in form_fields(admin, admin.sensitive, is_new=False, view_only=False)
        if not field.readonly
    }
    stored = change.changes if isinstance(change.changes, dict) else {}
    names = _stored_names(change, position)
    reasons: dict[str, str] = {}
    errors: dict[str, str] = {}
    texts: dict[str, str] = {}
    candidates: list[FormField] = []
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
                texts[name] = stored_text(info, entry["old"])
            except ValueError as exc:
                errors[name] = str(exc)
                continue
            candidates.append(writable[name])
    raw = ctx.adapter.to_dict(obj)
    initial = initial_values(candidates, raw, zone)
    result = parse_form(candidates, texts, initial, zone, field_zones(candidates, raw, zone))
    resolve_fk_values(candidates, result, views_form._key_converter(ctx))
    errors.update(result.errors)
    for field in candidates:
        if field.info.name not in result.data and field.info.name not in errors:
            reasons[field.info.name] = UNCHANGED_REASON
    fields = [field.info for field in candidates]
    errors.update(await _missing_targets(ctx, models, fields, result.data, lambda info, value: False))
    errors.update(await _taken(ctx, models, admin.info.key, fields, result.data, ctx.adapter.pk_of(obj)))
    data = {name: value for name, value in result.data.items() if name not in errors}
    reprs = await ctx.adapter.fk_reprs(obj)
    rows = []
    for name in names:
        info = current.get(name)
        hidden = reasons.get(name) == SENSITIVE_REASON
        entry = stored[name]
        old = entry.get("old") if isinstance(entry, dict) else None
        kind = _stored_kind(change, name, info)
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
                target="" if hidden else display_value(old, kind, zone),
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
class _Row:
    change: ChangeRecord
    key: str
    pk: Any
    fields: list[FieldInfo]
    labels: dict[str, str] = field(default_factory=dict)
    data: dict[str, Any] = field(default_factory=dict)
    problems: list[str] = field(default_factory=list)
    values: list[ValueRow] = field(default_factory=list)
    asked: list[FormField] = field(default_factory=list)


@dataclass
class _Reference:
    change: ChangeRecord
    key: str
    pk: Any
    info: FieldInfo
    value: Any
    cleared: Any
    problem: str | None = None
    skip: str | None = None


@dataclass
class _Checked:
    problems: list[str]
    plan: InsertPlan | None


def _change_text(change: ChangeRecord) -> str:
    if change.object_repr:
        return short_repr(printable_line(change.object_repr))
    return f"#{printable_line(safe_text(change.object_pk))}"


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


def _counted(count: int, one: str, many: str) -> str:
    return f"the {one}" if count == 1 else f"the {count} {many}"


def _related_text(rows: int, references: int) -> str:
    parts = []
    if rows:
        parts.append(f"restore {_counted(rows, 'row removed with it', 'rows removed with it')}")
    if references:
        cleared = "reference that was cleared" if references == 1 else "references that were cleared"
        parts.append(f"put back {_counted(references, cleared, cleared)}")
    return "Also " + " and ".join(parts)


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
        self.deleted = self._deleted()

    def _deleted(self) -> set[tuple[str, str, str]]:
        found = set()
        for change in self.entry.changes:
            if change.op == "delete" and isinstance(change.model_key, str) and isinstance(change.snapshot, dict):
                for name, value in change.snapshot.items():
                    found.add((change.model_key, safe_text(name), _key_text(value)))
        return found

    def plural(self, key: str) -> str:
        try:
            return self.models.plural(key)
        except KeyError:
            return key

    def subject(self, change: ChangeRecord) -> str:
        return f"{self.plural(change.model_key)} {_change_text(change)}"

    def admin_problem(self, key: str) -> str | None:
        target = self.models.admin(key)
        if target is None:
            return f"{key} is not in the panel, so its rows cannot be restored here."
        options = target.options
        plural = target.label_plural
        if not options.has_view_permission(self.request) or not options.has_add_permission(self.request):
            return f"You are not allowed to add {plural.lower()}."
        if _object_dependent_view(target):
            return f"{plural} limit their rows per user, so their deleted rows cannot be restored here."
        if views_form._overridden(target):
            return OWN_SAVE.format(plural=plural)
        return None

    def row(self, change: ChangeRecord, pk: Any, asking: bool) -> _Row:
        key = change.model_key
        fields = [info for info in self.models.fields(key) if info.type not in _SKIPPED_KINDS]
        row = _Row(change, key, pk, fields)
        sensitive = self.ctx.site.sensitive_fields(key)
        snapshot = change.snapshot if isinstance(change.snapshot, dict) else {}
        parsed: list[FormField] = []
        texts: dict[str, str] = {}
        for info in fields:
            name = info.name
            label = _stored_label(change, name, info)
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
                    texts[name] = stored_text(info, stored)
                except ValueError as exc:
                    row.problems.append(f"{label}: {exc}")
                    row.values.append(ValueRow(label, shown, str(exc), False, False))
                    continue
                parsed.append(writable_field(info))
                row.values.append(ValueRow(label, shown, "", False, False))
                continue
            reason = _reason(hidden, present)
            if info.nullable or info.has_default:
                row.values.append(ValueRow(label, shown, _unstored(reason, info), hidden, False))
            elif asking and info.type is not FieldType.UNSUPPORTED:
                row.asked.append(writable_field(info, is_new=True))
                row.values.append(ValueRow(label, shown, f"{reason}; enter a value below.", hidden, False))
            else:
                message = f"{reason}, and the field is required."
                row.problems.append(f"{label}: {message}")
                row.values.append(ValueRow(label, shown, message, hidden, False))
        known = {info.name for info in fields}
        for name, stored in snapshot.items():
            if not isinstance(name, str) or name in known:
                continue
            label = _stored_label(change, name, None)
            hidden = _marked_sensitive(change, name, stored, None)
            shown = "" if hidden else display_value(stored, _stored_kind(change, name, None), self.zone)
            row.problems.append(f"{label}: {REMOVED_REASON}")
            row.values.append(ValueRow(label, shown, REMOVED_REASON, hidden, True))
        result = parse_form(parsed, texts, None, self.zone)
        resolve_fk_values(parsed, result, views_form._key_converter(self.ctx))
        row.problems.extend(f"{row.labels.get(name, name)}: {message}" for name, message in result.errors.items())
        row.data.update(result.data)
        return row

    def related(self) -> tuple[list[_Row], list[_Reference], list[str]]:
        problems: list[str] = []
        rows: list[_Row] = []
        checked: dict[str, str | None] = {}
        for change in self.entry.changes:
            if change.op != "delete" or change is self.change or not isinstance(change.model_key, str):
                continue
            key = change.model_key
            if key not in checked:
                checked[key] = self.admin_problem(key)
                if checked[key] is not None:
                    problems.append(checked[key])
            try:
                pk = self.ctx.adapter.parse_pk(self.models.info(key).model, change.object_pk)
            except (KeyError, ValueError, TypeError):
                problems.append(f"{self.subject(change)}: its key cannot be read.")
                continue
            row = self.row(change, pk, asking=False)
            problems.extend(f"{self.subject(change)}: {problem}" for problem in row.problems)
            rows.append(row)
        references = []
        for change in self.entry.changes:
            if change.op == "update" and isinstance(change.model_key, str) and isinstance(change.changes, dict):
                references.extend(self.references(change))
        return rows, references, problems

    def references(self, change: ChangeRecord) -> list[_Reference]:
        key = change.model_key
        try:
            fields = {info.name: info for info in self.models.fields(key)}
            pk = self.ctx.adapter.parse_pk(self.models.info(key).model, change.object_pk)
        except (KeyError, ValueError, TypeError):
            return []
        found = []
        for name, entry in change.changes.items():
            info = fields.get(name)
            if info is None or info.type is not FieldType.FK or info.relation is None:
                continue
            old = entry.get("old") if isinstance(entry, dict) else None
            if not isinstance(old, dict) or "pk" not in old:
                continue
            if (info.relation.target, info.relation.target_pk, _key_text(old)) not in self.deleted:
                continue
            reference = _Reference(change, key, pk, info, None, _cleared(entry.get("new")))
            try:
                text = stored_text(info, old)
            except ValueError:
                text = None
            if text is not None:
                field_ = writable_field(info)
                result = parse_form([field_], {name: text}, None, self.zone)
                resolve_fk_values([field_], result, views_form._key_converter(self.ctx))
                reference.value = result.data.get(name)
            if reference.value is None:
                reference.problem = UNREADABLE
            found.append(reference)
        return found

    async def check_references(self, references: list[_Reference]) -> list[str]:
        problems = []
        by_key: dict[str, list[_Reference]] = {}
        for reference in references:
            by_key.setdefault(reference.key, []).append(reference)
        for key, group in by_key.items():
            current = await self.models.fetch(key, list(dict.fromkeys(reference.pk for reference in group)))
            for reference in group:
                obj = current.get(reference.pk)
                if obj is None:
                    reference.skip = "Skipped: that row no longer exists."
                    continue
                now = self.ctx.adapter.to_dict(obj).get(reference.info.column)
                if (now is None) != (reference.cleared is None) or safe_text(now) != safe_text(reference.cleared):
                    reference.skip = "Skipped: it has been set again since."
                    continue
                if reference.problem is None:
                    reference.problem = await self.reference_problem(reference, obj)
                if reference.problem is not None:
                    subject = f"{self.subject(reference.change)}: {reference.info.label}"
                    problems.append(f"{subject}: {reference.problem}")
        return problems

    async def reference_problem(self, reference: _Reference, obj: Any) -> str | None:
        target = self.models.admin(reference.key)
        if target is None:
            return f"{reference.key} is not in the panel, so it cannot be changed here."
        if views_form._overridden(target):
            return f"{target.label_plural} are saved by their own save_model."
        if not target.options.has_view_permission(self.request):
            return "You are not allowed to change it."
        if not await scoped_rows(target, self.ctx.adapter, [reference.pk], self.request):
            return "It is outside the rows you can change."
        if not target.options.has_change_permission(self.request, obj):
            return "You are not allowed to change it."
        return None

    async def check(self, rows: list[_Row]) -> _Checked:
        problems: list[str] = []
        index: dict[tuple[str, str, str], int] = {}
        for position, row in enumerate(rows):
            for name, value in row.data.items():
                if value is not None:
                    index.setdefault((row.key, name, safe_text(value)), position)
        found: dict[int, list[str]] = {position: list(row.problems) for position, row in enumerate(rows)}
        by_key: dict[str, list[int]] = {}
        for position, row in enumerate(rows):
            by_key.setdefault(row.key, []).append(position)
        for key, positions in by_key.items():
            pk_name = next(info.name for info in rows[positions[0]].fields if info.pk)
            keys = [rows[position].pk for position in positions]
            present = await _existing(self.ctx, self.models, key, pk_name, keys)
            for position in positions:
                if present is not None and rows[position].pk in present:
                    text = printable_line(safe_text(rows[position].pk))
                    found[position].append(f"A row with the key {text} exists again.")
        pendings = []
        for position, row in enumerate(rows):
            needs = {}
            for info in row.fields:
                value = row.data.get(info.name)
                if info.type is FieldType.FK and info.relation is not None and value is not None:
                    target = index.get((info.relation.target, info.relation.target_pk, safe_text(value)))
                    if target is not None:
                        needs[info.name] = target
            missing = await _missing_targets(
                self.ctx, self.models, row.fields, row.data, lambda info, value, needs=needs: info.name in needs
            )
            for name, message in missing.items():
                relation = next(info.relation for info in row.fields if info.name == name)
                hint = ""
                if (relation.target, relation.target_pk, safe_text(row.data[name])) in self.deleted:
                    hint = " It was deleted by the same action: restore it together with this row."
                found[position].append(f"{row.labels.get(name, name)}: {message}{hint}")
            taken = await _taken(self.ctx, self.models, row.key, row.fields, row.data, row.pk)
            found[position].extend(f"{row.labels.get(name, name)}: {message}" for name, message in taken.items())
            pendings.append(Pending(needs, frozenset(info.name for info in row.fields if info.nullable)))
        for position, row in enumerate(rows):
            prefix = "" if row.change is self.change else f"{self.subject(row.change)}: "
            problems.extend(prefix + problem for problem in found[position])
        plan = insert_order(pendings)
        if plan is None:
            problems.append("These rows refer to each other through required fields, so they cannot be inserted.")
        return _Checked(problems, plan)

    def has_links(self, rows: list[_Row]) -> bool:
        linked = self.models.with_links()
        return any(row.key in linked for row in rows)

    async def apply(self, rows: list[_Row], plan: InsertPlan, references: list[_Reference]) -> None:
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
        for reference in references:
            obj = await adapter.get(self.models.info(reference.key).model, reference.pk)
            before = history.snapshot(obj)
            await self.write(adapter.update(obj, {reference.info.name: reference.value}))
            changed.append((reference, before))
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

    async def write(self, pending: Awaitable[Any]) -> Any:
        adapter = self.ctx.adapter
        try:
            return await pending
        except adapter.write_errors as exc:
            message = adapter.rejection_message(exc)
            logger.warning("the database rejected a restore of %s: %s", self.key, message)
            raise _Refused(f"The database rejected this restore: {message}") from None


def _asked_views(
    request: Request, admin: BoundAdmin, key: str, fields: list[FormField], errors: dict[str, str]
) -> list[Any]:
    site = ctx_of(request).site
    page = views_form.FormPage(request, admin, key, fields, None, {}, {}, errors)
    zones = {field.info.name: site.zone for field in fields}
    return [replace(page._field(field, {}, {}, zones), autocomplete_url=None, search_hint="") for field in fields]


def _groups(restore: _Restore, rows: list[_Row]) -> list[GroupView]:
    grouped: dict[str, list[str]] = {}
    for row in rows:
        grouped.setdefault(row.key, []).append(_change_text(row.change))
    return [GroupView(f"{restore.plural(key)} ({len(texts)})", texts) for key, texts in grouped.items()]


def _reference_views(restore: _Restore, references: list[_Reference]) -> list[ReferenceView]:
    views = []
    for reference in references:
        text = f"{restore.subject(reference.change)}: {reference.info.label}"
        views.append(ReferenceView(text, reference.skip or reference.problem or "Will be put back."))
    return views


async def restore_page(request: Request, key: str, raw_pk: str, raw_action: str) -> Response:
    ctx = ctx_of(request)
    admin = get_admin(request, key)
    if _object_dependent_view(admin):
        raise HTTPException(404)
    if not admin.options.has_add_permission(request):
        raise HTTPException(404 if request.method == "GET" else 403)
    try:
        pk = parse_key(request, admin, raw_pk)
    except ValueError:
        raise HTTPException(404) from None
    entry, change = await _entry_change(ctx, key, str(pk), raw_action, "delete")
    restore = _Restore(request, admin, key, pk, entry, change)
    target = restore.row(change, pk, asking=True)
    if views_form._overridden(admin):
        target.problems.append(OWN_SAVE.format(plural=admin.label_plural))
    others, references, related_problems = restore.related()
    related_problems.extend(await restore.check_references(references))
    applicable = [reference for reference in references if reference.skip is None]
    has_related = bool(others or applicable)
    posted = request.method == "POST"
    with_related = has_related and (not posted or ctx.form.get("_related") == "1")
    field_errors: dict[str, str] = {}
    if posted and target.asked:
        result = parse_form(target.asked, ctx.form, None, ctx.site.zone)
        resolve_fk_values(target.asked, result, views_form._key_converter(ctx))
        field_errors = result.errors
        target.data.update(result.data)
    alone = await restore.check([target])
    together = await restore.check([target, *others]) if has_related else alone
    together_problems = [*together.problems, *related_problems] if has_related else alone.problems
    chosen = together if with_related else alone
    chosen_problems = together_problems if with_related else alone.problems
    if posted and not chosen_problems and not field_errors and chosen.plan is not None:
        rows = [target, *others] if with_related else [target]
        put_back = applicable if with_related else []
        try:
            async with ctx.adapter.atomic():
                await restore.apply(rows, chosen.plan, put_back)
        except _Refused as refused:
            chosen_problems = [refused.message]
        else:
            message = _restored_message(admin, rows, target, put_back)
            return _redirect(request, url(request, "m", key, pk, ""), message)
    sections = _sections(posted, has_related, alone.problems, together_problems, chosen_problems, field_errors)
    can_submit = not alone.problems or (has_related and not together_problems)
    return render(
        request,
        "restore.html",
        400 if posted else 200,
        admin=admin,
        key=key,
        object_text=_change_text(change),
        object_key=printable_line(str(pk)),
        history_link=_history_url(request, key, pk),
        when=_entry_when(request, entry),
        actor=printable_line(entry.actor_repr),
        action_id=entry.action_id,
        values=target.values,
        asked=_asked_views(request, admin, key, target.asked, field_errors),
        has_related=has_related,
        with_related=with_related,
        related_text=_related_text(len(others), len(applicable)) if has_related else "",
        related_groups=_groups(restore, others),
        references=_reference_views(restore, references),
        sections=sections,
        can_submit=can_submit,
        links_note=restore.has_links([target, *others]),
        action=url(request, "m", key, pk, "history", entry.action_id, "restore"),
        zone=ctx.site.zone_name,
    )


def _sections(
    posted: bool,
    has_related: bool,
    alone: list[str],
    together: list[str],
    chosen: list[str],
    field_errors: dict[str, str],
) -> list[Section]:
    if posted:
        if chosen:
            return [Section("Nothing was restored:", chosen)]
        if field_errors:
            return [Section("Nothing was restored. Please correct the errors below.", [])]
        return []
    if not has_related:
        return [Section("This object cannot be restored:", alone)] if alone else []
    if together and alone:
        return [
            Section("This object cannot be restored with the related rows:", together),
            Section("Nor on its own:", alone),
        ]
    if together:
        return [Section("The related rows cannot be restored; uncheck the box to restore only this row:", together)]
    if alone:
        return [Section("This row cannot be restored on its own; keep the box checked:", alone)]
    return []


def _restored_message(admin: BoundAdmin, rows: list[_Row], target: _Row, references: list[_Reference]) -> str:
    text = f'{admin.label} "{_change_text(target.change)}" was restored'
    others = len(rows) - 1
    tail = []
    if others:
        tail.append(f"with {'1 related row' if others == 1 else f'{others} related rows'}")
    if references:
        tail.append(f"{'1 reference' if len(references) == 1 else f'{len(references)} references'} put back")
    return text + (", " + " and ".join(tail) if tail else "") + "."


ENTRY_VIEWS: dict[str, Callable[[Request, str, str, str], Awaitable[Response]]] = {
    "revert": revert_page,
    "restore": restore_page,
}
