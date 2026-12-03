from dataclasses import dataclass
from typing import Any
from urllib.parse import urlencode

from fastapi import APIRouter
from starlette.requests import Request
from starlette.responses import Response

from devadmin.adapters.base import FieldInfo, FieldType
from devadmin.core.binding import ActionSpec, BoundAdmin
from devadmin.core.listing import BadRequest, ListParams, last_page, parse_list_params, run_list
from devadmin.web.deps import ctx_of, get_admin, nav_groups, render, search_hint, url
from devadmin.web.views_history import recent_entries

router = APIRouter()

HOME_RECENT = 10

PAGE_WINDOW = 2


@dataclass(frozen=True)
class Option:
    label: str
    link: str
    active: bool


@dataclass(frozen=True)
class FilterView:
    title: str
    options: list[Option]
    current: str | None
    clear: str | None


@dataclass(frozen=True)
class Header:
    label: str
    link: str | None
    direction: str | None


@dataclass(frozen=True)
class Row:
    link: str
    cells: list[Any]
    pk: str


@dataclass(frozen=True)
class ActionChoice:
    name: str
    description: str
    permission: str
    confirm: bool
    spec: ActionSpec | None


DELETE_SELECTED = "delete_selected"


def permitted(admin: BoundAdmin, permission: str, request: Request, obj: Any = None) -> bool:
    options = admin.options
    if permission == "view":
        return options.has_view_permission(request, obj)
    if permission == "change":
        return options.has_change_permission(request, obj)
    if permission == "delete":
        return not admin.read_only and options.has_delete_permission(request, obj)
    return False


def available_actions(request: Request, admin: BoundAdmin) -> dict[str, ActionChoice]:
    choices = {
        name: ActionChoice(name, spec.description, spec.permission, spec.confirm, spec)
        for name, spec in admin.actions.items()
        if permitted(admin, spec.permission, request)
    }
    if permitted(admin, "delete", request):
        description = f"Delete selected {admin.label_plural.lower()}"
        choices[DELETE_SELECTED] = ActionChoice(DELETE_SELECTED, description, "delete", True, None)
    return choices


class ListLinks:
    def __init__(self, request: Request, key: str, current: dict[str, str]) -> None:
        self.request = request
        self.key = key
        self.current = current

    def build(self, changes: dict[str, str | None], keep_page: bool = False) -> str:
        params = dict(self.current)
        if not keep_page:
            params.pop("p", None)
        for name, value in changes.items():
            if value is None or value == "":
                params.pop(name, None)
            else:
                params[name] = value
        return url(self.request, "m", self.key, "", **params)

    def filter(self, name: str, value: str | None) -> str:
        return self.build({name: value})

    def sort(self, value: str) -> str:
        return self.build({"o": value})

    def page(self, number: int) -> str:
        return self.build({"p": str(number) if number > 1 else None}, keep_page=True)

    def export(self) -> str:
        params = {name: value for name, value in self.current.items() if name != "p"}
        return url(self.request, "m", self.key, "export.csv", **params)

    def hidden_for_search(self) -> list[tuple[str, str]]:
        return [(name, value) for name, value in self.current.items() if name not in ("q", "p")]


def _ordering(admin: BoundAdmin, params: ListParams) -> list[tuple[int, bool]]:
    if params.ordering:
        return params.ordering
    by_path = {column.sortable_path: index for index, column in enumerate(admin.list_columns, 1)}
    derived = []
    for order in admin.ordering:
        index = by_path.get(order.path)
        if index is not None and all(index != seen for seen, _ in derived):
            derived.append((index, order.descending))
    return derived


def _headers(admin: BoundAdmin, params: ListParams, links: ListLinks) -> list[Header]:
    directions = dict(_ordering(admin, params))
    headers = []
    for index, column in enumerate(admin.list_columns, 1):
        if column.sortable_path is None:
            headers.append(Header(column.label, None, None))
            continue
        descending = directions.get(index)
        if descending is None:
            headers.append(Header(column.label, links.sort(str(index)), None))
        else:
            flipped = str(index) if descending else f"-{index}"
            headers.append(Header(column.label, links.sort(flipped), "desc" if descending else "asc"))
    return headers


