import logging
import re
from collections.abc import AsyncIterator
from datetime import datetime
from typing import Any

from starlette.exceptions import HTTPException
from starlette.requests import Request
from starlette.responses import RedirectResponse, Response, StreamingResponse

from devadmin.core.binding import BoundAdmin
from devadmin.core.export import ExportFailed, TooManyRows, export_chunks, plan_export
from devadmin.core.listing import parse_list_params
from devadmin.history.records import ActionRecord
from devadmin.web.deps import client_address, ctx_of, get_admin, set_flash, url
from devadmin.web.views_list import row_count, single_values

logger = logging.getLogger("devadmin")

SLUG_LIMIT = 60
QUERY_TEXT_LIMIT = 500
QUERY_PAIRS_LIMIT = 50
_ACTOR_REPR_LENGTH = 255
_SLUG = re.compile(r"[^a-z0-9]+")
_ALLOWED_FETCH_SITES = frozenset({"same-origin", "none"})


def _slug(text: str) -> str:
    return _SLUG.sub("-", text.lower())[:SLUG_LIMIT].strip("-")


def _cut(text: str) -> str:
    return text if len(text) <= QUERY_TEXT_LIMIT else text[: QUERY_TEXT_LIMIT - 1] + "…"


def stored_query(params: dict[str, str]) -> list[list[str]]:
    return [[_cut(name), _cut(value)] for name, value in list(params.items())[:QUERY_PAIRS_LIMIT]]


def _filename(admin: BoundAdmin, moment: datetime) -> str:
    stem = _slug(admin.label_plural) or _slug(admin.info.name) or "export"
    return f"{stem}-{moment.strftime('%Y%m%d-%H%M%S')}.csv"


async def _record(request: Request, key: str, meta: dict[str, Any]) -> None:
    ctx = ctx_of(request)
    adapter = ctx.adapter
    action = ActionRecord(
        actor_id=str(adapter.pk_of(ctx.actor)),
        actor_repr=adapter.repr_of(ctx.actor)[:_ACTOR_REPR_LENGTH],
        kind="export",
        summary="",
        source="panel",
        ip=client_address(request),
        meta={"model": key, **meta},
    )
    await adapter.history.insert(action, [])


async def _encoded(
    request: Request, key: str, chunks: AsyncIterator[tuple[str, int]], meta: dict[str, Any]
) -> AsyncIterator[bytes]:
    sent = 0
    try:
        async for chunk, rows in chunks:
            yield chunk.encode("utf-8", "replace")
            sent += rows
    except Exception:
        logger.exception("the CSV export of %s failed part-way; the download was cut off", key)
        try:
            await _record(request, key, {**meta, "state": "failed", "sent": sent})
        except Exception:
            logger.exception("could not record the failed export of %s", key)
        raise ExportFailed(f"the CSV export of {key} failed part-way") from None


def _check_fetch_site(request: Request) -> None:
    site = request.headers.get("sec-fetch-site")
    if site is not None and site not in _ALLOWED_FETCH_SITES:
        raise HTTPException(403)


async def export_page(request: Request, key: str) -> Response:
    ctx = ctx_of(request)
    _check_fetch_site(request)
    admin = get_admin(request, key)
    if not admin.export:
        raise HTTPException(404)
    raw = {name: value for name, value in single_values(request).items() if name != "p"}
    params = parse_list_params(admin, raw)
    kept = {name: value for name, value in raw.items() if value != ""}
    limit = ctx.config.max_export_rows
    try:
        keys, joins = await plan_export(admin, ctx.adapter, params, request, limit)
    except TooManyRows:
        response = RedirectResponse(url(request, "m", key, "", **kept), status_code=303)
        set_flash(
            response,
            request,
            f"The export was not made: it would have more than {row_count(limit, None)}."
            " Narrow the search or the filters and try again.",
        )
        return response
    meta = {"rows": len(keys), "query": stored_query(kept)}
    await _record(request, key, {"state": "started", **meta})
    zone = ctx.site.zone
    headers: dict[str, Any] = {
        "Content-Disposition": f'attachment; filename="{_filename(admin, datetime.now(zone))}"',
        "Cache-Control": "no-store",
    }
    return StreamingResponse(
        _encoded(request, key, export_chunks(admin, ctx.adapter, request, keys, joins, zone), meta),
        media_type="text/csv; charset=utf-8",
        headers=headers,
    )
