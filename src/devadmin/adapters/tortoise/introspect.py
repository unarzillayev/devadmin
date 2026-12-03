import re
import uuid
from collections.abc import Mapping
from decimal import Decimal
from typing import Any

from tortoise import Tortoise, fields
from tortoise.fields.base import Field
from tortoise.fields.data import CharEnumFieldInstance, CharField, IntEnumFieldInstance
from tortoise.fields.relational import ForeignKeyFieldInstance, ManyToManyFieldInstance
from tortoise.indexes import Index
from tortoise.models import Model

from devadmin.adapters.base import FieldInfo, FieldType, ModelInfo, Relation

_FIELD_TYPES: list[tuple[type[Field], FieldType]] = [
    (ManyToManyFieldInstance, FieldType.M2M),
    (ForeignKeyFieldInstance, FieldType.FK),
    (CharEnumFieldInstance, FieldType.ENUM),
    (IntEnumFieldInstance, FieldType.ENUM),
    (fields.IntField, FieldType.INT),
    (fields.DecimalField, FieldType.DECIMAL),
    (fields.FloatField, FieldType.FLOAT),
    (fields.CharField, FieldType.STR),
    (fields.TextField, FieldType.TEXT),
    (fields.BooleanField, FieldType.BOOL),
    (fields.DatetimeField, FieldType.DATETIME),
    (fields.DateField, FieldType.DATE),
    (fields.TimeField, FieldType.TIME),
    (fields.JSONField, FieldType.JSON),
    (fields.UUIDField, FieldType.UUID),
]

_INTEGER = re.compile(r"-?[0-9]+")


def model_key(model: type[Model]) -> str:
    return f"{model._meta.app}.{model.__name__}"


def list_models() -> list[ModelInfo]:
    infos = [
        ModelInfo(
            key=model_key(model),
            name=model.__name__,
            module=model.__module__,
            table=model._meta.db_table,
            model=model,
        )
        for models in Tortoise.apps.values()
        for model in models.values()
    ]
    return sorted(infos, key=lambda info: info.key)


def field_type(field: Field) -> FieldType:
    for field_class, kind in _FIELD_TYPES:
        if isinstance(field, field_class):
            return kind
    return FieldType.UNSUPPORTED


def describe(model: type[Model]) -> list[FieldInfo]:
    meta = model._meta
    relation_names = meta.fk_fields | meta.o2o_fields
    hidden = (
        meta.backward_fk_fields
        | meta.backward_o2o_fields
        | {meta.fields_map[name].source_field for name in relation_names}
        | {name for name in meta.m2m_fields if meta.fields_map[name]._generated}
    )
    return [
        _field_info(model, name, field)
        for name, field in meta.fields_map.items()
        if name not in hidden
    ]


def _field_info(model: type[Model], name: str, field: Field) -> FieldInfo:
    kind = field_type(field)
    if kind is FieldType.FK and field.source_field not in model._meta.fields_db_projection:
        kind = FieldType.UNSUPPORTED
    min_value, max_value, decimal_places = _bounds(field, kind)
    auto_now = bool(getattr(field, "auto_now", False) or getattr(field, "auto_now_add", False))
    editable = not (
        (field.pk and field.generated) or auto_now or kind in (FieldType.M2M, FieldType.UNSUPPORTED)
    )
    return FieldInfo(
        name=name,
        label=name.replace("_", " ").capitalize(),
        type=kind,
        nullable=field.null,
        pk=field.pk,
        unique=field.unique and kind is not FieldType.M2M,
        editable=editable,
        max_length=field.max_length if kind is FieldType.STR else None,
        choices=[(member.value, member.name) for member in field.enum_type] if kind is FieldType.ENUM else None,
        has_default=field.default is not None or field.generated or auto_now,
        relation=_relation(field, kind),
        column=_column(model, name, field, kind),
        min_value=min_value,
        max_value=max_value,
        decimal_places=decimal_places,
        default=_static_default(field, kind, auto_now),
    )


def _static_default(field: Field, kind: FieldType, auto_now: bool) -> Any:
    default = field.default
    if default is None or callable(default) or field.generated or auto_now:
        return None
    try:
        if kind is FieldType.ENUM:
            return field.enum_type(default)
        if kind is FieldType.JSON and isinstance(default, (str, bytes)):
            return field.decoder(default)
    except Exception:
        return None
    return default


