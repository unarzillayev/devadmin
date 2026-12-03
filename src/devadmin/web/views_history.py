import logging
from dataclasses import dataclass
from datetime import UTC, datetime, tzinfo
from typing import Any

from fastapi import APIRouter
from starlette.exceptions import HTTPException
from starlette.requests import Request
from starlette.responses import Response

from devadmin.adapters.base import Filter, Query, RejectedValue
from devadmin.core.binding import BoundAdmin
from devadmin.core.listing import BadRequest, last_page, minute_text, parse_page, scoped_query
from devadmin.core.options import ModelAdmin
from devadmin.history.records import ChangeRecord, HistoryEntry, related_only
from devadmin.history.render import DiffRow, linked_from_rows, printable_line, render_change
from devadmin.web.deps import ctx_of, get_admin, parse_key, render, url
from devadmin.web.links import LinkNames, object_dependent

logger = logging.getLogger("devadmin")

router = APIRouter()

PER_PAGE = 50
MAX_OFFSET = 1_000_000
SHOWN_LIMIT = 200
CHANGE_LINES = 20
HOME_CHANGE_LINES = 3
QUERY_LIMIT = 500
_PAST = {"create": "created", "update": "changed", "delete": "deleted"}


@dataclass(frozen=True)
class Shown:
    head: str
    full: str
    more: bool


@dataclass(frozen=True)
class RowView:
    label: str
    removed: bool
    sensitive: bool
    old: Shown
    new: Shown


@dataclass(frozen=True)
class ChangeView:
    op: str
    note: str
    rows: list[RowView]
    undo_text: str = ""
    undo_link: str | None = None


@dataclass(frozen=True)
class ChangeLine:
    op: str
    model: str
    text: str
    link: str | None
    restore_link: str | None = None


@dataclass(frozen=True)
class EntryView:
    date: str
    iso: str
    actor: str
    kind: str
    source: str
    summary: str
    changes: list[ChangeView]
    lines: list[ChangeLine]
    more: int
    action_id: int = 0
    ref_link: str | None = None
    unreadable: bool = False


def _quote(value: str) -> str:
    return repr(value[:50]) + ("…" if len(value) > 50 else "")


def page_number(request: Request) -> int:
    params: dict[str, str] = {}
    for name, value in request.query_params.multi_items():
        if name in params:
            raise BadRequest(f"parameter {name[:50]!r} is given more than once")
        params[name] = value
    page = 1
    for name, value in params.items():
        if name != "p":
            raise BadRequest(f"unknown parameter {_quote(name)}")
        page = parse_page(value, PER_PAGE, MAX_OFFSET)
    return page


def _shown(text: str) -> Shown:
    return Shown(text[:SHOWN_LIMIT], text, len(text) > SHOWN_LIMIT)


def _when(moment: Any, zone: tzinfo) -> tuple[str, str]:
    if not isinstance(moment, datetime):
        text = printable_line(moment)
        return text, text
    aware = moment.replace(tzinfo=UTC) if moment.tzinfo is None else moment
    local = aware.astimezone(zone)
    return minute_text(local), local.isoformat()


def _row_view(row: DiffRow) -> RowView:
    return RowView(row.label, row.removed, row.sensitive, _shown(row.old), _shown(row.new))


_UNDO_KINDS = {"revert": "update", "restore": "create"}


def undo_reference(entry: HistoryEntry) -> tuple[str, int, Any] | None:
    meta = entry.meta if isinstance(entry.meta, dict) else {}
    if entry.source != "panel":
        return None
    for name, kind in _UNDO_KINDS.items():
        reference = meta.get(name)
        if entry.kind != kind or not isinstance(reference, dict):
            continue
        action = reference.get("action")
        if isinstance(action, int) and not isinstance(action, bool) and action > 0:
            return name, action, reference.get("at")
    return None


def _undo_summary(name: str, action: int, at: Any, zone: tzinfo) -> str:
    moment = None
    if isinstance(at, str):
        try:
            moment = datetime.fromisoformat(at)
        except ValueError:
            moment = None
    when = f" of {_when(moment, zone)[0]}" if isinstance(moment, datetime) else ""
    if name == "revert":
        return f"Reverts the change of action #{action}{when}."
    return f"Restores what action #{action}{when} deleted."


