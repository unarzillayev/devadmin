from collections.abc import Mapping
from decimal import DecimalException
from typing import Any

from pypika_tortoise import Table
from pypika_tortoise.functions import Function
from tortoise.exceptions import OperationalError, ValidationError
from tortoise.expressions import Case, F, Q, Subquery, When
from tortoise.fields import DecimalField
from tortoise.models import Model
from tortoise.queryset import QuerySet
from tortoise.signals import Signals

from devadmin.adapters.base import Choice, FieldInfo, FieldType, Filter, Order, Query, RejectedValue
from devadmin.adapters.tortoise.introspect import describe, field_type, parse_pk, repr_of

_REJECTED_FILTER_VALUE = "a filter or search value is not acceptable for its field"

_LOOKUP_SUFFIXES = {
    "eq": "",
    "iexact": "__iexact",
    "istartswith": "__istartswith",
    "icontains": "__icontains",
    "isnull": "__isnull",
    "in": "__in",
}


def _fields(model: type[Model]) -> dict[str, FieldInfo]:
    return {info.name: info for info in describe(model)}


def _resolve(model: type[Model], path: str) -> tuple[str, bool]:
    segments = path.split("__")
    current = model
    parts = []
    to_many = False
    for index, segment in enumerate(segments):
        info = _fields(current).get(segment)
        if info is None:
            raise ValueError(f"unknown field {segment!r} in path {path!r}")
        field = current._meta.fields_map[segment]
        last = index == len(segments) - 1
        if info.type is FieldType.FK:
            if last:
                parts.append(field.source_field)
            else:
                parts.append(segment)
                current = field.related_model
        elif info.type is FieldType.M2M:
            to_many = True
            parts.append(segment)
            current = field.related_model
            if last:
                parts.append(current._meta.pk_attr)
        elif last:
            parts.append(segment)
        else:
            raise ValueError(f"{segment!r} in path {path!r} is not a relation")
    return "__".join(parts), to_many


def _condition(model: type[Model], flt: Filter) -> tuple[Q, bool]:
    if flt.op not in _LOOKUP_SUFFIXES:
        raise ValueError(f"unknown filter op {flt.op!r}")
    lookup, to_many = _resolve(model, flt.path)
    return Q(**{lookup + _LOOKUP_SUFFIXES[flt.op]: flt.value}), to_many


def _ordering(model: type[Model], order: Order) -> str:
    lookup, to_many = _resolve(model, order.path)
    if to_many:
        raise ValueError(f"cannot order by {order.path!r}: it crosses a to-many relation")
    return ("-" if order.descending else "") + lookup


def _join(model: type[Model], path: str) -> str:
    current = model
    for segment in path.split("__"):
        info = _fields(current).get(segment)
        if info is None or info.type is not FieldType.FK:
            raise ValueError(f"{segment!r} in join {path!r} is not a foreign key")
        current = current._meta.fields_map[segment].related_model
    return path


def _filtered(model: type[Model], query: Query) -> QuerySet:
    queryset = model.all()
    to_many = False
    for flt in query.filters:
        condition, crosses = _condition(model, flt)
        queryset = queryset.filter(condition)
        to_many = to_many or crosses
    for group in query.search:
        if not group:
            continue
        conditions = []
        for flt in group:
            condition, crosses = _condition(model, flt)
            conditions.append(condition)
            to_many = to_many or crosses
        queryset = queryset.filter(Q(*conditions, join_type="OR"))
    if not to_many:
        return queryset
    key = model._meta.pk_attr
    return model.filter(**{f"{key}__in": Subquery(queryset.values(key))})


async def query(model: type[Model], query: Query, offset: int, limit: int) -> list[Any]:
    try:
        queryset = _filtered(model, query)
        orderings = [_ordering(model, order) for order in query.ordering]
        joins = [_join(model, path) for path in query.joins]
        if orderings:
            queryset = queryset.order_by(*orderings)
        if joins:
            queryset = queryset.select_related(*joins)
        return await queryset.offset(offset).limit(limit)
    except ValidationError:
        raise RejectedValue(_REJECTED_FILTER_VALUE) from None


