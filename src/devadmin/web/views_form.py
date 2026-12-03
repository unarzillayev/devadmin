import logging
from collections.abc import Awaitable, Callable, Mapping
from dataclasses import dataclass, field as dataclass_field, replace
from datetime import tzinfo
from typing import Any
from urllib.parse import quote, unquote

from fastapi import APIRouter
from starlette.exceptions import HTTPException
from starlette.requests import Request
from starlette.responses import JSONResponse, RedirectResponse, Response

from devadmin.adapters.base import FieldInfo, FieldType, Query, RejectedValue
from devadmin.core.binding import BoundAdmin, stored_key
from devadmin.core.forms import (
    FormField,
    FormResult,
    field_zones,
    form_fields,
    initial_values,
    parse_form,
    resolve_fk_values,
)
from devadmin.core.links import Claim, hidden_note, key_text
from devadmin.core.listing import BadRequest, ListParams, build_query
from devadmin.core.options import ModelAdmin
from devadmin.core.values import encodable, parse_scalar
from devadmin.history.encoding import safe_text
from devadmin.history.records import ChangeRecord
from devadmin.web import views_delete, views_export, views_history, views_undo
from devadmin.web.inlines import (
    DELETE as INLINE_DELETE,
    KEY as INLINE_KEY,
    MARKER as INLINE_MARKER,
    PLACEHOLDER as INLINE_PLACEHOLDER,
    TOTAL as INLINE_TOTAL,
    InlineState,
    Row as InlineRow,
    current_children,
    key_names,
    list_link,
    load_inlines,
    number_rows,
    parent_value,
    read_inline,
    settle,
    summary as inline_summary,
    unset_text,
)
from devadmin.web.links import (
    LinkBudget,
    LazySchema,
    LinkChange,
    LinkCheck,
    LinkState,
    apply_links,
    check_links,
    link_sets,
    load_states,
    shown_name,
    shown_value,
)
from devadmin.web.deps import (
    client_address,
    ctx_of,
    get_admin,
    get_object,
    render,
    scoped_object,
    search_hint,
    set_flash,
    short_repr,
    url,
)
from devadmin.web.guard import route_path
from devadmin.web.views_delete import DeleteRefused, Entangled, delete_alone

logger = logging.getLogger("devadmin")

router = APIRouter()

AUTOCOMPLETE_LIMIT = 20
AUTOCOMPLETE_PAGE = 50
AUTOCOMPLETE_ROUNDS = 5
UNSUPPORTED_LIMIT = 200
CANNOT_CREATE = "This model cannot be created from the panel."
FIX_ERRORS = "Please correct the errors below."
NOT_CHOOSABLE = "You cannot choose rows of this model, so these links cannot be changed here."
NO_LINKS = "No links."
EMPTY = "-"
_NUMERIC = {FieldType.INT: "numeric", FieldType.DECIMAL: "decimal", FieldType.FLOAT: "decimal"}
_TEXTUAL = frozenset({FieldType.STR, FieldType.TEXT})


class _Rejected(Exception):
    def __init__(self, message: str) -> None:
        super().__init__(message)
        self.message = message


class _SaveFailed(Exception):
    pass


class _NotCreated(Exception):
    pass


@dataclass
class Saved:
    obj: Any | None
    message: str


@dataclass(frozen=True)
class LinkView:
    value: str
    text: str
    checked: bool
    hidden: bool


@dataclass(frozen=True)
class FieldView:
    name: str
    id: str
    label: str
    widget: str
    readonly: bool
    value: str
    display: str
    link: str | None
    error: str | None
    required: bool
    options: list[tuple[str, str]]
    inputmode: str | None
    maxlength: int | None
    hint: str | None
    autocomplete_url: str | None
    current_repr: str
    nullable: bool
    search_hint: str = ""
    links: list[LinkView] = dataclass_field(default_factory=list)
    link_note: str = ""
    shown_name: str = ""
    shown_value: str = ""
    room: int = 0


@dataclass(frozen=True)
class GroupView:
    title: str | None
    collapsed: bool
    open: bool
    fields: list[FieldView]


def _root_prefixes(root_path: str) -> list[str]:
    names = quote(root_path, safe="/").strip("/").split("/") if root_path.strip("/") else []
    return ["/" + "/".join(names[index:]) if index < len(names) else "" for index in range(len(names) + 1)]


def segments(request: Request) -> list[str]:
    route = route_path(request.scope)
    raw = request.scope.get("raw_path")
    if raw:
        text = raw.decode("latin-1")
        for prefix in _root_prefixes(request.scope.get("root_path", "")):
            if text.startswith(prefix + "/"):
                parts = [unquote(part) for part in text[len(prefix) + 1 :].split("/")]
                if "/" + "/".join(parts) == route:
                    return parts
    return route[1:].split("/")


_LazySchema = LazySchema


