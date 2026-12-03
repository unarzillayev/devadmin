from collections.abc import Callable
from dataclasses import dataclass
from typing import TYPE_CHECKING, Any, Literal, TypeVar

from devadmin.adapters.base import Filter

if TYPE_CHECKING:
    from starlette.requests import Request

F = TypeVar("F", bound=Callable[..., Any])


class ConfigError(Exception):
    pass


@dataclass(frozen=True)
class DisplayOptions:
    label: str | None
    ordering: str | None
    boolean: bool


@dataclass(frozen=True)
class ActionOptions:
    description: str
    confirm: bool
    permission: str
    transactional: bool


def display(*, label: str | None = None, ordering: str | None = None, boolean: bool = False) -> Callable[[F], F]:
    def decorator(function: F) -> F:
        function.devadmin_display = DisplayOptions(label, ordering, boolean)
        return function

    return decorator


def action(
    *,
    description: str,
    confirm: bool = False,
    permission: Literal["view", "change", "delete"] = "change",
    transactional: bool = False,
) -> Callable[[F], F]:
    def decorator(function: F) -> F:
        function.devadmin_action = ActionOptions(description, confirm, permission, transactional)
        return function

    return decorator


class SimpleFilter:
    title: str
    parameter: str

    def lookups(self, request: "Request | None") -> list[tuple[str, str]]:
        raise NotImplementedError

    def filters(self, value: str) -> list[Filter]:
        raise NotImplementedError


class Inline:
    model: str | None = None
    fk_name: str | None = None
    fields: list[str] | None = None
    exclude: list[str] | None = None
    readonly_fields: list[str] | None = None
    extra: int = 1
    max_num: int = 50
    can_delete: bool = True
    ordering: list[str] | None = None
    label: str | None = None


class ModelAdmin:
    label: str | None = None
    label_plural: str | None = None
    list_display: list[str] | None = None
    list_display_links: list[str] | None = None
    search_fields: list[str] | None = None
    list_filter: list[str | type[SimpleFilter]] | None = None
    ordering: list[str] | None = None
    list_per_page: int = 50
    list_select_related: list[str] | None = None
    fields: list[str] | None = None
    exclude: list[str] | None = None
    fieldsets: list[tuple[str | None, dict[str, Any]]] | None = None
    readonly_fields: list[str] | None = None
    actions: list[str | Callable[..., Any]] | None = None
    transactional: bool = False
    export: bool = True
    inlines: list[type[Inline]] | None = None

    def has_view_permission(self, request: "Request | None", obj: Any = None) -> bool:
        return True

    def has_add_permission(self, request: "Request | None") -> bool:
        return True

    def has_change_permission(self, request: "Request | None", obj: Any = None) -> bool:
        return True

    def has_delete_permission(self, request: "Request | None", obj: Any = None) -> bool:
        return True

    def get_queryset_filters(self, request: "Request | None") -> list[Filter]:
        return []

    async def save_model(self, request: "Request | None", obj: Any, data: dict, is_new: bool) -> Any:
        raise NotImplementedError("handled by the panel")

    async def delete_model(self, request: "Request | None", obj: Any) -> None:
        raise NotImplementedError("handled by the panel")