async def query_keys(model: type[Model], query: Query, limit: int) -> list[Any]:
    try:
        queryset = _filtered(model, query)
        orderings = [_ordering(model, order) for order in query.ordering]
        if orderings:
            queryset = queryset.order_by(*orderings)
        return list(await queryset.limit(limit).values_list(model._meta.pk_attr, flat=True))
    except ValidationError:
        raise RejectedValue(_REJECTED_FILTER_VALUE) from None


async def count(model: type[Model], query: Query) -> int:
    try:
        return await _filtered(model, query).count()
    except ValidationError:
        raise RejectedValue(_REJECTED_FILTER_VALUE) from None


async def count_up_to(model: type[Model], query: Query, limit: int) -> int:
    try:
        queryset = _filtered(model, query).limit(limit).values(model._meta.pk_attr)
        queryset._choose_db_if_not_chosen()
        queryset._make_query()
        queryset.query._orderbys = []
        sql, params = queryset.query.get_parameterized_sql()
        rows = await queryset._db.execute_query_dict(f'SELECT COUNT(*) AS "count" FROM ({sql}) AS "counted"', params)
    except ValidationError:
        raise RejectedValue(_REJECTED_FILTER_VALUE) from None
    return int(rows[0]["count"])


async def estimate_count(model: type[Model]) -> int | None:
    connection = model._meta.db
    if connection.capabilities.dialect != "postgres":
        return None
    pg_class = Table("pg_class")
    statement = (
        connection.query_class.from_(pg_class)
        .select(pg_class.reltuples)
        .where(pg_class.relname == model._meta.db_table)
    )
    if model._meta.schema:
        pg_namespace = Table("pg_namespace")
        statement = (
            statement.join(pg_namespace)
            .on(pg_namespace.oid == pg_class.relnamespace)
            .where(pg_namespace.nspname == model._meta.schema)
        )
    else:
        statement = statement.where(Function("pg_table_is_visible", pg_class.oid))
    rows = await connection.execute_query_dict(*statement.get_parameterized_sql())
    if not rows or rows[0]["reltuples"] < 0:
        return None
    return int(rows[0]["reltuples"])


async def get(model: type[Model], pk: Any) -> Any | None:
    return await model.get_or_none(**{model._meta.pk_attr: pk})


_NOT_RESTORABLE = frozenset({FieldType.M2M, FieldType.UNSUPPORTED})


def _attributes(
    model: type[Model], data: dict[str, Any], allow_pk: bool, restoring: bool = False
) -> dict[str, tuple[str, Any]]:
    fields = _fields(model)
    attributes = {}
    for name, value in data.items():
        info = fields.get(name)
        writable = info is not None and (info.type not in _NOT_RESTORABLE if restoring else info.editable)
        if not writable:
            raise ValueError(f"{name!r} is not a writable field of {model.__name__}")
        if info.pk and not allow_pk:
            raise ValueError(f"the primary key {name!r} of {model.__name__} cannot be changed")
        attribute = model._meta.fields_map[name].source_field if info.type is FieldType.FK else name
        attributes[name] = (attribute, value)
    for name, (_, value) in attributes.items():
        if value is None and not fields[name].nullable:
            raise RejectedValue(f"{fields[name].label} is required")
    return attributes


def _json_names(model: type[Model]) -> set[str]:
    return {name for name, field in model._meta.fields_map.items() if field_type(field) is FieldType.JSON}


def _json_texts(obj: Model, names: set[str]) -> dict[str, tuple[str, str]]:
    texts = {}
    for name in names:
        value = getattr(obj, name, None)
        if isinstance(value, str):
            texts[name] = (obj._meta.fields_map[name].encoder(value), value)
    return texts


def _saves_other_columns(model: type[Model]) -> bool:
    for klass in model.__mro__:
        if klass is Model:
            break
        if "save" in vars(klass):
            return True
    listeners = getattr(model, "_listeners", None)
    if not isinstance(listeners, Mapping):
        return True
    pre_save = listeners.get(Signals.pre_save, {})
    if not isinstance(pre_save, Mapping):
        return True
    return bool(pre_save.get(model))