def _entry(
    entry: HistoryEntry,
    changes: list[ChangeView],
    lines: list[ChangeLine],
    more: int,
    zone: tzinfo,
    summary: str | None = None,
    ref_link: str | None = None,
) -> EntryView:
    date, iso = _when(entry.created_at, zone)
    kind = printable_line(entry.kind)
    undo = undo_reference(entry)
    if undo is not None:
        kind = undo[0]
        if summary is None and not entry.summary:
            summary = _undo_summary(*undo, zone)
    return EntryView(
        date=date,
        iso=iso,
        actor=printable_line(entry.actor_repr),
        kind=kind,
        source=printable_line(entry.source),
        summary=printable_line(entry.summary or "") if summary is None else summary,
        changes=changes,
        lines=lines,
        more=more,
        action_id=entry.action_id,
        ref_link=ref_link,
        unreadable=entry.unreadable,
    )


def _change_view(
    entry: HistoryEntry,
    change: ChangeRecord,
    admin: BoundAdmin,
    zone: tzinfo,
    names: LinkNames,
    undo: tuple[str, str | None] = ("", None),
) -> ChangeView:
    op = printable_line(change.op)
    note = f"This object was {_PAST.get(change.op, op)} by this action." if change.op != entry.kind else ""
    shown = names.redact(change, {info.name: info for info in admin.fields})
    rendered = render_change(shown, admin.fields, zone) + linked_from_rows(shown, names.source_label)
    rows = [_row_view(row) for row in rendered]
    return ChangeView(op, note, rows, undo[0], undo[1])


def single_change(entry: HistoryEntry, key: str, object_pk: str, op: str) -> ChangeRecord | None:
    found = [
        change
        for change in entry.changes
        if change.model_key == key and change.object_pk == object_pk and change.op == op
    ]
    if len(found) != 1 or (key, object_pk, op) in entry.repeated:
        return None
    return found[0]


def shown_total(entry: HistoryEntry) -> int:
    total = len(entry.changes) if entry.total is None else entry.total
    return total - sum(1 for change in entry.changes if related_only(change))


def own_save(admin: BoundAdmin) -> bool:
    return type(admin.options).save_model is not ModelAdmin.save_model


def may_restore(request: Request, admin: BoundAdmin | None) -> bool:
    if admin is None or _object_dependent_view(admin) or own_save(admin):
        return False
    return admin.options.has_view_permission(request) and admin.options.has_add_permission(request)


def _undo_link(
    request: Request, entry: HistoryEntry, change: ChangeRecord, key: str, pk: Any, revert: bool, restore: bool
) -> tuple[str, str | None]:
    if entry.unreadable or single_change(entry, change.model_key, change.object_pk, change.op) is not change:
        return "", None
    if change.op == "update" and revert:
        return "Revert", url(request, "m", key, pk, "history", entry.action_id, "revert")
    if change.op == "delete" and restore:
        return "Restore", url(request, "m", key, pk, "history", entry.action_id, "restore")
    return "", None


LOADED, GONE, UNLOADABLE = "loaded", "gone", "unloadable"


async def _load(request: Request, admin: BoundAdmin, pk: Any) -> tuple[str, Any | None]:
    query = scoped_query(admin, [pk], request)
    try:
        rows = await ctx_of(request).adapter.query(admin.info.model, query, 0, 1)
    except Exception as exc:
        logger.warning("could not load a %s row for its history page: %s", admin.info.key, type(exc).__name__)
        return UNLOADABLE, None
    return (LOADED, rows[0]) if rows else (GONE, None)


def _object_dependent_view(admin: BoundAdmin) -> bool:
    return object_dependent(admin)


def _may_see(request: Request, admin: BoundAdmin, obj: Any) -> bool:
    options = admin.options
    return options.has_change_permission(request, obj) or options.has_view_permission(request, obj)


def _live_text(request: Request, admin: BoundAdmin, obj: Any) -> str | None:
    try:
        return printable_line(ctx_of(request).adapter.repr_of(obj))
    except Exception as exc:
        logger.warning("could not get the display text of a %s row: %s", admin.info.key, type(exc).__name__)
        return None


def _pages(request: Request, page: int, has_next: bool, *parts: Any) -> dict[str, str | None]:
    return {
        "prev_link": url(request, *parts, p=page - 1 if page > 2 else None) if page > 1 else None,
        "next_link": url(request, *parts, p=page + 1) if has_next and page < last_page(PER_PAGE, MAX_OFFSET) else None,
    }


