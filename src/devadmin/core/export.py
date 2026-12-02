import csv
import io
import logging
import re
import unicodedata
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
    scoped_query,
    value_reader,
)

logger = logging.getLogger("devadmin")

EXPORT_BATCH = 900
BOM = "\ufeff"
_ERROR = "(error)"
_CONTROL_STARTS = ("\t", "\r")
_FORMULA_CHARACTERS = frozenset("=+-@")
_NUMBER = re.compile(r"-?[0-9]+(\.[0-9]+)?([eE][+-]?[0-9]+)?")


class TooManyRows(Exception):
    def __init__(self, limit: int) -> None:
        super().__init__(f"more than {limit} rows")
        self.limit = limit


class ExportFailed(Exception):
    pass


def _formula_like(text: str) -> bool:
    if text.startswith(_CONTROL_STARTS):
        return True
    stripped = text.lstrip()
    return bool(stripped) and unicodedata.normalize("NFKC", stripped[0])[:1] in _FORMULA_CHARACTERS


def guarded(text: str, numeric: bool = False) -> str:
    if not _formula_like(text):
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
) -> tuple[list[Any], list[str]]:
    query = build_query(admin, params, request)
    try:
        keys = await adapter.query_keys(admin.info.model, query, limit + 1)
    except RejectedValue:
        raise BadRequest(REJECTED_VALUE) from None
    if len(keys) > limit:
        raise TooManyRows(limit)
    return keys, query.joins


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


async def _batch(
    admin: BoundAdmin, adapter: Adapter, request: Any, keys: list[Any], joins: list[str]
) -> list[Any]:
    scoped = scoped_query(admin, keys, request)
    query = Query(filters=scoped.filters, search=[], ordering=[], joins=joins)
    rows = await adapter.query(admin.info.model, query, 0, len(keys))
    position = {key: index for index, key in enumerate(keys)}
    found = [(position[pk], row) for row in rows if (pk := adapter.pk_of(row)) in position]
    return [row for _, row in sorted(found, key=lambda item: item[0])]


async def export_chunks(
    admin: BoundAdmin, adapter: Adapter, request: Any, keys: list[Any], joins: list[str], zone: tzinfo
) -> AsyncIterator[tuple[str, int]]:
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
    yield BOM + drained(), 0
    for start in range(0, len(keys), EXPORT_BATCH):
        rows = await _batch(admin, adapter, request, keys[start : start + EXPORT_BATCH], joins)
        for row in rows:
            writer.writerow([await read(adapter, row) for read in readers])
        yield drained(), len(rows)