def _auto_now_names(model: type[Model]) -> list[str]:
    return [name for name, field in model._meta.fields_map.items() if getattr(field, "auto_now", False)]


def _out_of_range(model: type[Model], values: Mapping[str, Any]) -> str | None:
    for name, value in values.items():
        field = model._meta.fields_map.get(name)
        if not isinstance(field, DecimalField) or value is None:
            continue
        try:
            field.to_python_value(value)
        except DecimalException:
            labels = {info.name: info.label for info in describe(model)}
            return f"{labels.get(name, name)} is out of range"
    return None


def _check_numbers(model: type[Model], values: Mapping[str, Any]) -> None:
    message = _out_of_range(model, values)
    if message is not None:
        raise RejectedValue(message)


async def _save(obj: Model, texts: dict[str, tuple[str, str]], update_fields: list[str] | None = None) -> None:
    for name, (text, _) in texts.items():
        setattr(obj, name, text)
    try:
        if update_fields is None:
            await obj.save()
        else:
            await obj.save(update_fields=update_fields)
    finally:
        for name, (_, value) in texts.items():
            setattr(obj, name, value)


async def create(model: type[Model], data: dict[str, Any]) -> Any:
    return await _insert(model, _attributes(model, data, allow_pk=True))


async def restore(model: type[Model], data: dict[str, Any]) -> Any:
    key = next(info.name for info in describe(model) if info.pk)
    if data.get(key) is None:
        raise ValueError(f"restoring a {model.__name__} needs its primary key")
    obj = await _insert(model, _attributes(model, data, allow_pk=True, restoring=True))
    await _advance_key_sequence(model, obj.pk)
    return obj


RESTORE_BATCH = 500
SET_BATCH = 300


async def restore_many(model: type[Model], rows: list[dict[str, Any]]) -> None:
    key = next(info.name for info in describe(model) if info.pk)
    prepared = []
    for data in rows:
        if data.get(key) is None:
            raise ValueError(f"restoring a {model.__name__} needs its primary key")
        prepared.append(_attributes(model, data, allow_pk=True, restoring=True))
    if not prepared:
        return
    if _runs_hooks(model):
        objs = [await _insert(model, attributes) for attributes in prepared]
    else:
        objs = []
        for attributes in prepared:
            obj, strings, _ = _instance(model, attributes)
            for name, (text, _) in _json_texts(obj, strings).items():
                setattr(obj, name, text)
            objs.append(obj)
        await model.bulk_create(objs, batch_size=RESTORE_BATCH)
    keys = [obj.pk for obj in objs if isinstance(obj.pk, int) and not isinstance(obj.pk, bool)]
    if keys:
        await _advance_key_sequence(model, max(keys))


def _runs_hooks(model: type[Model]) -> bool:
    if _saves_other_columns(model):
        return True
    post_save = model._listeners.get(Signals.post_save, {})
    return not isinstance(post_save, Mapping) or bool(post_save.get(model))


def _settable(model: type[Model], field: str) -> tuple[FieldInfo, str]:
    info = _fields(model).get(field)
    if info is None or info.pk or info.type in _NOT_RESTORABLE:
        raise ValueError(f"{field!r} is not a writable field of {model.__name__}")
    attribute = model._meta.fields_map[field].source_field if info.type is FieldType.FK else field
    return info, attribute


async def set_if(model: type[Model], pk: Any, field: str, expected: Any, value: Any) -> bool:
    info, attribute = _settable(model, field)
    if value is None and not info.nullable:
        raise RejectedValue(f"{info.label} is required")
    condition = {f"{attribute}__isnull": True} if expected is None else {attribute: expected}
    updated = await model.filter(**{model._meta.pk_attr: pk}, **condition).update(**{attribute: value})
    return bool(updated)