def _key_converter(ctx: Any) -> Callable[[FieldInfo, str], Any]:
    schema = _LazySchema(ctx.adapter)

    def convert(field: FieldInfo, text: str) -> Any:
        key = stored_key(schema, field)
        if key is None:
            raise ValueError(field.name)
        return parse_scalar(key, text)

    return convert


def _required(field: FormField) -> bool:
    info = field.info
    if field.readonly or info.type is FieldType.BOOL:
        return False
    if field.is_new and info.has_default:
        return False
    if field.is_new and info.pk:
        return True
    return not info.nullable and info.type not in _TEXTUAL


def _zone_hint(info: FieldInfo, zone_name: str) -> str | None:
    if info.type is FieldType.DATETIME:
        return zone_name
    if info.type is FieldType.TIME:
        return "UTC"
    return None


def _display(field: FormField, text: str, zone_name: str) -> str:
    info = field.info
    if info.type is FieldType.BOOL:
        if info.nullable:
            return {"1": "Yes", "0": "No"}.get(text, EMPTY)
        return "Yes" if text else "No"
    if text == "":
        return EMPTY
    if info.type is FieldType.ENUM:
        return next((label for value, label in field.options if value == text), text)
    if info.type is FieldType.UNSUPPORTED and len(text) > UNSUPPORTED_LIMIT:
        return text[: UNSUPPORTED_LIMIT - 1] + "…"
    hint = _zone_hint(info, zone_name)
    return text if hint is None else f"{text} {hint}"


def _viewable_target(request: Request, field: FieldInfo) -> BoundAdmin | None:
    if field.relation is None:
        return None
    known = getattr(request.state, "devadmin_targets", None)
    if known is None:
        known = {}
        request.state.devadmin_targets = known
    key = field.relation.target
    if key not in known:
        try:
            target = ctx_of(request).site.get(key)
        except KeyError:
            target = None
        known[key] = target if target is not None and target.options.has_view_permission(request) else None
    return known[key]


def _fk_link(request: Request, field: FieldInfo, value: Any) -> str | None:
    target = _viewable_target(request, field)
    if value is None or target is None or target.pk.name != field.relation.target_pk:
        return None
    return url(request, "m", target.info.key, value, "")


def field_view(
    request: Request,
    key: str,
    field: FormField,
    values: Mapping[str, str],
    errors: Mapping[str, str],
    row: Mapping[str, Any],
    reprs: Mapping[str, str],
    stored: Mapping[str, str],
    zones: Mapping[str, tzinfo],
    prefix: str = "",
    autocomplete: bool = True,
    optional: bool = False,
) -> FieldView:
    info = field.info
    name = info.name
    site = ctx_of(request).site
    zone_name = site.zone_name if zones.get(name, site.zone) is site.zone else "UTC"
    value = values.get(name, "")
    is_fk = info.type is FieldType.FK
    target = _viewable_target(request, info) if is_fk else None
    target_visible = target is not None
    current_repr = reprs.get(name, "") if target_visible and value == stored.get(name) else ""
    display = _display(field, value, zone_name)
    link = None
    if field.readonly and is_fk and value != "":
        display = current_repr or value
        link = _fk_link(request, info, row.get(info.column))
    autocomplete_url = None
    if target_visible and not field.readonly and autocomplete:
        autocomplete_url = url(request, "m", key, "autocomplete", field=name)
    hint = None if field.readonly else _zone_hint(info, zone_name)
    return FieldView(
        name=prefix + name,
        id=f"field-{prefix}{name}",
        label=info.label,
        widget=field.widget,
        readonly=field.readonly,
        value=value,
        display=display,
        link=link,
        error=errors.get(name),
        required=_required(field) and not optional,
        options=field.options,
        inputmode=_NUMERIC.get(info.type),
        maxlength=info.max_length if info.type is FieldType.STR else None,
        hint=hint,
        autocomplete_url=autocomplete_url,
        current_repr=current_repr,
        nullable=info.nullable,
        search_hint=search_hint(target) if autocomplete_url and target is not None else "",
    )


def _groups(admin: BoundAdmin, views: list[FieldView]) -> list[GroupView]:
    if admin.fieldsets is None:
        return [GroupView(None, False, True, views)]
    by_name = {view.name: view for view in views}
    flags = admin.fieldset_collapsed or []
    groups = []
    for index, (title, names) in enumerate(admin.fieldsets):
        members = [by_name[name] for name in names if name in by_name]
        collapsed = index < len(flags) and flags[index]
        has_error = any(view.error for view in members)
        groups.append(GroupView(title, collapsed, not collapsed or has_error, members))
    return groups


