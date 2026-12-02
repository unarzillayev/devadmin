from collections.abc import Iterable
from typing import Any

from pypika_tortoise import Criterion, Table
from pypika_tortoise.functions import Count
from tortoise import Tortoise
from tortoise.expressions import F, Q
from tortoise.fields.base import OnDelete
from tortoise.fields.relational import ForeignKeyFieldInstance, ManyToManyFieldInstance
from tortoise.models import Model
from tortoise.queryset import QuerySet

from devadmin.adapters.base import M2MLinks, RelatedRow, RelatedRows
from devadmin.adapters.tortoise.introspect import _key_field, model_key, repr_of, to_dict

MAX_BLOCKING_ROWS = 100

_CASCADING = {OnDelete.CASCADE}
_UNLINKING = {OnDelete.SET_NULL, OnDelete.SET_DEFAULT}
_BLOCKING = {OnDelete.RESTRICT, OnDelete.NO_ACTION}

Rows = dict[type[Model], dict[Any, Model]]
NulledFields = dict[tuple[type[Model], Any], str]


def _references(target: type[Model], rules: set[OnDelete]) -> list[tuple[type[Model], ForeignKeyFieldInstance]]:
    return [
        (model, field)
        for models in Tortoise.apps.values()
        for model in models.values()
        for field in model._meta.fields_map.values()
        if isinstance(field, ForeignKeyFieldInstance)
        and field.related_model is target
        and field.source_field in model._meta.fields_db_projection
        and field.db_constraint
        and field.on_delete in rules
    ]


def _add(rows: Rows, row: Model) -> None:
    rows.setdefault(type(row), {})[row.pk] = row


def _keys(model: type[Model], *groups: Rows) -> set[Any]:
    return {pk for group in groups for pk in group.get(model, {})}


def _count(rows: Rows) -> int:
    return sum(len(by_pk) for by_pk in rows.values())


def _stored_attribute(field: ForeignKeyFieldInstance) -> str:
    referenced = field.to_field_instance
    if isinstance(referenced, ForeignKeyFieldInstance):
        return referenced.source_field
    return field.to_field


def referenced_value(parent: Model, field: ForeignKeyFieldInstance) -> Any:
    return getattr(parent, _stored_attribute(field))


def _referencing(
    model: type[Model], field: ForeignKeyFieldInstance, parents: Iterable[Model], exclude: set[Any]
) -> QuerySet | None:
    values = list(dict.fromkeys(referenced_value(parent, field) for parent in parents))
    values = [value for value in values if value is not None]
    if not values:
        return None
    queryset = model.filter(**{f"{field.source_field}__in": values})
    if exclude:
        queryset = queryset.exclude(**{f"{model._meta.pk_attr}__in": list(exclude)})
    return queryset


async def _fetch(
    model: type[Model], field: ForeignKeyFieldInstance, parents: Iterable[Model], exclude: set[Any], limit: int
) -> list[Model]:
    queryset = _referencing(model, field, parents, exclude)
    return [] if queryset is None else await queryset.limit(limit)


async def _cascade(removed: Rows, cascaded: Rows, limit: int) -> bool:
    pending = [row for by_pk in removed.values() for row in by_pk.values()]
    while pending:
        target = type(pending[0])
        batch = [row for row in pending if type(row) is target]
        pending = [row for row in pending if type(row) is not target]
        for model, field in _references(target, _CASCADING):
            rows = await _fetch(model, field, batch, _keys(model, removed), limit + 1 - _count(cascaded))
            for row in rows:
                _add(removed, row)
                _add(cascaded, row)
                pending.append(row)
            if _count(cascaded) > limit:
                return True
    return False


async def _block(removed: Rows, blocking: Rows) -> None:
    for target, parents in removed.items():
        for model, field in _references(target, _BLOCKING):
            room = MAX_BLOCKING_ROWS - _count(blocking)
            if room <= 0:
                return
            queryset = _referencing(model, field, parents.values(), _keys(model, blocking))
            if queryset is None:
                continue
            if model is target:
                stored = _stored_attribute(field)
                elsewhere = ~Q(**{field.source_field: F(stored)})
                queryset = queryset.filter(Q(elsewhere, Q(**{f"{stored}__isnull": True}), join_type="OR"))
            for row in await queryset.order_by(model._meta.pk_attr).limit(room):
                _add(blocking, row)


