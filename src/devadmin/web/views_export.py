import logging
import re
from collections.abc import AsyncIterator
from datetime import datetime
from typing import Any
from urllib.parse import urlencode

from starlette.exceptions import HTTPException
from starlette.requests import Request
from starlette.responses import RedirectResponse, Response, StreamingResponse

from devadmin.core.binding import BoundAdmin
from devadmin.core.export import ExportFailed, TooManyRows, export_chunks, plan_export
from devadmin.core.listing import parse_list_params
from devadmin.history.records import ActionRecord
from devadmin.history.render import printable_line
from devadmin.web.deps import client_address, ctx_of, get_admin, set_flash, url
from devadmin.web.views_list import single_values

logger = logging.getLogger("devadmin")

QUERY_LIMIT = 500
SLUG_LIMIT = 60
_ACTOR_REPR_LENGTH = 255
_SLUG = re.compile(r"[^a-z0-9]+")


def _bounded(text: str) -> str:
    return text if len(text) <= QUERY_LIMIT else text[: QUERY_LIMIT - 1] + "…"


def _slug(text: str) -> str:
    return _SLUG.sub("-", text.lower())[:SLUG_LIMIT].strip("-")


def _filename(admin: BoundAdmin, moment: datetime) -> str:
    stem = _slug(admin.label_plural) or _slug(admin.info.name) or "export"
    return f"{stem}-{moment.strftime('%Y%m%d-%H%M%S')}.csv"


def _rows(count: int) -> str:
    return "1 row" if count == 1 else f"{count:,} rows".replace(",", " ")


async def _record(request: Request, admin: BoundAdmin, key: str, total: int, params: dict[str, str]) -> None:
    ctx = ctx_of(request)
    adapter = ctx.adapter
    readable = _bounded(printable_line("&".join(f"{name}={value}" for name, value in params.items())))
    summary = f"Exported {_rows(total)} of {printable_line(admin.label_plural)}"
    action = ActionRecord(
        actor_id=str(adapter.pk_of(ctx.actor)),
        actor_repr=adapter.repr_of(ctx.actor)[:_ACTOR_REPR_LENGTH],
        kind="export",
        summary=f"{summary} ({readable})" if readable else summary,
        source="panel",
        ip=client_address(request),
        meta={"model": key, "rows": total, "query": _bounded(printable_line(urlencode(params)))},
    )
    await adapter.history.insert(action, [])


async def _encoded(chunks: AsyncIterator[str], key: str) -> AsyncIterator[bytes]:
    try:
        async for chunk in chunks:
            yield chunk.encode("utf-8", "replace")
    except Exception:
        logger.exception("the CSV export of %s failed part-way; the download was cut off", key)
        raise ExportFailed(f"the CSV export of {key} failed part-way") from None


async def export_page(request: Request, key: str) -> Response:
    ctx = ctx_of(request)
    admin = get_admin(request, key)
    if not admin.export:
        raise HTTPException(404)
    raw = single_values(request)
    params = parse_list_params(admin, raw)
    kept = {name: value for name, value in raw.items() if value != "" and name != "p"}
    limit = ctx.config.max_export_rows
    try:
        query, total = await plan_export(admin, ctx.adapter, params, request, limit)
    except TooManyRows:
        response = RedirectResponse(url(request, "m", key, "", **kept), status_code=303)
        set_flash(
            response,
            request,
            f"The export was not made: it would have more than {_rows(limit)}."
            " Narrow the search or the filters and try again.",
        )
        return response
    await _record(request, admin, key, total, kept)
    zone = ctx.site.zone
    headers: dict[str, Any] = {
        "Content-Disposition": f'attachment; filename="{_filename(admin, datetime.now(zone))}"',
        "Cache-Control": "no-store",
    }
    return StreamingResponse(
        _encoded(export_chunks(admin, ctx.adapter, query, total, zone), key),
        media_type="text/csv; charset=utf-8",
        headers=headers,
    )