@dataclass
class FormPage:
    request: Request
    admin: BoundAdmin
    key: str
    fields: list[FormField]
    obj: Any | None
    row: dict[str, Any]
    values: dict[str, str]
    errors: dict[str, str]
    form_error: str = ""
    view_only: bool = False
    links: dict[str, LinkState] = dataclass_field(default_factory=dict)
    link_check: LinkCheck | None = None
    inlines: list[InlineState] = dataclass_field(default_factory=list)

    async def render(self, status_code: int = 200) -> Response:
        request, admin, obj = self.request, self.admin, self.obj
        ctx = ctx_of(request)
        is_new = obj is None
        reprs = await ctx.adapter.fk_reprs(obj) if obj is not None else {}
        stored = initial_values(self.fields, self.row, ctx.site.zone) if obj is not None else {}
        zones = field_zones(self.fields, self.row, ctx.site.zone)
        views = [self._field(field, reprs, stored, zones) for field in self.fields]
        pk = None if is_new else ctx.adapter.pk_of(obj)
        options = admin.options
        inline_views = [await _inline_view(request, state) for state in self.inlines]
        failed = bool(self.errors) or any(state.has_errors for state in self.inlines)
        return render(
            request,
            "form.html",
            status_code,
            admin=admin,
            key=self.key,
            is_new=is_new,
            view_only=self.view_only,
            object_repr="" if is_new else ctx.adapter.repr_of(obj),
            form_groups=_groups(admin, views),
            inlines=inline_views,
            form_error=self.form_error or (FIX_ERRORS if failed else ""),
            action=url(request, "m", self.key, "add") if is_new else url(request, "m", self.key, pk, ""),
            history_link=None if is_new else url(request, "m", self.key, pk, "history"),
            delete_link=(
                url(request, "m", self.key, pk, "delete")
                if not is_new and options.has_delete_permission(request, obj)
                else None
            ),
        )

    def _field(
        self, field: FormField, reprs: dict[str, str], stored: dict[str, str], zones: dict[str, tzinfo]
    ) -> FieldView:
        if field.info.type is FieldType.M2M:
            return self._links_field(field)
        return field_view(self.request, self.key, field, self.values, self.errors, self.row, reprs, stored, zones)

    def _links_field(self, field: FormField) -> FieldView:
        request = self.request
        info = field.info
        name = info.name
        state = self.links.get(name) or LinkState(info, None, None)
        check = self.link_check
        wanted = check.wanted.get(name) if check is not None else None
        extra = check.names.get(name, {}) if check is not None else {}
        posted = check.shown.get(name) if check is not None else None
        if wanted is not None and posted is not None:
            wanted = [*wanted, *(text for text in state.names if text not in posted)]
        views = _link_views(state, wanted, extra, state.room)
        if field.readonly:
            views = [view for view in views if view.checked or view.hidden]
        extras = sum(1 for view in views if not view.hidden and view.value not in state.names)
        shown = [view.value for view in views if not view.hidden and view.value in state.names]
        editable = not field.readonly
        autocomplete_url = url(request, "m", self.key, "autocomplete", field=name) if editable else None
        display = ", ".join(view.text for view in views) if views else NO_LINKS
        return FieldView(
            name=name,
            id=f"field-{name}",
            label=info.label,
            widget="links",
            readonly=field.readonly,
            value="",
            display=display,
            link=None,
            error=self.errors.get(name),
            required=False,
            options=[],
            inputmode=None,
            maxlength=None,
            hint=None,
            autocomplete_url=autocomplete_url,
            current_repr="",
            nullable=True,
            search_hint=search_hint(state.target) if editable and state.target is not None else "",
            links=views,
            link_note=_link_note(state, field),
            shown_name=shown_name(name),
            shown_value=shown_value(shown),
            room=max(state.room - extras, 0),
        )


def _link_views(state: LinkState, wanted: list[str] | None, extra: dict[str, str], room: int) -> list[LinkView]:
    current = [key_text(key) for key in state.current]
    chosen = set(current if wanted is None else wanted)
    views = []
    for text in current:
        name = state.names.get(text)
        if name is None:
            views.append(LinkView(text, f"#{text}", True, True))
        else:
            views.append(LinkView(text, f"{name} (#{text})", text in chosen, False))
    listed = set(current)
    for text in wanted or []:
        if text not in listed and text in extra and room > 0:
            listed.add(text)
            room -= 1
            views.append(LinkView(text, f"{extra[text]} (#{text})", True, False))
    return views


def _link_note(state: LinkState, field: FormField) -> str:
    if state.blocked is not None:
        return state.blocked
    if state.target is None or state.key is None:
        return NOT_CHOOSABLE if state.current else ""
    hidden = len(state.hidden)
    if not hidden or field.readonly:
        return ""
    return hidden_note(hidden)


def _with_links(fields: list[FormField], states: dict[str, LinkState]) -> list[FormField]:
    result = []
    for field in fields:
        state = states.get(field.info.name)
        if state is not None and not field.readonly and not state.editable:
            field = replace(field, readonly=True)
        result.append(field)
    return result