async def set_many_if(model: type[Model], field: str, expected: Any, values: list[tuple[Any, Any]]) -> list[Any]:
    info, attribute = _settable(model, field)
    if any(value is None for _, value in values) and not info.nullable:
        raise RejectedValue(f"{info.label} is required")
    condition = {f"{attribute}__isnull": True} if expected is None else {attribute: expected}
    key = model._meta.pk_attr
    column = model._meta.fields_map[attribute]
    wanted = dict(values)
    written: list[Any] = []
    for start in range(0, len(values), SET_BATCH):
        chunk = [pk for pk, _ in values[start : start + SET_BATCH]]
        found = await model.filter(**{f"{key}__in": chunk}, **condition).select_for_update().values_list(key, flat=True)
        if not found:
            continue
        cases = [When(**{key: pk}, then=column.to_db_value(wanted[pk], model)) for pk in found]
        await model.filter(**{f"{key}__in": list(found)}, **condition).update(
            **{attribute: Case(*cases, default=F(attribute))}
        )
        written.extend(found)
    return written


SEQUENCE_REFUSED = "the key sequence {name} could not be checked or moved past the restored key {key}{hint} ({reason})"
SEQUENCE_PRIVILEGE = ", likely for lack of the SELECT or UPDATE privilege on it"
INSUFFICIENT_PRIVILEGE = "42501"


async def _advance_key_sequence(model: type[Model], key: Any) -> None:
    connection = model._meta.db
    field = model._meta.pk
    if connection.capabilities.dialect != "postgres" or not field.generated:
        return
    if not isinstance(key, int) or isinstance(key, bool):
        return
    table = _quoted(model._meta.db_table)
    if model._meta.schema:
        table = f"{_quoted(model._meta.schema)}.{table}"
    column = model._meta.fields_db_projection[model._meta.pk_attr]
    number = int(key)
    name = None
    try:
        found = await connection.execute_query_dict(
            f"SELECT s.name, pg_sequence_last_value(s.name::regclass) AS last FROM"
            f" (SELECT pg_get_serial_sequence({_literal(table)}, {_literal(column)}) AS name) AS s"
        )
        name = found[0]["name"] if found else None
        if not name or (found[0]["last"] is not None and number <= found[0]["last"]):
            return
        await connection.execute_query(
            f"SELECT setval({_literal(name)}, GREATEST({number}, last_value), true) FROM {name}"
            f" WHERE {number} >= CASE WHEN is_called THEN last_value + 1 ELSE last_value END"
        )
    except OperationalError as exc:
        reason = (str(exc).strip().splitlines() or [type(exc).__name__])[0]
        hint = SEQUENCE_PRIVILEGE if _sqlstate(exc) == INSUFFICIENT_PRIVILEGE else ""
        message = SEQUENCE_REFUSED.format(name=name or table, key=number, hint=hint, reason=reason)
        raise RejectedValue(message) from None


def _sqlstate(exc: BaseException) -> str | None:
    for cause in (exc, *exc.args, exc.__cause__, exc.__context__):
        for name in ("sqlstate", "pgcode"):
            code = getattr(cause, name, None)
            if isinstance(code, str):
                return code
    return None


def _quoted(name: str) -> str:
    return '"' + name.replace('"', '""') + '"'


def _literal(text: str) -> str:
    return "'" + text.replace("'", "''") + "'"


def _instance(model: type[Model], attributes: dict[str, tuple[str, Any]]) -> tuple[Model, set[str], set[str]]:
    json_names = _json_names(model)
    strings = {name for name, (_, value) in attributes.items() if name in json_names and isinstance(value, str)}
    written = {name: value for name, (_, value) in attributes.items()}
    _check_numbers(model, written)
    obj = model(**{attribute: value for name, (attribute, value) in attributes.items() if name not in strings})
    for name in strings:
        setattr(obj, name, attributes[name][1])
    return obj, strings, json_names


async def _insert(model: type[Model], attributes: dict[str, tuple[str, Any]]) -> Any:
    obj, strings, json_names = _instance(model, attributes)
    await _save(obj, _json_texts(obj, strings))
    for name in json_names - attributes.keys():
        value = getattr(obj, name, None)
        if isinstance(value, str):
            setattr(obj, name, obj._meta.fields_map[name].to_python_value(value))
    return obj


