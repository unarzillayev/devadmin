import inspect
import logging
import math
import re
from collections.abc import Awaitable, Callable, Mapping
from dataclasses import dataclass, field as dataclass_field
from datetime import UTC, date, datetime, tzinfo
from decimal import Decimal
from enum import Enum
from typing import Any

from devadmin.adapters.base import Adapter, FieldInfo, FieldType, Filter, Order, Query, RejectedValue
from devadmin.core.binding import BoundAdmin, Column, SearchEntry
from devadmin.core.options import SimpleFilter
from devadmin.core.values import parse_scalar

logger = logging.getLogger("devadmin")

_MAX_OFFSET = 10_000
_MAX_SEARCH_LENGTH = 200
_MAX_SEARCH_WORDS = 10
_QUOTE_LIMIT = 50
_CELL_LIMIT = 80
_NULL = "null"
_ERROR = "(error)"
_EMPTY = "-"
REJECTED_VALUE = "invalid filter or search value"
_PAGE = re.compile(r"[0-9]{1,9}")
_ORDER_ENTRY = re.compile(r"(-?)([0-9]{1,4})")
_WORD = re.compile(r'"([^"]*)"|\S+')
_TEXT = frozenset({FieldType.STR, FieldType.TEXT})
_TEXT_SEARCH = {"startswith": "istartswith", "contains": "icontains"}


class BadRequest(Exception):
    pass


@dataclass
class ListParams:
    search: str
    page: int
    ordering: list[tuple[int, bool]]
    filters: dict[str, str]


@dataclass(frozen=True)
class Cell:
    text: str
    boolean: bool | None
    link: bool
    zoned: bool = dataclass_field(default=False, compare=False)


@dataclass
class PageInfo:
    page: int
    per_page: int
    total: int | None
    approximate: int | None
    has_next: bool
    pages: int | None
    at_least: int | None = None


@dataclass
class ListResult:
    rows: list[Any]
    cells: list[list[Cell]]
    page: PageInfo

    @property
    def zoned(self) -> bool:
        return any(cell.zoned for row in self.cells for cell in row)


def _quote(value: str) -> str:
    return repr(value[:_QUOTE_LIMIT]) + ("…" if len(value) > _QUOTE_LIMIT else "")


def _invalid(name: str, raw: str, reason: str = "is not a valid value") -> BadRequest:
    return BadRequest(f"parameter {_quote(name)}: {_quote(raw)} {reason}")


def _check_text(name: str, raw: str) -> str:
    if "\x00" in raw:
        raise _invalid(name, raw, "contains a NUL character")
    try:
        raw.encode("utf-8")
    except UnicodeEncodeError:
        raise _invalid(name, raw, "is not valid text") from None
    return raw


def parse_list_params(admin: BoundAdmin, params: Mapping[str, str]) -> ListParams:
    result = ListParams(search="", page=1, ordering=[], filters={})
    for name, value in params.items():
        if name == "q":
            result.search = _check_search(admin, value.strip())
        elif name == "p":
            result.page = _page(admin, value)
        elif name == "o":
            result.ordering = _parse_ordering(admin, value)
        elif name in admin.filters:
            if _check_text(name, value) != "":
                target = admin.filters[name]
                if isinstance(target, FieldInfo):
                    _field_filter(admin, name, target, value)
                result.filters[name] = value
        else:
            raise BadRequest(f"unknown parameter {_quote(name)}")
    return result


def _check_search(admin: BoundAdmin, text: str) -> str:
    if not text:
        return text
    _check_text("q", text)
    if not admin.search_entries:
        raise BadRequest("parameter 'q': this list has no search fields")
    if len(text) > _MAX_SEARCH_LENGTH:
        raise _invalid("q", text, f"is longer than {_MAX_SEARCH_LENGTH} characters")
    if len(_words(text)) > _MAX_SEARCH_WORDS:
        raise _invalid("q", text, f"has more than {_MAX_SEARCH_WORDS} words")
    return text