@dataclass(frozen=True)
class InlineRowView:
    fields: list[FieldView]
    marker_name: str | None
    key_name: str | None
    key: str
    delete_name: str | None
    delete: bool
    link: str | None
    error: str
    error_link: str | None
    has_error: bool


@dataclass(frozen=True)
class InlineView:
    prefix: str
    label: str
    singular: str
    headers: list[str]
    rows: list[InlineRowView]
    template: InlineRowView | None
    editable: bool
    total_name: str
    total: int
    room: int
    deletable: bool
    note: str
    error: str
    errors: list[str]
    list_link: str | None
    list_text: str
    columns: int


def _inline_row(
    request: Request,
    state: InlineState,
    row: InlineRow,
    reprs: Mapping[str, str],
    index: str,
) -> InlineRowView:
    child = state.child
    in_form = state.editable and row.index is not None
    prefix = f"{state.bound.prefix}-{index}-"
    choosable = set(child.form_fields)
    stored = row.initial if row.obj is not None else {}
    fields = [
        field_view(
            request,
            child.info.key,
            form_field,
            row.values,
            row.errors,
            row.raw,
            reprs,
            stored,
            row.zones,
            prefix=prefix,
            autocomplete=form_field.info.name in choosable,
            optional=row.obj is None,
        )
        for form_field in row.fields
    ]
    existing = in_form and row.obj is not None
    return InlineRowView(
        fields=fields,
        marker_name=prefix + INLINE_MARKER if in_form else None,
        key_name=prefix + INLINE_KEY if existing else None,
        key=key_text(row.pk) if row.obj is not None else "",
        delete_name=prefix + INLINE_DELETE if existing and row.deletable else None,
        delete=row.delete,
        link=row.link,
        error=row.error,
        error_link=row.error_link,
        has_error=bool(row.error or row.errors),
    )


async def _inline_view(request: Request, state: InlineState) -> InlineView:
    number_rows(state)
    bound = state.bound
    rows = []
    names = await key_names(request, state)
    for position, row in enumerate(state.rows):
        reprs = names[position]
        rows.append(_inline_row(request, state, row, reprs, str(row.index) if row.index is not None else f"v{position}"))
    rows += [_inline_row(request, state, row, {}, str(row.index)) for row in state.new_rows]
    template = None
    if state.editable and state.can_add:
        blank = replace(state.blank, index=0, values=dict(state.blank.initial))
        template = _inline_row(request, state, blank, {}, INLINE_PLACEHOLDER)
    deletable = state.editable and any(row.deletable for row in state.rows)
    headers = [form_field.info.label for form_field in state.blank.fields]
    total = sum(1 for row in state.rows if row.index is not None) + len(state.new_rows)
    return InlineView(
        prefix=bound.prefix,
        label=bound.label,
        singular=state.singular.lower(),
        headers=headers,
        rows=rows,
        template=template,
        editable=state.editable,
        total_name=f"{bound.prefix}-{INLINE_TOTAL}",
        total=total,
        room=max(state.capacity - len(state.new_rows), 0) if template is not None else 0,
        deletable=deletable,
        note=state.note,
        error=state.error,
        errors=state.errors,
        list_link=list_link(request, state),
        list_text=f"Open the list of {state.child.label_plural.lower()}",
        columns=len(headers) + 1 + int(deletable),
    )


def _claims(states: list[InlineState]) -> list[Claim]:
    return [state.claim for state in states if state.claim is not None]


def _redirect(request: Request, key: str, obj: Any | None, message: str, allow_another: bool) -> Response:
    ctx = ctx_of(request)
    form = ctx.form
    if "_continue" in form and obj is not None:
        target = url(request, "m", key, ctx.adapter.pk_of(obj), "")
    elif "_addanother" in form and allow_another:
        target = url(request, "m", key, "add")
    else:
        target = url(request, "m", key, "")
    response = RedirectResponse(target, status_code=303)
    set_flash(response, request, message)
    return response


def _parsed(
    request: Request, fields: list[FormField], initial: dict[str, str] | None, row: dict[str, Any]
) -> FormResult:
    ctx = ctx_of(request)
    zone = ctx.site.zone
    result = parse_form(fields, ctx.form, initial, zone, field_zones(fields, row, zone))
    resolve_fk_values(fields, result, _key_converter(ctx))
    return result


async def _prepare(
    request: Request, admin: BoundAdmin, obj: Any | None, fields: list[FormField], view_only: bool
) -> tuple[list[FormField], dict[str, LinkState], list[InlineState]]:
    inlines = await load_inlines(request, admin, obj, view_only)
    states = await load_states(request, admin, obj, fields, _claims(inlines))
    settle(inlines)
    return _with_links(fields, states), states, inlines


def _read_inlines(request: Request, inlines: list[InlineState]) -> None:
    ctx = ctx_of(request)
    convert = _key_converter(ctx)
    for state in inlines:
        read_inline(request, state, ctx.form, convert)


