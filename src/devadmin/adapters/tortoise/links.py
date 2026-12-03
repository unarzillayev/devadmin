from typing import Any, Literal

from pypika_tortoise import Order, Table
from pypika_tortoise.functions import Count
from tortoise import Tortoise
from tortoise.fields.relational import ManyToManyFieldInstance
from tortoise.models import Model

from devadmin.adapters.base import LinkField
from devadmin.adapters.tortoise.introspect import _key_field, model_key
from devadmin.adapters.tortoise.related import _removed_with_its_ends

BATCH = 500
WRITE_BATCH = 400

Side = Literal["owner", "target"]


def declared(model: type[Model], name: str) -> ManyToManyFieldInstance:
    field = model._meta.fields_map.get(name)
    if not isinstance(field, ManyToManyFieldInstance) or field._generated:
        raise ValueError(f"{name!r} is not a many-to-many field declared on {model.__name__}")
    return field


def link_fields() -> list[LinkField]:
    found = []
    for models in Tortoise.apps.values():
        for model in models.values():
            for name in model._meta.m2m_fields:
                field = model._meta.fields_map[name]
                if field._generated:
                    continue
                found.append(
                    LinkField(model_key(model), name, model_key(field.related_model), _removed_with_its_ends(field))
                )
    return sorted(found, key=lambda link: (link.model_key, link.field))


def _columns(field: ManyToManyFieldInstance, side: Side) -> tuple[str, str]:
    if side == "owner":
        return field.backward_key, field.forward_key
    return field.forward_key, field.backward_key


def _stored(model: type[Model], values: list[Any]) -> list[Any]:
    key = _key_field(model)
    return list(dict.fromkeys(key.to_db_value(value, model) for value in values))


def _loaded(model: type[Model], value: Any) -> Any:
    return _key_field(model).to_python_value(value)


def _sides(model: type[Model], field: ManyToManyFieldInstance, side: Side) -> tuple[type[Model], type[Model]]:
    return (model, field.related_model) if side == "owner" else (field.related_model, model)


def _chunks(values: list[Any], size: int = BATCH) -> list[list[Any]]:
    return [values[start : start + size] for start in range(0, len(values), size)]


async def count_links(model: type[Model], name: str, keys: list[Any], side: Side) -> dict[Any, int]:
    field = declared(model, name)
    own, _ = _columns(field, side)
    keyed, _ = _sides(model, field, side)
    table = Table(field.through)
    db = model._meta.db
    counts: dict[Any, int] = {}
    for chunk in _chunks(_stored(keyed, keys)):
        statement = (
            db.query_class.from_(table)
            .select(table[own], Count("*").as_("count"))
            .where(table[own].isin(chunk))
            .groupby(table[own])
        )
        for row in await db.execute_query_dict(*statement.get_parameterized_sql()):
            counts[_loaded(keyed, row[own])] = int(row["count"])
    return counts


async def read_links(model: type[Model], name: str, keys: list[Any], side: Side, limit: int) -> list[tuple[Any, Any]]:
    field = declared(model, name)
    own, other = _columns(field, side)
    keyed, linked = _sides(model, field, side)
    table = Table(field.through)
    db = model._meta.db
    pairs: list[tuple[Any, Any]] = []
    for chunk in _chunks(_stored(keyed, keys)):
        room = limit - len(pairs)
        if room <= 0:
            break
        statement = (
            db.query_class.from_(table)
            .select(table[own], table[other])
            .where(table[own].isin(chunk))
            .orderby(table[own], order=Order.asc)
            .orderby(table[other], order=Order.asc)
            .limit(room)
        )
        for row in await db.execute_query_dict(*statement.get_parameterized_sql()):
            mine, theirs = _loaded(keyed, row[own]), _loaded(linked, row[other])
            pairs.append((mine, theirs) if side == "owner" else (theirs, mine))
    return pairs


async def add_links(model: type[Model], name: str, pk: Any, targets: list[Any]) -> int:
    field = declared(model, name)
    if not targets:
        return 0
    table = Table(field.through)
    db = model._meta.db
    owner = _stored(model, [pk])[0]
    wanted = _stored(field.related_model, targets)
    existing: set[Any] = set()
    for chunk in _chunks(wanted):
        statement = (
            db.query_class.from_(table)
            .select(table[field.forward_key])
            .where((table[field.backward_key] == owner) & table[field.forward_key].isin(chunk))
        )
        rows = await db.execute_query_dict(*statement.get_parameterized_sql())
        loaded = [_loaded(field.related_model, row[field.forward_key]) for row in rows]
        existing.update(_stored(field.related_model, loaded))
    missing = [value for value in wanted if value not in existing]
    for chunk in _chunks(missing, WRITE_BATCH):
        statement = db.query_class.into(table).columns(table[field.backward_key], table[field.forward_key])
        for value in chunk:
            statement = statement.insert(owner, value)
        await db.execute_query(*statement.get_parameterized_sql())
    return len(missing)


async def add_links_many(model: type[Model], name: str, pairs: list[tuple[Any, Any]]) -> int:
    field = declared(model, name)
    if not pairs:
        return 0
    table = Table(field.through)
    db = model._meta.db
    target = field.related_model
    wanted = list(dict.fromkeys((_stored(model, [owner])[0], _stored(target, [other])[0]) for owner, other in pairs))
    existing: set[tuple[Any, Any]] = set()
    for chunk in _chunks(wanted, WRITE_BATCH):
        owners = list(dict.fromkeys(owner for owner, _ in chunk))
        others = list(dict.fromkeys(other for _, other in chunk))
        statement = (
            db.query_class.from_(table)
            .select(table[field.backward_key], table[field.forward_key])
            .where(table[field.backward_key].isin(owners) & table[field.forward_key].isin(others))
        )
        for row in await db.execute_query_dict(*statement.get_parameterized_sql()):
            owner = _stored(model, [_loaded(model, row[field.backward_key])])[0]
            other = _stored(target, [_loaded(target, row[field.forward_key])])[0]
            existing.add((owner, other))
    missing = [pair for pair in wanted if pair not in existing]
    for chunk in _chunks(missing, WRITE_BATCH):
        statement = db.query_class.into(table).columns(table[field.backward_key], table[field.forward_key])
        for owner, other in chunk:
            statement = statement.insert(owner, other)
        await db.execute_query(*statement.get_parameterized_sql())
    return len(missing)


async def remove_links(model: type[Model], name: str, pk: Any, targets: list[Any]) -> int:
    field = declared(model, name)
    if not targets:
        return 0
    table = Table(field.through)
    db = model._meta.db
    owner = _stored(model, [pk])[0]
    removed = 0
    for chunk in _chunks(_stored(field.related_model, targets), WRITE_BATCH):
        statement = (
            db.query_class.from_(table)
            .where((table[field.backward_key] == owner) & table[field.forward_key].isin(chunk))
            .delete()
        )
        count, _ = await db.execute_query(*statement.get_parameterized_sql())
        removed += count
    return removed
