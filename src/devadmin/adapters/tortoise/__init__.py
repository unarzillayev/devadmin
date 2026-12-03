from collections.abc import Mapping
from contextlib import AbstractAsyncContextManager
from typing import Any, Literal

from tortoise.exceptions import FieldError, IntegrityError, ValidationError
from tortoise.transactions import in_transaction

from devadmin.adapters.base import (
    Choice,
    FieldInfo,
    LinkField,
    M2MLinks,
    ModelInfo,
    Query,
    RejectedValue,
    RelatedRows,
)
from devadmin.adapters.tortoise import introspect, links, queries, related
from devadmin.adapters.tortoise.store import TortoiseHistoryStore

REJECTION_MESSAGE_LIMIT = 200


class TortoiseAdapter:
    write_errors: tuple[type[BaseException], ...] = (IntegrityError, ValidationError, FieldError, RejectedValue)

    def __init__(self, connection_name: str | None = None) -> None:
        self.connection_name = connection_name
        self.history = TortoiseHistoryStore(connection_name)

    def list_models(self) -> list[ModelInfo]:
        return introspect.list_models()

    def describe(self, model: Any) -> list[FieldInfo]:
        return introspect.describe(model)

    def parse_pk(self, model: Any, raw: str) -> Any:
        return introspect.parse_pk(model, raw)

    def to_dict(self, obj: Any) -> dict[str, Any]:
        return introspect.to_dict(obj)

    def pk_of(self, obj: Any) -> Any:
        return obj.pk

    def repr_of(self, obj: Any) -> str:
        return introspect.repr_of(obj)

    def hide_from_names(self, sensitive: Mapping[str, set[str]]) -> None:
        introspect.hide_from_names(sensitive)

    def rejection_message(self, exc: BaseException) -> str:
        lines = [line.strip() for line in str(exc).splitlines() if line.strip()]
        return (lines[0] if lines else type(exc).__name__)[:REJECTION_MESSAGE_LIMIT]

    async def query(self, model: Any, query: Query, offset: int, limit: int) -> list[Any]:
        return await queries.query(model, query, offset, limit)

    async def query_keys(self, model: Any, query: Query, limit: int) -> list[Any]:
        return await queries.query_keys(model, query, limit)

    async def count(self, model: Any, query: Query) -> int:
        return await queries.count(model, query)

    async def count_up_to(self, model: Any, query: Query, limit: int) -> int:
        return await queries.count_up_to(model, query, limit)

    async def estimate_count(self, model: Any) -> int | None:
        return await queries.estimate_count(model)

    async def get(self, model: Any, pk: Any) -> Any | None:
        return await queries.get(model, pk)

    async def create(self, model: Any, data: dict[str, Any]) -> Any:
        return await queries.create(model, data)

    async def restore(self, model: Any, data: dict[str, Any]) -> Any:
        return await queries.restore(model, data)

    async def restore_many(self, model: Any, rows: list[dict[str, Any]]) -> None:
        await queries.restore_many(model, rows)

    async def set_if(self, model: Any, pk: Any, field: str, expected: Any, value: Any) -> bool:
        return await queries.set_if(model, pk, field, expected, value)

    async def set_many_if(self, model: Any, field: str, expected: Any, values: list[tuple[Any, Any]]) -> list[Any]:
        return await queries.set_many_if(model, field, expected, values)

    async def update(self, obj: Any, data: dict[str, Any]) -> Any:
        return await queries.update(obj, data)

    async def delete(self, obj: Any) -> None:
        await queries.delete(obj)

    async def collect_related(self, objs: list[Any], limit: int) -> RelatedRows:
        return await related.collect_related(objs, limit)

    async def m2m_links(self, objs: list[Any]) -> list[M2MLinks]:
        return await related.m2m_links(objs)

    async def related_choices(self, model: Any, field: str, term: str, limit: int) -> list[Choice]:
        return await queries.related_choices(model, field, term, limit)

    def link_fields(self) -> list[LinkField]:
        return links.link_fields()

    async def count_links(
        self, model: Any, field: str, keys: list[Any], side: Literal["owner", "target"]
    ) -> dict[Any, int]:
        return await links.count_links(model, field, keys, side)

    async def read_links(
        self, model: Any, field: str, keys: list[Any], side: Literal["owner", "target"], limit: int
    ) -> list[tuple[Any, Any]]:
        return await links.read_links(model, field, keys, side, limit)

    async def add_links(self, model: Any, field: str, pk: Any, targets: list[Any]) -> int:
        return await links.add_links(model, field, pk, targets)

    async def add_links_many(self, model: Any, field: str, pairs: list[tuple[Any, Any]]) -> int:
        return await links.add_links_many(model, field, pairs)

    async def remove_links(self, model: Any, field: str, pk: Any, targets: list[Any]) -> int:
        return await links.remove_links(model, field, pk, targets)

    def indexed(self, model: Any, field: str) -> bool:
        return introspect.indexed(model, field)

    def fills_fields(self, model: Any) -> bool:
        return queries._saves_other_columns(model)

    async def fk_reprs(self, obj: Any) -> dict[str, str]:
        return await queries.fk_reprs(obj)

    async def fk_reprs_many(self, objs: list[Any]) -> list[dict[str, str]]:
        return await queries.fk_reprs_many(objs)

    def atomic(self) -> AbstractAsyncContextManager[Any]:
        return in_transaction(self.connection_name)