async def update(obj: Model, data: dict[str, Any]) -> Any:
    if not data:
        return obj
    model = type(obj)
    attributes = _attributes(model, data, allow_pk=False)
    values = {name: value for name, (_, value) in attributes.items()}
    _check_numbers(model, values)
    relations = obj._meta.fk_fields | obj._meta.o2o_fields
    for name, (attribute, value) in attributes.items():
        setattr(obj, attribute, value)
        if name in relations and hasattr(obj, f"_{name}"):
            delattr(obj, f"_{name}")
    if _saves_other_columns(model):
        await _save(obj, _json_texts(obj, _json_names(model)))
        return obj
    written = [attribute for attribute, _ in attributes.values()]
    update_fields = list(dict.fromkeys([*written, *_auto_now_names(model)]))
    await _save(obj, _json_texts(obj, _json_names(model) & attributes.keys()), update_fields)
    return obj


async def delete(obj: Model) -> None:
    await obj.delete()


def _fk_field(model: type[Model], name: str) -> Any:
    info = _fields(model).get(name)
    if info is None or info.type is not FieldType.FK:
        raise ValueError(f"{name!r} is not a foreign key of {model.__name__}")
    return model._meta.fields_map[name]


async def related_choices(model: type[Model], field: str, term: str, limit: int) -> list[Choice]:
    relation = _fk_field(model, field)
    target = relation.related_model
    key = target._meta.pk_attr
    queryset = target.all()
    if term:
        conditions = [
            Q(**{f"{info.name}__istartswith": term})
            for info in describe(target)
            if info.type is FieldType.STR and info.unique
        ]
        try:
            conditions.append(Q(**{key: parse_pk(target, term)}))
        except ValueError:
            pass
        if not conditions:
            return []
        queryset = queryset.filter(Q(*conditions, join_type="OR"))
    rows = await queryset.order_by(key).limit(limit)
    return [Choice(pk=getattr(row, relation.to_field), label=repr_of(row)) for row in rows]


async def fk_reprs_many(objs: list[Model]) -> list[dict[str, str]]:
    found: list[dict[str, str]] = [{} for _ in objs]
    wanted: dict[type[Model], dict[str, dict[Any, list[tuple[int, str]]]]] = {}
    described: dict[type[Model], list[FieldInfo]] = {}
    for index, obj in enumerate(objs):
        model = type(obj)
        if model not in described:
            described[model] = [info for info in describe(model) if info.type is FieldType.FK]
        for info in described[model]:
            relation = model._meta.fields_map[info.name]
            value = getattr(obj, relation.source_field)
            if value is None:
                continue
            by_key = wanted.setdefault(relation.related_model, {})
            by_key.setdefault(relation.to_field, {}).setdefault(value, []).append((index, info.name))
    for target, by_key in wanted.items():
        for key, users in by_key.items():
            values = list(users)
            for start in range(0, len(values), RESTORE_BATCH):
                for row in await target.filter(**{f"{key}__in": values[start : start + RESTORE_BATCH]}):
                    for index, name in users.get(getattr(row, key), []):
                        found[index][name] = repr_of(row)
    return found


async def fk_reprs(obj: Model) -> dict[str, str]:
    model = type(obj)
    wanted: dict[type[Model], dict[str, dict[Any, list[str]]]] = {}
    for info in describe(model):
        if info.type is not FieldType.FK:
            continue
        relation = model._meta.fields_map[info.name]
        value = getattr(obj, relation.source_field)
        if value is None:
            continue
        by_key = wanted.setdefault(relation.related_model, {})
        by_key.setdefault(relation.to_field, {}).setdefault(value, []).append(info.name)
    reprs = {}
    for target, by_key in wanted.items():
        condition = Q(*[Q(**{f"{key}__in": list(values)}) for key, values in by_key.items()], join_type="OR")
        for row in await target.filter(condition):
            for key, values in by_key.items():
                for name in values.get(getattr(row, key), []):
                    reprs[name] = repr_of(row)
    return reprs