def parse_page(raw: str, per_page: int, max_offset: int | None = None) -> int:
    if raw == "":
        return 1
    if _PAGE.fullmatch(raw) is None:
        raise _invalid("p", raw, "is not a page number")
    return _checked_page(int(raw), per_page, max_offset)


def _page(admin: BoundAdmin, raw: str) -> int:
    return parse_page(raw, admin.list_per_page)


def _checked_page(page: int, per_page: int, max_offset: int | None = None) -> int:
    if page < 1:
        raise _invalid("p", str(page), "is not a page number")
    if page > last_page(per_page, max_offset):
        if max_offset is not None:
            raise _invalid("p", str(page), f"starts beyond row {max_offset}")
        reason = f"starts beyond row {_MAX_OFFSET}; narrow the search or the filters to reach later rows"
        raise _invalid("p", str(page), reason)
    return page


def last_page(per_page: int, max_offset: int | None = None) -> int:
    return (_MAX_OFFSET if max_offset is None else max_offset) // per_page + 1


def _check_page(admin: BoundAdmin, page: int) -> int:
    return _checked_page(page, admin.list_per_page)


def _parse_ordering(admin: BoundAdmin, raw: str) -> list[tuple[int, bool]]:
    if raw == "":
        return []
    ordering: list[tuple[int, bool]] = []
    for entry in raw.split("."):
        match = _ORDER_ENTRY.fullmatch(entry)
        if match is None:
            raise _invalid("o", entry, "is not a column number")
        ordering.append((int(match[2]), match[1] == "-"))
    _check_ordering(admin, ordering)
    return ordering


def _check_ordering(admin: BoundAdmin, ordering: list[tuple[int, bool]]) -> None:
    seen: set[int] = set()
    for index, _ in ordering:
        if not 1 <= index <= len(admin.list_columns):
            raise BadRequest(f"parameter 'o': there is no column {index}")
        if index in seen:
            raise BadRequest(f"parameter 'o': column {index} is given twice")
        if admin.list_columns[index - 1].sortable_path is None:
            raise BadRequest(f"parameter 'o': column {index} cannot be sorted")
        seen.add(index)


def build_query(admin: BoundAdmin, params: ListParams, request: Any) -> Query:
    filters = list(admin.options.get_queryset_filters(request))
    for name, raw in params.filters.items():
        target = admin.filters.get(name)
        if target is None:
            raise BadRequest(f"unknown parameter {_quote(name)}")
        _check_text(name, raw)
        if isinstance(target, SimpleFilter):
            filters.extend(_simple_filter(name, target, raw, request))
        else:
            filters.append(_field_filter(admin, name, target, raw))
    return Query(
        filters=filters,
        search=_search(admin, _check_search(admin, params.search.strip())),
        ordering=_ordering(admin, params.ordering),
        joins=_joins(admin),
    )


def scoped_query(admin: BoundAdmin, pks: list[Any], request: Any) -> Query:
    standing = build_query(admin, ListParams(search="", page=1, ordering=[], filters={}), request)
    filters = [*standing.filters, Filter(admin.pk.name, "in", list(pks))]
    return Query(filters=filters, search=[], ordering=[], joins=[])


async def scoped_rows(admin: BoundAdmin, adapter: Adapter, pks: list[Any], request: Any) -> list[Any]:
    query = scoped_query(admin, pks, request)
    try:
        return await adapter.query(admin.info.model, query, 0, len(pks))
    except RejectedValue:
        raise BadRequest(REJECTED_VALUE) from None