def _bounds(field: Field, kind: FieldType) -> tuple[Any, Any, int | None]:
    if kind is FieldType.INT:
        constraints = field.constraints
        return constraints.get("ge"), constraints.get("le"), None
    if kind is FieldType.DECIMAL:
        digits = getattr(field, "max_digits", None)
        places = getattr(field, "decimal_places", None)
        if digits is None or places is None:
            return None, None, places
        nines = (9,) * digits
        return Decimal((1, nines, -places)), Decimal((0, nines, -places)), places
    return None, None, None


def _relation(field: Field, kind: FieldType) -> Relation | None:
    if kind is FieldType.FK:
        return Relation("fk", model_key(field.related_model), field.to_field)
    if kind is FieldType.M2M:
        return Relation("m2m", model_key(field.related_model), field.related_model._meta.pk_attr)
    return None


def _column(model: type[Model], name: str, field: Field, kind: FieldType) -> str:
    projection = model._meta.fields_db_projection
    if isinstance(field, ForeignKeyFieldInstance):
        return projection.get(field.source_field, field.source_field)
    return projection.get(name, name)


def _key_field(model: type[Model]) -> Field:
    field = model._meta.pk
    seen = set()
    while field_type(field) is FieldType.FK and id(field) not in seen:
        seen.add(id(field))
        field = field.to_field_instance
    return field


def parse_pk(model: type[Model], raw: str) -> Any:
    field = _key_field(model)
    kind = field_type(field)
    if kind is FieldType.INT:
        if not _INTEGER.fullmatch(raw):
            raise ValueError(f"invalid integer key: {raw!r}")
        value = int(raw)
        bounds = field.constraints
        if not bounds["ge"] <= value <= bounds["le"]:
            raise ValueError(f"integer key out of range: {raw!r}")
        return value
    if kind is FieldType.UUID:
        return uuid.UUID(raw)
    if kind in (FieldType.STR, FieldType.TEXT):
        if not raw:
            raise ValueError("empty key")
        return raw
    raise ValueError(f"unsupported key type for {model.__name__}")


def to_dict(obj: Model) -> dict[str, Any]:
    return {column: getattr(obj, name) for name, column in obj._meta.fields_db_projection.items()}


_NAMING_FIELDS = ("name", "title", "full_name", "email", "username", "code", "slug", "label", "number")


_unnamed: dict[str, frozenset[str]] = {}


def hide_from_names(sensitive: Mapping[str, set[str]]) -> None:
    for key, names in sensitive.items():
        _unnamed[key] = frozenset(names)


def _naming_value(obj: Model) -> str | None:
    fields = type(obj)._meta.fields_map
    hidden = _unnamed.get(model_key(type(obj)), frozenset())
    for name in _NAMING_FIELDS:
        field = None if name in hidden else fields.get(name)
        if isinstance(field, CharField) and not isinstance(field, CharEnumFieldInstance):
            value = getattr(obj, name, None)
            if isinstance(value, str) and value.strip():
                return value
    return None


def repr_of(obj: Model) -> str:
    if type(obj).__str__ is Model.__str__:
        return _naming_value(obj) or f"{type(obj).__name__} #{obj.pk}"
    return str(obj)


def indexed(model: type[Model], name: str) -> bool:
    fields = model._meta.fields_map
    field = fields.get(name)
    if field is None:
        return True
    source = getattr(field, "source_field", None) or name
    stored = fields.get(source, field)
    if any(item.pk or item.unique or item.index for item in (field, stored)):
        return True
    names = {name, source, model._meta.fields_db_projection.get(source, source)}
    for entry in (*(model._meta.indexes or ()), *(model._meta.unique_together or ())):
        first = _first_column(entry)
        if first is None:
            continue
        found = fields.get(first)
        if first in names or (found is not None and getattr(found, "source_field", None) in names):
            return True
    return False


def _first_column(entry: Any) -> str | None:
    if isinstance(entry, Index):
        return entry.fields[0] if entry.fields else None
    if isinstance(entry, str):
        return entry
    if isinstance(entry, (list, tuple)) and entry and isinstance(entry[0], str):
        return entry[0]
    return None
