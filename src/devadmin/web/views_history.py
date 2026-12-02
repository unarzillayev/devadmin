import logging
from dataclasses import dataclass
from datetime import UTC, datetime, tzinfo
from typing import Any

from fastapi import APIRouter
from starlette.exceptions import HTTPException
from starlette.requests import Request
from starlette.responses import Response

from devadmin.core.binding import BoundAdmin
from devadmin.core.listing import BadRequest, parse_page, scoped_query
from devadmin.core.options import ModelAdmin
from devadmin.history.records import ChangeRecord, HistoryEntry
from devadmin.history.render import DiffRow, printable_line, render_change
from devadmin.web.deps import ctx_of, get_admin, parse_key, render, url

logger = logging.getLogger("devadmin")

router = APIRouter()

PER_PAGE = 50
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


@dataclass(frozen=True)
class ChangeLine:
    op: str
    model: str
    text: str
    link: str | None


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
        page = parse_page(value, PER_PAGE)
    return page


def _shown(text: str) -> Shown:
    return Shown(text[:SHOWN_LIMIT], text, len(text) > SHOWN_LIMIT)


def _when(moment: Any, zone: tzinfo) -> tuple[str, str]:
    if not isinstance(moment, datetime):
        text = printable_line(moment)
        return text, text
    aware = moment.replace(tzinfo=UTC) if moment.tzinfo is None else moment
    local = aware.astimezone(zone)
    return local.strftime("%Y-%m-%d %H:%M"), local.isoformat()


def _row_view(row: DiffRow) -> RowView:
    return RowView(row.label, row.removed, row.sensitive, _shown(row.old), _shown(row.new))


def _entry(
    entry: HistoryEntry,
    changes: list[ChangeView],
    lines: list[ChangeLine],
    more: int,
    zone: tzinfo,
    summary: str | None = None,
) -> EntryView:
    date, iso = _when(entry.created_at, zone)
    return EntryView(
        date=date,
        iso=iso,
        actor=printable_line(entry.actor_repr),
        kind=printable_line(entry.kind),
        source=printable_line(entry.source),
        summary=printable_line(entry.summary or "") if summary is None else summary,
        changes=changes,
        lines=lines,
        more=more,
    )


def _change_view(entry: HistoryEntry, change: ChangeRecord, admin: BoundAdmin, zone: tzinfo) -> ChangeView:
    op = printable_line(change.op)
    note = f"This object was {_PAST.get(change.op, op)} by this action." if change.op != entry.kind else ""
    return ChangeView(op, note, [_row_view(row) for row in render_change(change, admin.fields, zone)])


LOADED, GONE, UNLOADABLE = "loaded", "gone", "unloadable"


async def _load(request: Request, admin: BoundAdmin, pk: Any) -> tuple[str, Any | None]:
    query = scoped_query(admin, [pk], request)
    try:
        rows = await ctx_of(request).adapter.query(admin.info.model, query, 0, 1)
    except Exception as exc:
        logger.warning("could not load a %s row for its history page: %s", admin.info.key, type(exc).__name__)
        return UNLOADABLE, None
    return (LOADED, rows[0]) if rows else (GONE, None)


def _overrides(admin: BoundAdmin, name: str) -> bool:
    options = admin.options
    return getattr(type(options), name) is not getattr(ModelAdmin, name) or name in vars(options)


def _object_dependent_view(admin: BoundAdmin) -> bool:
    return _overrides(admin, "has_view_permission") or _overrides(admin, "get_queryset_filters")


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
        "next_link": url(request, *parts, p=page + 1) if has_next else None,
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
    views = [
        _entry(entry, [_change_view(entry, change, admin, zone) for change in entry.changes], [], 0, zone)
        for entry in entries
    ]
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


def _line(request: Request, change: ChangeRecord, visible: _Visible) -> ChangeLine:
    op = printable_line(change.op)
    object_pk = printable_line(change.object_pk)
    admin = visible(change.model_key) if isinstance(change.model_key, str) else None
    if admin is None:
        return ChangeLine(op, printable_line(change.model_key), f"#{object_pk}", None)
    text = printable_line(change.object_repr) if change.object_repr else f"#{object_pk}"
    return ChangeLine(op, admin.label, text, url(request, "m", change.model_key, change.object_pk, "history"))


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


def _recent_views(request: Request, entries: list[HistoryEntry], line_limit: int) -> list[Any]:
    visible = _Visible(request)
    zone = ctx_of(request).site.zone
    views = []
    for entry in entries:
        lines = [_line(request, change, visible) for change in entry.changes[:line_limit]]
        summary = None
        if entry.kind == "export" and entry.source == "panel":
            summary = _export_summary(entry.meta if isinstance(entry.meta, dict) else {}, visible)
        views.append(_entry(entry, [], lines, max(len(entry.changes) - line_limit, 0), zone, summary))
    return views


async def recent_entries(request: Request, limit: int) -> list[Any]:
    found = await ctx_of(request).adapter.history.recent(0, limit)
    return _recent_views(request, found, HOME_CHANGE_LINES)


@router.get("/history")
async def recent_page(request: Request) -> Response:
    ctx = ctx_of(request)
    page = page_number(request)
    found = await ctx.adapter.history.recent((page - 1) * PER_PAGE, PER_PAGE + 1)
    views = _recent_views(request, found[:PER_PAGE], CHANGE_LINES)
    return render(
        request,
        "recent.html",
        entries=views,
        page=page,
        zone=ctx.site.zone_name,
        **_pages(request, page, len(found) > PER_PAGE, "history"),
    )