async def add_page(request: Request, key: str) -> Response:
    admin = get_admin(request, key)
    if not admin.options.has_add_permission(request):
        raise HTTPException(404)
    fields = form_fields(admin, admin.sensitive, is_new=True, view_only=False)
    fields, states, inlines = await _prepare(request, admin, None, fields, False)
    defaults = initial_values(fields, {}, ctx_of(request).site.zone)
    if request.method == "GET":
        page = FormPage(request, admin, key, fields, None, {}, defaults, {}, links=states, inlines=inlines)
        return await page.render()
    result = _parsed(request, fields, None, {})
    check = await check_links(request, states, fields, ctx_of(request).form)
    _read_inlines(request, inlines)
    values = {**defaults, **result.raw}
    errors = {**result.errors, **check.errors}

    def page(errors: dict[str, str], message: str = "") -> FormPage:
        return FormPage(
            request, admin, key, fields, None, {}, values, errors, message, links=states, link_check=check, inlines=inlines
        )

    if errors or any(state.has_errors for state in inlines):
        return await page(errors).render(400)
    try:
        saved = await _save(request, admin, None, result.data, check.changes, inlines)
    except _Rejected as rejected:
        return await page({}, rejected.message).render(400)
    except _RowFailed as failed:
        failed.mark()
        return await page({}).render(400)
    return _redirect(request, key, saved.obj, saved.message, allow_another=True)


async def change_page(request: Request, key: str, raw_pk: str) -> Response:
    ctx = ctx_of(request)
    admin = get_admin(request, key)
    obj = await get_object(request, admin, raw_pk)
    options = admin.options
    can_change = options.has_change_permission(request, obj)
    if not can_change and not options.has_view_permission(request, obj):
        raise HTTPException(404)
    if request.method == "GET":
        fields = form_fields(admin, admin.sensitive, is_new=False, view_only=not can_change)
        fields, states, inlines = await _prepare(request, admin, obj, fields, not can_change)
        row = ctx.adapter.to_dict(obj)
        values = initial_values(fields, row, ctx.site.zone)
        page = FormPage(
            request, admin, key, fields, obj, row, values, {}, view_only=not can_change, links=states, inlines=inlines
        )
        return await page.render()
    if not can_change:
        raise HTTPException(403)
    fields = form_fields(admin, admin.sensitive, is_new=False, view_only=False)
    fields, states, inlines = await _prepare(request, admin, obj, fields, False)
    row = ctx.adapter.to_dict(obj)
    initial = initial_values(fields, row, ctx.site.zone)
    result = _parsed(request, fields, initial, row)
    check = await check_links(request, states, fields, ctx.form)
    _read_inlines(request, inlines)
    values = {**initial, **result.raw}
    errors = {**result.errors, **check.errors}

    def page(errors: dict[str, str], message: str = "") -> FormPage:
        return FormPage(
            request, admin, key, fields, obj, row, values, errors, message, links=states, link_check=check, inlines=inlines
        )

    if errors or any(state.has_errors for state in inlines):
        return await page(errors).render(400)
    if not result.data and not check.changes and not any(state.changed for state in inlines):
        message = f'{admin.label} "{short_repr(ctx.adapter.repr_of(obj))}" was not changed.'
        return _redirect(request, key, obj, message, allow_another=False)
    try:
        saved = await _save(request, admin, obj, result.data, check.changes, inlines)
    except _Rejected as rejected:
        return await page({}, rejected.message).render(400)
    except _RowFailed as failed:
        failed.mark()
        return await page({}).render(400)
    return _redirect(request, key, saved.obj, saved.message, allow_another=False)


class _RowFailed(Exception):
    def __init__(self, row: InlineRow, message: str, link: str | None = None) -> None:
        super().__init__(message)
        self.row = row
        self.message = message
        self.link = link

    def mark(self) -> None:
        self.row.error = self.message
        self.row.error_link = self.link


MOVED = "This row was deleted or moved since the page was loaded, so nothing was saved."
ENTANGLED = (
    "Deleting this row would also delete, empty or be blocked by other rows, so nothing was saved."
    " Delete it on its own page, which lists them."
)


