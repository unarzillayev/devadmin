from collections.abc import Mapping
from contextlib import AbstractAsyncContextManager
from dataclasses import dataclass
from datetime import datetime
from enum import StrEnum
from typing import Any, Literal, Protocol

from devadmin.history.records import ActionRecord, ChangeRecord, HistoryEntry


class RejectedValue(ValueError):
    pass


class FieldType(StrEnum):
    INT = "int"
    DECIMAL = "decimal"
    FLOAT = "float"
    STR = "str"
    TEXT = "text"
    BOOL = "bool"
    DATE = "date"
    DATETIME = "datetime"
    TIME = "time"
    ENUM = "enum"
    JSON = "json"
    UUID = "uuid"
    FK = "fk"
    M2M = "m2m"
    UNSUPPORTED = "unsupported"


@dataclass(frozen=True)
class Relation:
    kind: Literal["fk", "m2m"]
    target: str
    target_pk: str


@dataclass(frozen=True)
class FieldInfo:
    name: str
    label: str
    type: FieldType
    nullable: bool
    pk: bool
    unique: bool
    editable: bool
    max_length: int | None
    choices: list[tuple[Any, str]] | None
    has_default: bool
    relation: Relation | None
    column: str
    min_value: Any | None = None
    max_value: Any | None = None
    decimal_places: int | None = None
    default: Any = None


@dataclass(frozen=True)
class ModelInfo:
    key: str
    name: str
    module: str
    table: str
    model: Any


@dataclass(frozen=True)
class Filter:
    path: str
    op: Literal["eq", "iexact", "istartswith", "icontains", "isnull", "in"]
    value: Any


@dataclass(frozen=True)
class Order:
    path: str
    descending: bool


@dataclass(frozen=True)
class Query:
    filters: list[Filter]
    search: list[list[Filter]]
    ordering: list[Order]
    joins: list[str]


@dataclass(frozen=True)
class Choice:
    pk: Any
    label: str


@dataclass
class RelatedRow:
    model_key: str
    pk: Any
    repr: str
    raw: dict[str, Any]
    nulled_field: str | None


@dataclass
class RelatedRows:
    cascaded: list[RelatedRow]
    nulled: list[RelatedRow]
    blocking: list[RelatedRow]
    truncated: bool


@dataclass(frozen=True)
class LinkField:
    model_key: str
    field: str
    target: str
    removed_with_ends: bool


@dataclass(frozen=True)
class M2MLinks:
    model_key: str
    field: str
    other_model_key: str
    count: int


class HistoryStore(Protocol):
    async def insert(self, action: ActionRecord, changes: list[ChangeRecord]) -> int: ...

    async def object_history(
        self, model_key: str, object_pk: str, offset: int, limit: int
    ) -> list[HistoryEntry]: ...

    async def recent(self, offset: int, limit: int, per_action: int | None = None) -> list[HistoryEntry]: ...

    async def actions(
        self, action_ids: list[int], per_action: int, skip: tuple[str, str] | None = None
    ) -> list[HistoryEntry]: ...

    async def action(self, action_id: int, only: tuple[str, str] | None = None) -> HistoryEntry | None: ...

    async def change_count(self, action_id: int) -> int: ...

    async def purge(self, older_than: datetime, batch: int = 500) -> int: ...


class Adapter(Protocol):
    history: "HistoryStore"
    write_errors: tuple[type[BaseException], ...]

    def rejection_message(self, exc: BaseException) -> str: ...

    def list_models(self) -> list[ModelInfo]: ...

    def describe(self, model: Any) -> list[FieldInfo]: ...

    def parse_pk(self, model: Any, raw: str) -> Any: ...

    async def query(self, model: Any, query: Query, offset: int, limit: int) -> list[Any]: ...

    async def query_keys(self, model: Any, query: Query, limit: int) -> list[Any]: ...

    async def count(self, model: Any, query: Query) -> int: ...

    async def count_up_to(self, model: Any, query: Query, limit: int) -> int: ...

    async def estimate_count(self, model: Any) -> int | None: ...

    async def get(self, model: Any, pk: Any) -> Any | None: ...

    async def create(self, model: Any, data: dict[str, Any]) -> Any: ...

    async def restore(self, model: Any, data: dict[str, Any]) -> Any: ...

    async def restore_many(self, model: Any, rows: list[dict[str, Any]]) -> None: ...

    async def set_if(self, model: Any, pk: Any, field: str, expected: Any, value: Any) -> bool: ...

    async def set_many_if(self, model: Any, field: str, expected: Any, values: list[tuple[Any, Any]]) -> list[Any]: ...

    async def update(self, obj: Any, data: dict[str, Any]) -> Any: ...

    async def delete(self, obj: Any) -> None: ...

    async def collect_related(self, objs: list[Any], limit: int) -> RelatedRows: ...

    async def m2m_links(self, objs: list[Any]) -> list[M2MLinks]: ...

    async def related_choices(self, model: Any, field: str, term: str, limit: int) -> list[Choice]: ...

    def link_fields(self) -> list[LinkField]: ...

    async def count_links(
        self, model: Any, field: str, keys: list[Any], side: Literal["owner", "target"]
    ) -> dict[Any, int]: ...

    async def read_links(
        self, model: Any, field: str, keys: list[Any], side: Literal["owner", "target"], limit: int
    ) -> list[tuple[Any, Any]]: ...

    async def add_links(self, model: Any, field: str, pk: Any, targets: list[Any]) -> int: ...

    async def add_links_many(self, model: Any, field: str, pairs: list[tuple[Any, Any]]) -> int: ...

    async def remove_links(self, model: Any, field: str, pk: Any, targets: list[Any]) -> int: ...

    def indexed(self, model: Any, field: str) -> bool: ...

    def to_dict(self, obj: Any) -> dict[str, Any]: ...

    def atomic(self) -> AbstractAsyncContextManager[Any]: ...

    async def fk_reprs(self, obj: Any) -> dict[str, str]: ...

    async def fk_reprs_many(self, objs: list[Any]) -> list[dict[str, str]]: ...

    def pk_of(self, obj: Any) -> Any: ...

    def repr_of(self, obj: Any) -> str: ...

    def hide_from_names(self, sensitive: Mapping[str, set[str]]) -> None: ...