def _field_filter(admin: BoundAdmin, name: str, field: FieldInfo, raw: str) -> Filter:
    if field.type is FieldType.BOOL:
        if raw not in ("1", "0"):
            raise _invalid(name, raw, "must be 1 or 0")
        return Filter(field.name, "eq", raw == "1")
    if field.type is FieldType.ENUM:
        for value, _ in field.choices or []:
            if str(value) == raw:
                return Filter(field.name, "eq", value)
        raise _invalid(name, raw)
    if raw == _NULL and field.nullable:
        return Filter(field.name, "isnull", True)
    key = admin.filter_targets.get(name)
    if key is None:
        raise _invalid(name, raw)
    try:
        return Filter(field.name, "eq", parse_scalar(key, raw))
    except ValueError:
        raise _invalid(name, raw) from None


def _simple_filter(name: str, target: SimpleFilter, raw: str, request: Any) -> list[Filter]:
    if all(str(value) != raw for value, _ in target.lookups(request)):
        raise _invalid(name, raw)
    return list(target.filters(raw))


def _words(text: str) -> list[str]:
    words = []
    for match in _WORD.finditer(text):
        word = match[0] if match[1] is None else match[1].strip()
        if word:
            words.append(word)
    return words


def _search(admin: BoundAdmin, text: str) -> list[list[Filter]]:
    groups = []
    for word in _words(text):
        group = [flt for entry in admin.search_entries if (flt := _search_filter(entry, word)) is not None]
        groups.append(group or [Filter(admin.pk.name, "in", [])])
    return groups


def _search_filter(entry: SearchEntry, word: str) -> Filter | None:
    if entry.mode != "exact":
        return Filter(entry.path, _TEXT_SEARCH[entry.mode], word)
    if entry.field.type in _TEXT:
        return Filter(entry.path, "iexact", word)
    try:
        return Filter(entry.path, "eq", parse_scalar(entry.value_field, word))
    except ValueError:
        return None


def _ordering(admin: BoundAdmin, explicit: list[tuple[int, bool]]) -> list[Order]:
    _check_ordering(admin, explicit)
    if explicit:
        orders = [Order(admin.list_columns[index - 1].sortable_path, descending) for index, descending in explicit]
    else:
        orders = list(admin.ordering)
    if all(order.path != admin.pk.name for order in orders):
        orders.append(Order(admin.pk.name, True))
    return orders


def _joins(admin: BoundAdmin) -> list[str]:
    paths = []
    for column in admin.list_columns:
        if column.field is None:
            continue
        if column.field.type is FieldType.FK:
            paths.append(column.name)
        elif column.kind == "path":
            paths.append(column.name.rsplit("__", 1)[0])
    unique = list(dict.fromkeys([*paths, *admin.select_related]))
    return [path for path in unique if not any(other.startswith(path + "__") for other in unique)]


async def run_list(
    admin: BoundAdmin, adapter: Adapter, params: ListParams, request: Any, threshold: int, zone: tzinfo = UTC
) -> ListResult:
    page = _check_page(admin, params.page)
    query = build_query(admin, params, request)
    model = admin.info.model
    per_page = admin.list_per_page
    try:
        fetched = await adapter.query(model, query, (page - 1) * per_page, per_page + 1)
        total, approximate, at_least = await _count(adapter, model, query, threshold)
    except RejectedValue:
        raise BadRequest(REJECTED_VALUE) from None
    rows = fetched[:per_page]
    pages = None if total is None else max(1, math.ceil(total / per_page))
    models = {info.key: info.model for info in adapter.list_models()}
    readers = [_reader(admin, models, column, zone) for column in admin.list_columns]
    cells = [[await read(adapter, row) for read in readers] for row in rows]
    return ListResult(
        rows=rows,
        cells=cells,
        page=PageInfo(
            page, per_page, total, approximate, len(fetched) > per_page and page < last_page(per_page), pages, at_least
        ),
    )


async def _count(
    adapter: Adapter, model: Any, query: Query, threshold: int
) -> tuple[int | None, int | None, int | None]:
    if not query.filters and not query.search:
        estimate = await adapter.estimate_count(model)
        if estimate is not None and estimate > threshold:
            return None, estimate, None
        return await adapter.count(model, query), None, None
    found = await adapter.count_up_to(model, query, threshold + 1)
    if found > threshold:
        return None, None, threshold
    return found, None, None