async def history_page(request: Request, key: str, raw_pk: str) -> Response:
    ctx = ctx_of(request)
    admin = get_admin(request, key)
    page = page_number(request)
    try:
        pk = parse_key(request, admin, raw_pk)
    except ValueError:
        raise HTTPException(404) from None
    state, obj = await _load(request, admin, pk)
    if state == LOADED and not _may_see(request, admin, obj):
        raise HTTPException(404)
    if state != LOADED and _object_dependent_view(admin):
        raise HTTPException(404)
    object_pk = str(pk)
    found = await ctx.adapter.history.object_history(admin.info.key, object_pk, (page - 1) * PER_PAGE, PER_PAGE + 1)
    entries = found[:PER_PAGE]
    zone = ctx.site.zone
    revert = state == LOADED and admin.options.has_change_permission(request, obj)
    restore = state == GONE and may_restore(request, admin)
    shown = {entry.action_id for entry in entries}
    names = LinkNames(request)
    by_name = {info.name: info for info in admin.fields}
    await names.prepare([(change, by_name) for entry in entries for change in entry.changes])
    views = []
    visible = _Visible(request)
    inline_ids = [entry.action_id for entry in entries if inline_of(entry, key, object_pk)]
    saves = await ctx.adapter.history.actions(inline_ids, CHANGE_LINES + 1, skip=(key, object_pk))
    related = {save.action_id: save for save in saves}
    for entry in entries:
        changes = [
            _change_view(
                entry, change, admin, zone, names, _undo_link(request, entry, change, key, pk, revert, restore)
            )
            for change in entry.changes
            if not related_only(change)
        ]
        lines, more = _related_lines(request, related.get(entry.action_id), visible)
        undo = undo_reference(entry)
        ref_link = f"#action-{undo[1]}" if undo is not None and undo[1] in shown else None
        views.append(_entry(entry, changes, lines, more, zone, ref_link=ref_link))
    stored_reprs = [change.object_repr for entry in entries for change in entry.changes if change.object_repr]
    object_text = _live_text(request, admin, obj) if state == LOADED else None
    if object_text is None:
        object_text = printable_line(stored_reprs[0]) if stored_reprs else f"#{printable_line(object_pk)}"
    return render(
        request,
        "history.html",
        admin=admin,
        key=key,
        object_key=printable_line(object_pk),
        object_text=object_text,
        object_state=state,
        object_link=url(request, "m", key, pk, "") if state == LOADED else None,
        entries=views,
        page=page,
        zone=ctx.site.zone_name,
        **_pages(request, page, len(found) > PER_PAGE, "m", key, pk, "history"),
    )


def inline_of(entry: HistoryEntry, key: str, object_pk: str) -> bool:
    meta = entry.meta if isinstance(entry.meta, dict) else {}
    marker = meta.get("inline")
    return (
        entry.source == "panel"
        and isinstance(marker, dict)
        and marker.get("model") == key
        and marker.get("pk") == object_pk
    )


def _related_lines(request: Request, save: HistoryEntry | None, visible: "_Visible") -> tuple[list[ChangeLine], int]:
    if save is None:
        return [], 0
    related = [change for change in save.changes if not related_only(change)]
    lines = [_line(request, save, change, visible, set()) for change in related[:CHANGE_LINES]]
    return lines, max(shown_total(save) - CHANGE_LINES, 0)


class _Visible:
    def __init__(self, request: Request) -> None:
        self.request = request
        self.admins: dict[str, BoundAdmin | None] = {}

    def __call__(self, model_key: str) -> BoundAdmin | None:
        if model_key not in self.admins:
            try:
                admin = ctx_of(self.request).site.get(model_key)
            except KeyError:
                admin = None
            if admin is not None and not admin.options.has_view_permission(self.request):
                admin = None
            self.admins[model_key] = admin
        return self.admins[model_key]


def _line(
    request: Request, entry: HistoryEntry, change: ChangeRecord, visible: _Visible, gone: set[tuple[str, str]]
) -> ChangeLine:
    op = printable_line(change.op)
    object_pk = printable_line(change.object_pk)
    admin = visible(change.model_key) if isinstance(change.model_key, str) else None
    if admin is None:
        return ChangeLine(op, printable_line(change.model_key), f"#{object_pk}", None)
    text = printable_line(change.object_repr) if change.object_repr else f"#{object_pk}"
    restore_link = None
    unique = single_change(entry, change.model_key, change.object_pk, "delete") is change
    restorable = change.op == "delete" and unique and not entry.unreadable
    if restorable and (change.model_key, change.object_pk) in gone:
        restore_link = url(request, "m", change.model_key, change.object_pk, "history", entry.action_id, "restore")
    link = url(request, "m", change.model_key, change.object_pk, "history")
    return ChangeLine(op, admin.label, text, link, restore_link)


