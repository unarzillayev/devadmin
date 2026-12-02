from collections.abc import Mapping
from dataclasses import dataclass

from devadmin.adapters.base import FieldInfo, FieldType

Schema = Mapping[str, Mapping[str, FieldInfo]]


class PathError(ValueError):
    pass


@dataclass(frozen=True)
class ResolvedPath:
    model_key: str
    field: FieldInfo
    hops: list[FieldInfo]


def resolve_path(schema: Schema, model_key: str, path: str) -> ResolvedPath:
    segments = path.split("__")
    hops: list[FieldInfo] = []
    current = model_key
    for segment in segments[:-1]:
        field = _field(schema, current, segment, path)
        if field.type is not FieldType.FK or field.relation is None:
            raise PathError(f"{path!r}: {current}.{segment} is a {field.type} field and cannot be followed")
        if field.relation.target not in schema:
            raise PathError(f"{path!r}: {current}.{segment} points at {field.relation.target}, which is not described")
        hops.append(field)
        current = field.relation.target
    return ResolvedPath(current, _field(schema, current, segments[-1], path), hops)


def _field(schema: Schema, model_key: str, name: str, path: str) -> FieldInfo:
    field = schema[model_key].get(name)
    if field is None:
        raise PathError(f"{path!r}: {model_key} has no field {name!r}")
    return field