_Reader = Callable[[Adapter, Any], Awaitable[Cell]]
ValueReader = Callable[[Adapter, Any], Awaitable[tuple[Any, FieldInfo | None]]]


def value_reader(admin: BoundAdmin, models: Mapping[str, Any], column: Column) -> ValueReader:
    if column.kind == "method":
        method = getattr(admin.options, column.name)

        async def read_method(adapter: Adapter, row: Any) -> tuple[Any, FieldInfo | None]:
            value = method(row)
            if inspect.isawaitable(value):
                value = await value
            return (bool(value) if column.boolean else value), None

        return read_method

    async def read_field(adapter: Adapter, row: Any) -> tuple[Any, FieldInfo | None]:
        return _field_value(adapter, models, column, row)

    return read_field


def _reader(admin: BoundAdmin, models: Mapping[str, Any], column: Column, zone: tzinfo) -> _Reader:
    link = column.name in admin.link_columns
    read = value_reader(admin, models, column)

    async def read_cell(adapter: Adapter, row: Any) -> Cell:
        try:
            return _cell(*await read(adapter, row), link, zone)
        except Exception:
            logger.exception("list column %r of %s failed", column.name, admin.info.key)
            return Cell(_ERROR, None, link)

    return read_cell


def _field_value(
    adapter: Adapter, models: Mapping[str, Any], column: Column, row: Any
) -> tuple[Any, FieldInfo | None]:
    current = row
    for hop in column.hops:
        related = getattr(current, hop.name)
        if related is None:
            return None, None
        if not _is_loaded(models, hop, related):
            return adapter.to_dict(current).get(hop.column), None
        current = related
    field = column.field
    value = getattr(current, field.name)
    if field.type is not FieldType.FK:
        return value, field
    if not _is_loaded(models, field, value):
        return adapter.to_dict(current).get(field.column), None
    return None if value is None else adapter.repr_of(value), None


def _is_loaded(models: Mapping[str, Any], field: FieldInfo, value: Any) -> bool:
    return value is None or isinstance(value, models[field.relation.target])


def _cell(value: Any, field: FieldInfo | None, link: bool, zone: tzinfo) -> Cell:
    if value is None:
        return Cell(_EMPTY, None, link)
    if isinstance(value, bool):
        return Cell("", value, link)
    text = display_text(value, field, zone)
    if len(text) > _CELL_LIMIT:
        text = text[: _CELL_LIMIT - 1] + "…"
    zoned = isinstance(value, datetime) and value.tzinfo is not None and _in_zone(value, zone) is not None
    return Cell(text, None, link, zoned)


def minute_text(value: datetime) -> str:
    return f"{value.year:04d}-{value.month:02d}-{value.day:02d} {value.hour:02d}:{value.minute:02d}"


def _in_zone(value: datetime, zone: tzinfo) -> datetime | None:
    try:
        return value.astimezone(zone)
    except OverflowError:
        return None


def display_text(value: Any, field: FieldInfo | None, zone: tzinfo, iso: bool = False) -> str:
    if field is not None and field.choices:
        for choice, label in field.choices:
            if choice == value:
                return label
    if isinstance(value, Enum):
        return value.name
    if isinstance(value, datetime):
        suffix = ""
        if value.tzinfo is not None:
            local = _in_zone(value, zone)
            if local is None:
                utc = _in_zone(value, UTC)
                suffix = " UTC" if utc is not None else f" UTC{value.strftime('%:z')}"
                local = utc or value
            value = local
        return value.isoformat() if iso else minute_text(value) + suffix
    if isinstance(value, date):
        return value.isoformat()
    if isinstance(value, Decimal):
        return format(value, "f")
    return str(value)