def _choices(name: str, values: list[tuple[str, str]], current: str | None, links: ListLinks) -> list[Option]:
    options = [Option("All", links.filter(name, None), current is None)]
    options += [Option(label, links.filter(name, value), current == value) for value, label in values]
    return options


def _filters(admin: BoundAdmin, params: ListParams, links: ListLinks, request: Request) -> list[FilterView]:
    views = []
    for name in admin.filter_names:
        target = admin.filters[name]
        current = params.filters.get(name)
        if not isinstance(target, FieldInfo):
            values = [(str(value), str(label)) for value, label in target.lookups(request)]
            views.append(FilterView(target.title, _choices(name, values, current, links), current, None))
        elif target.type is FieldType.BOOL:
            options = _choices(name, [("1", "Yes"), ("0", "No")], current, links)
            views.append(FilterView(target.label, options, current, None))
        elif target.type is FieldType.ENUM:
            values = [(str(value), str(label)) for value, label in target.choices or []]
            views.append(FilterView(target.label, _choices(name, values, current, links), current, None))
        else:
            clear = links.filter(name, None) if current is not None else None
            views.append(FilterView(target.label, [], current, clear))
    return views


def page_numbers(current: int, pages: int | None, last: int | None = None) -> list[int | None]:
    if pages is None:
        return []
    if last is not None:
        pages = min(pages, last)
    wanted = {1, pages, *range(current - PAGE_WINDOW, current + PAGE_WINDOW + 1)}
    numbers: list[int | None] = []
    for number in sorted(n for n in wanted if 1 <= n <= pages):
        if numbers and number - numbers[-1] > 1:
            numbers.append(None)
        numbers.append(number)
    return numbers


def row_count(total: int | None, approximate: int | None, at_least: int | None = None) -> str:
    if at_least is not None:
        return f"more than {at_least:,} rows".replace(",", " ")
    if total is None:
        return f"about {approximate or 0:,} rows".replace(",", " ")
    return "1 row" if total == 1 else f"{total} rows"


def single_values(request: Request) -> dict[str, str]:
    seen: dict[str, str] = {}
    for name, value in request.query_params.multi_items():
        if name in seen:
            raise BadRequest(f"parameter {name[:50]!r} is given more than once")
        seen[name] = value
    return seen


@router.get("/")
async def index(request: Request) -> Response:
    groups = nav_groups(ctx_of(request).groups(request))
    modules = [
        (title, [(admin, not admin.read_only and admin.options.has_add_permission(request)) for admin in admins])
        for title, admins in groups
    ]
    recent = await recent_entries(request, HOME_RECENT)
    zone = ctx_of(request).site.zone_name
    return render(request, "index.html", index_groups=modules, recent=recent, zone=zone, hide_nav=True)


@router.get("/m/{key}/")
async def list_page(request: Request, key: str) -> Response:
    admin = get_admin(request, key)
    return await list_response(request, admin, key, single_values(request))


async def list_response(
    request: Request, admin: BoundAdmin, key: str, raw: dict[str, str], status_code: int = 200, error: str = ""
) -> Response:
    ctx = ctx_of(request)
    params = parse_list_params(admin, raw)
    result = await run_list(admin, ctx.adapter, params, request, ctx.config.exact_count_threshold, ctx.site.zone)
    current = {name: value for name, value in raw.items() if value != ""}
    links = ListLinks(request, key, current)
    rows = []
    for obj, cells in zip(result.rows, result.cells, strict=True):
        pk = ctx.adapter.pk_of(obj)
        rows.append(Row(url(request, "m", key, pk, ""), cells, str(pk)))
    return render(
        request,
        "list.html",
        status_code,
        admin=admin,
        key=key,
        search=params.search,
        search_hint=search_hint(admin),
        narrowed=bool(params.search or params.filters),
        links=links,
        filters=_filters(admin, params, links, request),
        headers=_headers(admin, params, links),
        rows=rows,
        page=result.page,
        page_numbers=page_numbers(result.page.page, result.page.pages, last_page(result.page.per_page)),
        row_count=row_count(result.page.total, result.page.approximate, result.page.at_least),
        can_add=admin.options.has_add_permission(request),
        actions=list(available_actions(request, admin).values()),
        list_query=urlencode(current),
        export_link=links.export() if admin.export else None,
        action_error=error,
        zone=ctx.site.zone_name if result.zoned else None,
    )