async def _save(
    request: Request,
    admin: BoundAdmin,
    obj: Any | None,
    data: dict[str, Any],
    links: Mapping[str, LinkChange],
    inlines: list[InlineState],
) -> Saved:
    if not any(state.changed for state in inlines):
        return await _write(request, admin, obj, data, links=links)
    ctx = ctx_of(request)
    is_new = obj is None
    adapter = ctx.adapter
    written = is_new or bool(data) or bool(links)
    parent = obj
    async with adapter.atomic():
        async with ctx.history.action(
            actor=ctx.actor,
            summary="",
            kind="create" if is_new else "update",
            source="panel",
            ip=client_address(request),
        ) as act:
            if written:
                saved = await _write(request, admin, obj, data, links=links)
                if saved.obj is None:
                    raise _Rejected(
                        f"{admin.label} was not saved: its save_model returned no object, so the rows below"
                        " could not be saved."
                    )
                parent = saved.obj
            pk_text = safe_text(adapter.pk_of(parent))
            act._set_meta("inline", {"model": admin.info.key, "pk": pk_text})
            budget = LinkBudget()
            for state in inlines:
                if state.changed:
                    await _apply_inline(request, admin, state, parent, budget)
            if budget.unrecorded:
                act._set_meta("links_unrecorded", [[key, pk] for key, pk in budget.unrecorded])
            recorded = act._records()
            if recorded and not any(
                change.model_key == admin.info.key and change.object_pk == pk_text for change in recorded
            ):
                act.add(ChangeRecord(admin.info.key, pk_text, adapter.repr_of(parent), "update", {}, {}, {}))
    text = short_repr(adapter.repr_of(parent))
    changes = inline_summary(inlines)
    if written:
        return Saved(parent, f'{admin.label} "{text}" was {"added" if is_new else "changed"}: {changes}.')
    return Saved(parent, f'{admin.label} "{text}": {changes}.')


async def _apply_inline(
    request: Request, admin: BoundAdmin, state: InlineState, parent: Any, budget: LinkBudget
) -> None:
    ctx = ctx_of(request)
    child = state.child
    state.parent_value = parent_value(request, admin, state.bound, parent)
    if state.parent_value is None:
        raise _Rejected(unset_text(admin, state.bound, child, saving=True))
    existing = [*state.deletes, *state.updates]
    current = await current_children(request, state, [row.pk for row in existing])
    for row in existing:
        if key_text(row.pk) not in current:
            raise _RowFailed(row, MOVED)
    for row in state.deletes:
        try:
            row.outcome = await delete_alone(ctx, child, current[key_text(row.pk)], request, budget)
        except Entangled:
            raise _RowFailed(row, ENTANGLED, url(request, "m", child.info.key, row.pk, "delete")) from None
        except DeleteRefused as refused:
            raise _RowFailed(row, refused.message) from None
    for row in state.updates:
        await _write_row(request, child, row, current[key_text(row.pk)], row.data)
    for row in state.touched_rows:
        await _write_row(request, child, row, None, {**row.data, state.bound.fk.name: state.parent_value})


async def _write_row(request: Request, child: BoundAdmin, row: InlineRow, obj: Any | None, data: dict) -> None:
    try:
        saved = await _write(request, child, obj, data)
    except _Rejected as rejected:
        raise _RowFailed(row, rejected.message) from None
    except HTTPException as exc:
        if exc.status_code == 404:
            raise _RowFailed(row, MOVED) from None
        raise
    if saved.obj is None:
        raise _RowFailed(row, f"Nothing was saved: save_model of this {child.label.lower()} returned no object.")


def _overridden(admin: BoundAdmin) -> bool:
    return type(admin.options).save_model is not ModelAdmin.save_model


async def _write(
    request: Request,
    admin: BoundAdmin,
    obj: Any | None,
    data: dict[str, Any],
    meta: dict | None = None,
    verb: str | None = None,
    links: Mapping[str, LinkChange] | None = None,
) -> Saved:
    links = dict(links or {})
    try:
        if not _overridden(admin) or admin.options.transactional:
            return await _write_in_transaction(request, admin, obj, data, meta, verb, links)
        return await _write_through_service(request, admin, obj, data, meta, verb, links)
    except _SaveFailed as failed:
        cause = failed.__cause__ or failed
        logger.error("save_model of %s raised", admin.info.key, exc_info=cause)
        raise _Rejected(f"Saving failed: {ctx_of(request).adapter.rejection_message(cause)}") from None
    except _NotCreated:
        raise _Rejected(CANNOT_CREATE) from None


async def _perform(request: Request, admin: BoundAdmin, obj: Any | None, data: dict[str, Any]) -> Any:
    is_new = obj is None
    overridden = _overridden(admin)
    if not is_new and not data and not overridden:
        return obj
    if overridden:
        try:
            returned = await admin.options.save_model(request, obj, data, is_new)
        except HTTPException:
            raise
        except Exception as exc:
            raise _SaveFailed() from exc
        return returned if is_new else obj
    adapter = ctx_of(request).adapter
    try:
        if is_new:
            return await adapter.create(admin.info.model, data)
        return await adapter.update(obj, data)
    except adapter.write_errors as exc:
        raise _rejection(request, admin, exc) from None


def _rejection(request: Request, admin: BoundAdmin, exc: BaseException) -> _Rejected:
    message = ctx_of(request).adapter.rejection_message(exc)
    logger.warning("the database rejected a change to %s: %s", admin.info.key, message)
    return _Rejected(f"The database rejected this change: {message}")