async def _gone(
    request: Request, entries: list[HistoryEntry], line_limit: int, visible: _Visible
) -> set[tuple[str, str]]:
    wanted: dict[str, list[str]] = {}
    for entry in entries:
        if entry.unreadable:
            continue
        for change in [change for change in entry.changes if not related_only(change)][:line_limit]:
            if change.op != "delete" or not isinstance(change.model_key, str) or not isinstance(change.object_pk, str):
                continue
            if may_restore(request, visible(change.model_key)):
                wanted.setdefault(change.model_key, []).append(change.object_pk)
    adapter = ctx_of(request).adapter
    gone = set()
    for model_key, texts in wanted.items():
        admin = visible(model_key)
        keys = {}
        for text in dict.fromkeys(texts):
            try:
                keys[text] = parse_key(request, admin, text)
            except ValueError:
                continue
        if not keys:
            continue
        query = Query(filters=[Filter(admin.pk.name, "in", list(keys.values()))], search=[], ordering=[], joins=[])
        try:
            rows = await adapter.query(admin.info.model, query, 0, len(keys))
        except RejectedValue:
            continue
        present = {adapter.pk_of(row) for row in rows}
        gone.update((model_key, text) for text, key in keys.items() if key not in present)
    return gone


def _count(value: Any) -> int | None:
    return value if isinstance(value, int) and not isinstance(value, bool) and value >= 0 else None


def _rows(count: int) -> str:
    return "1 row" if count == 1 else f"{count} rows"


def _query_text(value: Any) -> str:
    if not isinstance(value, list):
        return ""
    pairs = []
    for pair in value:
        if not (isinstance(pair, list) and len(pair) == 2 and all(isinstance(part, str) for part in pair)):
            return ""
        pairs.append(f"{pair[0]}={pair[1]}")
    text = printable_line("&".join(pairs))
    return text if len(text) <= QUERY_LIMIT else text[: QUERY_LIMIT - 1] + "…"


def _export_summary(meta: dict, visible: _Visible) -> str:
    failed = meta.get("state") == "failed"
    verb = "failed" if failed else "started"
    model_key = meta.get("model")
    if not isinstance(model_key, str):
        return f"Export {verb}"
    admin = visible(model_key)
    if admin is None:
        return f"Export of {printable_line(model_key)} {verb}"
    label = printable_line(admin.label_plural)
    rows, sent = _count(meta.get("rows")), _count(meta.get("sent"))
    if failed:
        text = f"Export of {label} failed" + (f" after {sent} of {_rows(rows)}" if None not in (rows, sent) else "")
    elif rows is None:
        text = f"Export of {label} started"
    else:
        text = f"Export of {_rows(rows)} of {label} started"
    query = _query_text(meta.get("query"))
    return f"{text} ({query})" if query else text


async def _recent_views(
    request: Request, entries: list[HistoryEntry], line_limit: int, restore_links: bool = False
) -> list[Any]:
    visible = _Visible(request)
    zone = ctx_of(request).site.zone
    gone = await _gone(request, entries, line_limit, visible) if restore_links else set()
    views = []
    for entry in entries:
        shown = [change for change in entry.changes if not related_only(change)]
        lines = [_line(request, entry, change, visible, gone) for change in shown[:line_limit]]
        summary = None
        if entry.kind == "export" and entry.source == "panel":
            summary = _export_summary(entry.meta if isinstance(entry.meta, dict) else {}, visible)
        views.append(_entry(entry, [], lines, max(shown_total(entry) - line_limit, 0), zone, summary))
    return views


async def recent_entries(request: Request, limit: int) -> list[Any]:
    found = await ctx_of(request).adapter.history.recent(0, limit, per_action=HOME_CHANGE_LINES + 1)
    return await _recent_views(request, found, HOME_CHANGE_LINES)


@router.get("/history")
async def recent_page(request: Request) -> Response:
    ctx = ctx_of(request)
    page = page_number(request)
    found = await ctx.adapter.history.recent((page - 1) * PER_PAGE, PER_PAGE + 1, per_action=CHANGE_LINES + 1)
    views = await _recent_views(request, found[:PER_PAGE], CHANGE_LINES, restore_links=True)
    return render(
        request,
        "recent.html",
        entries=views,
        page=page,
        zone=ctx.site.zone_name,
        **_pages(request, page, len(found) > PER_PAGE, "history"),
    )