async def _unlink(removed: Rows, blocking: Rows, nulled: Rows, nulled_fields: NulledFields, limit: int) -> bool:
    for target, parents in removed.items():
        for model, field in _references(target, _UNLINKING):
            exclude = _keys(model, removed, blocking, nulled)
            for row in await _fetch(model, field, parents.values(), exclude, limit + 1 - _count(nulled)):
                _add(nulled, row)
                nulled_fields[(model, row.pk)] = field.model_field_name
            if _count(nulled) > limit:
                return True
    return False


def _without(rows: Rows, other: Rows) -> Rows:
    return {
        model: {pk: row for pk, row in by_pk.items() if pk not in other.get(model, {})}
        for model, by_pk in rows.items()
    }


def _related_rows(rows: Rows, nulled_fields: NulledFields | None = None) -> list[RelatedRow]:
    related = [
        RelatedRow(
            model_key=model_key(model),
            pk=row.pk,
            repr=repr_of(row),
            raw=to_dict(row),
            nulled_field=nulled_fields[(model, row.pk)] if nulled_fields is not None else None,
        )
        for model, by_pk in rows.items()
        for row in by_pk.values()
    ]
    return sorted(related, key=lambda item: (item.model_key, item.pk))


async def collect_related(objs: list[Model], limit: int) -> RelatedRows:
    removed: Rows = {}
    for obj in objs:
        _add(removed, obj)
    cascaded: Rows = {}
    blocking: Rows = {}
    nulled: Rows = {}
    nulled_fields: NulledFields = {}
    truncated = await _cascade(removed, cascaded, limit)
    if not truncated:
        await _block(removed, blocking)
        truncated = await _unlink(removed, blocking, nulled, nulled_fields, limit - _count(cascaded))
    return RelatedRows(
        cascaded=_related_rows(_without(cascaded, blocking)),
        nulled=_related_rows(nulled, nulled_fields),
        blocking=_related_rows(blocking),
        truncated=truncated,
    )


def _stored_keys(model: type[Model], pks: list[Any]) -> list[Any]:
    key = _key_field(model)
    return list(dict.fromkeys(key.to_db_value(pk, model) for pk in pks))


def _link_count_statement(model: type[Model], field: ManyToManyFieldInstance, own: list[Any], other: list[Any]) -> Any:
    table = Table(field.through)
    conditions = []
    if own:
        conditions.append(table[field.backward_key].isin(own))
    if other:
        conditions.append(table[field.forward_key].isin(other))
    return model._meta.db.query_class.from_(table).select(Count("*").as_("count")).where(Criterion.any(conditions))


def _removed_with_its_ends(field: ManyToManyFieldInstance) -> bool:
    return bool(field.db_constraint) and field.on_delete == OnDelete.CASCADE


async def _count_links(model: type[Model], field: ManyToManyFieldInstance, own: list[Any], other: list[Any]) -> int:
    statement = _link_count_statement(model, field, own, other)
    rows = await model._meta.db.execute_query_dict(*statement.get_parameterized_sql())
    return int(rows[0]["count"])


async def m2m_links(objs: list[Model]) -> list[M2MLinks]:
    pks: dict[type[Model], list[Any]] = {}
    for obj in objs:
        pks.setdefault(type(obj), []).append(obj.pk)
    links = []
    for models in Tortoise.apps.values():
        for model in models.values():
            for name in model._meta.m2m_fields:
                field = model._meta.fields_map[name]
                if field._generated or not _removed_with_its_ends(field):
                    continue
                other_model = field.related_model
                own = _stored_keys(model, pks.get(model, []))
                other = _stored_keys(other_model, pks.get(other_model, []))
                if not own and not other:
                    continue
                count = await _count_links(model, field, own, other)
                if count:
                    links.append(M2MLinks(model_key(model), name, model_key(other_model), count))
    return sorted(links, key=lambda link: (link.model_key, link.field))