async def _write_links(request: Request, admin: BoundAdmin, saved: Any, links: Mapping[str, LinkChange]) -> None:
    adapter = ctx_of(request).adapter
    try:
        await apply_links(ctx_of(request), admin.info.model, adapter.pk_of(saved), links)
    except adapter.write_errors as exc:
        raise _rejection(request, admin, exc) from None


def _link_fields(links: Mapping[str, LinkChange]) -> list[FieldInfo]:
    return [change.info for change in links.values()]


async def _reload(request: Request, admin: BoundAdmin, obj: Any | None) -> Any | None:
    if obj is None:
        return None
    adapter = ctx_of(request).adapter
    pk = adapter.pk_of(obj)
    if pk is None:
        return None
    return await adapter.get(admin.info.model, pk)


async def _record(
    request: Request,
    saved: Any,
    before: dict | None,
    meta: dict | None = None,
    links_before: dict[str, Any] | None = None,
    links_after: dict[str, Any] | None = None,
) -> None:
    ctx = ctx_of(request)
    kind = "create" if before is None else "update"
    async with ctx.history.action(
        actor=ctx.actor, summary="", kind=kind, source="panel", ip=client_address(request), meta=meta
    ) as act:
        if before is None:
            await act.record_create(saved, links=links_after)
        else:
            await act.record_update(saved, before=before, links_before=links_before, links_after=links_after)


def _done(admin: BoundAdmin, request: Request, saved: Any, is_new: bool, verb: str | None = None) -> str:
    text = short_repr(ctx_of(request).adapter.repr_of(saved))
    return f'{admin.label} "{text}" was {verb or ("added" if is_new else "changed")}.'


async def _write_in_transaction(
    request: Request,
    admin: BoundAdmin,
    obj: Any | None,
    data: dict[str, Any],
    meta: dict | None = None,
    verb: str | None = None,
    links: Mapping[str, LinkChange] | None = None,
) -> Saved:
    ctx = ctx_of(request)
    is_new = obj is None
    links = links or {}
    async with ctx.adapter.atomic():
        before = None
        links_before: dict[str, Any] = {}
        if not is_new:
            obj = await scoped_object(request, admin, ctx.adapter.pk_of(obj))
            before = ctx.history.snapshot(obj)
            if links:
                links_before = await link_sets(ctx, admin.info.key, ctx.adapter.pk_of(obj), _link_fields(links))
        written = await _perform(request, admin, obj, data)
        if is_new and written is None and _overridden(admin):
            return Saved(None, _no_object(admin, bool(links)))
        saved = await _reload(request, admin, written)
        if saved is None:
            if is_new:
                raise _NotCreated()
            raise HTTPException(404)
        links_after: dict[str, Any] = {}
        if links:
            await _write_links(request, admin, saved, links)
            links_after = await link_sets(ctx, admin.info.key, ctx.adapter.pk_of(saved), _link_fields(links))
        await _record(request, saved, before, meta, links_before, links_after)
    return Saved(saved, _done(admin, request, saved, is_new, verb))


def _no_object(admin: BoundAdmin, with_links: bool = False) -> str:
    if with_links:
        return (
            f"{admin.label} was saved, but save_model returned no object,"
            " so its links were not written and no history was recorded."
        )
    return f"{admin.label} was saved, but save_model returned no object, so no history was recorded."


async def _write_through_service(
    request: Request,
    admin: BoundAdmin,
    obj: Any | None,
    data: dict[str, Any],
    meta: dict | None = None,
    verb: str | None = None,
    links: Mapping[str, LinkChange] | None = None,
) -> Saved:
    ctx = ctx_of(request)
    is_new = obj is None
    links = links or {}
    before = None if is_new else ctx.history.snapshot(obj)
    links_before: dict[str, Any] = {}
    if links and not is_new:
        links_before = await link_sets(ctx, admin.info.key, ctx.adapter.pk_of(obj), _link_fields(links))
    written = await _perform(request, admin, obj, data)
    if written is None:
        return Saved(None, _no_object(admin, bool(links)))
    saved = None
    state = verb or ("added" if is_new else "changed")
    try:
        saved = await _reload(request, admin, written)
        if saved is None:
            text = short_repr(ctx.adapter.repr_of(written))
            message = f'{admin.label} "{text}" was saved, but it could not be found afterwards, so no history was recorded.'
            return Saved(None, message)
        if links:
            try:
                async with ctx.adapter.atomic():
                    await _write_links(request, admin, saved, links)
                    links_after = await link_sets(ctx, admin.info.key, ctx.adapter.pk_of(saved), _link_fields(links))
                    await _record(request, saved, before, meta, links_before, links_after)
            except _Rejected as rejected:
                await _record(request, saved, before, meta)
                text = short_repr(ctx.adapter.repr_of(saved))
                reason = rejected.message.removeprefix("The database rejected this change: ")
                return Saved(saved, f'{admin.label} "{text}" was {state}, but its links could not be written: {reason}')
        else:
            await _record(request, saved, before, meta)
    except Exception:
        logger.exception("the history entry for a saved %s could not be written", admin.info.key)
        text = short_repr(ctx.adapter.repr_of(saved if saved is not None else written))
        return Saved(saved, f'{admin.label} "{text}" was {state}, but its history entry could not be written.')
    return Saved(saved, _done(admin, request, saved, is_new, verb))


