import csv
import io
import logging
import re
from collections.abc import AsyncIterator, Awaitable, Callable
from datetime import tzinfo
from decimal import Decimal
from typing import Any

from devadmin.adapters.base import Adapter, FieldInfo, Query, RejectedValue
from devadmin.core.binding import BoundAdmin
from devadmin.core.listing import (
    REJECTED_VALUE,
    BadRequest,
    ListParams,
    ValueReader,
    build_query,
    display_text,
    value_reader,
)

logger = logging.getLogger("devadmin")

EXPORT_BATCH = 1000
BOM = "\ufeff"
_ERROR = "(error)"
_FORMULA_STARTS = ("=", "+", "-", "@", "\t", "\r")
_NUMBER = re.compile(r"-?[0-9]+(\.[0-9]+)?([eE][+-]?[0-9]+)?")


class TooManyRows(Exception):
    def __init__(self, limit: int) -> None:
        super().__init__(f"more than {limit} rows")
        self.limit = limit


class ExportFailed(Exception):
    pass


def guarded(text: str, numeric: bool = False) -> str:
    if not text.startswith(_FORMULA_STARTS):
        return text
    if numeric and _NUMBER.fullmatch(text):
        return text
    return "'" + text


def cell_text(value: Any, field: FieldInfo | None, zone: tzinfo) -> str:
    if value is None:
        return ""
    if isinstance(value, bool):
        return "true" if value else "false"
    text = display_text(value, field, zone, iso=True)
    return guarded(text, isinstance(value, (int, float, Decimal)))


async def plan_export(
    admin: BoundAdmin, adapter: Adapter, params: ListParams, request: Any, limit: int
) -> tuple[Query, int]:
    query = build_query(admin, params, request)
    model = admin.info.model
    try:
        if await adapter.query(model, query, limit, 1):
            raise TooManyRows(limit)
        total = await adapter.count(model, query)
    except RejectedValue:
        raise BadRequest(REJECTED_VALUE) from None
    return query, min(total, limit)


def _cell_reader(
    admin: BoundAdmin, read: ValueReader, name: str, zone: tzinfo
) -> Callable[[Adapter, Any], Awaitable[str]]:
    async def read_cell(adapter: Adapter, row: Any) -> str:
        try:
            return cell_text(*await read(adapter, row), zone)
        except Exception:
            logger.exception("export column %r of %s failed", name, admin.info.key)
            return _ERROR

    return read_cell


async def export_chunks(
    admin: BoundAdmin, adapter: Adapter, query: Query, total: int, zone: tzinfo
) -> AsyncIterator[str]:
    models = {info.key: info.model for info in adapter.list_models()}
    readers = [
        _cell_reader(admin, value_reader(admin, models, column), column.name, zone) for column in admin.list_columns
    ]
    buffer = io.StringIO()
    writer = csv.writer(buffer, lineterminator="\r\n")

    def drained() -> str:
        text = buffer.getvalue()
        buffer.seek(0)
        buffer.truncate()
        return text

    writer.writerow([guarded(column.label) for column in admin.list_columns])
    yield BOM + drained()
    offset = 0
    while offset < total:
        limit = min(EXPORT_BATCH, total - offset)
        rows = await adapter.query(admin.info.model, query, offset, limit)
        for row in rows:
            writer.writerow([await read(adapter, row) for read in readers])
        yield drained()
        if len(rows) < limit:
            return
        offset += limit