def _autocomplete_field(admin: BoundAdmin, name: str) -> FieldInfo:
    field = next((info for info in admin.fields if info.name == name), None)
    if field is None or field.type not in (FieldType.FK, FieldType.M2M) or field.relation is None:
        raise HTTPException(404)
    if name not in admin.form_fields or name in admin.sensitive:
        raise HTTPException(404)
    return field


async def autocomplete(request: Request, key: str) -> Response:
    ctx = ctx_of(request)
    admin = get_admin(request, key)
    field = _autocomplete_field(admin, request.query_params.get("field", ""))
    try:
        target = ctx.site.get(field.relation.target)
    except KeyError:
        raise HTTPException(403) from None
    if not target.options.has_view_permission(request):
        raise HTTPException(403)
    stored = next((info for info in target.fields if info.name == field.relation.target_pk), target.pk)
    params = ListParams(search=request.query_params.get("q", ""), page=1, ordering=[], filters={})
    try:
        built = build_query(target, params, request)
    except BadRequest:
        return JSONResponse({"results": []})
    query = Query(filters=built.filters, search=built.search, ordering=built.ordering, joins=[])
    try:
        if field.type is FieldType.M2M:
            rows = await _visible_rows(request, target, query)
        else:
            rows = await ctx.adapter.query(target.info.model, query, 0, AUTOCOMPLETE_LIMIT)
    except RejectedValue:
        return JSONResponse({"results": []})
    results = [
        {"id": str(ctx.adapter.to_dict(row).get(stored.column)), "text": encodable(ctx.adapter.repr_of(row))} for row in rows
    ]
    return JSONResponse({"results": results})


async def _visible_rows(request: Request, target: BoundAdmin, query: Query) -> list[Any]:
    adapter = ctx_of(request).adapter
    found: list[Any] = []
    for round_number in range(AUTOCOMPLETE_ROUNDS):
        rows = await adapter.query(target.info.model, query, round_number * AUTOCOMPLETE_PAGE, AUTOCOMPLETE_PAGE)
        found += [row for row in rows if target.options.has_view_permission(request, row)]
        if len(found) >= AUTOCOMPLETE_LIMIT or len(rows) < AUTOCOMPLETE_PAGE:
            break
    return found[:AUTOCOMPLETE_LIMIT]


ObjectView = Callable[[Request, str, str], Awaitable[Response]]

OBJECT_VIEWS: dict[str, tuple[frozenset[str], ObjectView]] = {
    "": (frozenset({"GET", "POST"}), change_page),
    "delete": (frozenset({"GET", "POST"}), views_delete.delete_page),
    "history": (frozenset({"GET"}), views_history.history_page),
}
ENTRY_METHODS = frozenset({"GET", "POST"})
MODEL_VIEWS: dict[str, tuple[frozenset[str], Callable[[Request, str], Awaitable[Response]]]] = {
    "add": (frozenset({"GET", "POST"}), add_page),
    "autocomplete": (frozenset({"GET"}), autocomplete),
    "action": (frozenset({"POST"}), views_delete.action_page),
    "export.csv": (frozenset({"GET"}), views_export.export_page),
}


def _allowed(methods: frozenset[str], request: Request) -> None:
    if request.method not in methods:
        raise HTTPException(405, headers={"Allow": ", ".join(sorted(methods))})


@router.api_route("/m/{key}/{rest:path}", methods=["GET", "POST"])
async def model_pages(request: Request, key: str, rest: str) -> Response:
    parts = segments(request)
    if len(parts) < 3 or parts[0] != "m" or parts[1] != key:
        raise HTTPException(404)
    tail = parts[2:]
    if len(tail) == 1 and tail[0] in MODEL_VIEWS:
        methods, view = MODEL_VIEWS[tail[0]]
        _allowed(methods, request)
        return await view(request, key)
    if len(tail) == 2 and tail[1] in OBJECT_VIEWS:
        methods, object_view = OBJECT_VIEWS[tail[1]]
        _allowed(methods, request)
        return await object_view(request, key, tail[0])
    if len(tail) == 4 and tail[1] == "history" and tail[3] in views_undo.ENTRY_VIEWS:
        _allowed(ENTRY_METHODS, request)
        return await views_undo.ENTRY_VIEWS[tail[3]](request, key, tail[0], tail[2])
    raise HTTPException(404)
