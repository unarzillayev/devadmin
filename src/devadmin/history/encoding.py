import math
from datetime import date, datetime, time, timedelta
from decimal import Decimal
from enum import Enum
from typing import Any
from uuid import UUID

from devadmin.adapters.base import FieldInfo, FieldType

UNREPRESENTABLE = "<unrepresentable>"
SENSITIVE = {"sensitive": True}


def safe_repr(value: Any) -> str:
    try:
        return repr(value)
    except Exception:
        return UNREPRESENTABLE


def safe_text(value: Any) -> str:
    try:
        return str(value)
    except Exception:
        return UNREPRESENTABLE


def encode_value(value: Any, field: FieldInfo, fk_repr: str | None = None) -> Any:
    try:
        return _encode_for_field(value, field, fk_repr)
    except Exception:
        return safe_repr(value)


def encode_row(
    raw: dict[str, Any], fields: list[FieldInfo], sensitive: set[str], fk_reprs: dict[str, str]
) -> dict[str, Any]:
    encoded = {}
    for field in tracked_fields(fields):
        if field.column not in raw:
            continue
        if field.name in sensitive:
            encoded[field.name] = dict(SENSITIVE)
        else:
            encoded[field.name] = encode_value(raw[field.column], field, fk_reprs.get(field.name))
    return encoded


def tracked_fields(fields: list[FieldInfo]) -> list[FieldInfo]:
    return [field for field in fields if field.type is not FieldType.M2M]


def link_fields(fields: list[FieldInfo]) -> list[FieldInfo]:
    return [field for field in fields if field.type is FieldType.M2M]


def encode_key(value: Any) -> Any:
    try:
        return _encode(value, ())
    except Exception:
        return safe_repr(value)


def _link_order(item: dict) -> tuple[int, Any]:
    pk = item.get("pk")
    if isinstance(pk, int) and not isinstance(pk, bool):
        return 0, pk
    return 1, safe_text(pk)


LINK_REPR_LIMIT = 100


def _short(text: str) -> str:
    return text if len(text) <= LINK_REPR_LIMIT else text[: LINK_REPR_LIMIT - 1] + "…"


def encode_links(items: list[tuple[Any, str | None]]) -> list[dict[str, Any]]:
    encoded: dict[str, dict[str, Any]] = {}
    for key, text in items:
        entry = {"pk": encode_key(key), "repr": None if text is None else _short(safe_text(text))}
        encoded.setdefault(safe_text(entry["pk"]), entry)
    return sorted(encoded.values(), key=_link_order)


def link_keys(value: Any) -> set[str] | None:
    if not isinstance(value, list):
        return None
    keys = set()
    for item in value:
        if not isinstance(item, dict) or "pk" not in item:
            return None
        keys.add(safe_text(item["pk"]))
    return keys


def _encode_for_field(value: Any, field: FieldInfo, fk_repr: str | None) -> Any:
    if value is None:
        return None
    if field.type is FieldType.FK:
        return {"pk": _encode(value, ()), "repr": fk_repr}
    if field.type is FieldType.ENUM and not isinstance(value, (Enum, bool)) and isinstance(value, (str, int)):
        return {"value": _encode(value, ()), "label": _choice_label(value, field.choices or [])}
    return _encode(value, ())


def is_nan(value: Any) -> bool:
    if isinstance(value, float):
        return math.isnan(value)
    if isinstance(value, Decimal):
        return value.is_nan()
    return False


def _has_decimal_text(value: int) -> bool:
    try:
        int.__repr__(value)
    except ValueError:
        return False
    return True


def _choice_label(value: Any, choices: list[tuple[Any, str]]) -> str:
    for choice, label in choices:
        if choice == value:
            return safe_text(label)
    return safe_text(value)


def _encode(value: Any, ancestors: tuple[int, ...]) -> Any:
    if value is None:
        return None
    if isinstance(value, Enum):
        label = value.name if isinstance(value.name, str) else safe_text(value)
        return {"value": _encode(value.value, ancestors), "label": label}
    if isinstance(value, int) and not isinstance(value, bool):
        return value if _has_decimal_text(value) else str(Decimal(value))
    if isinstance(value, (bool, str)):
        return value
    if isinstance(value, float):
        return value if math.isfinite(value) else repr(value)
    if isinstance(value, Decimal):
        return str(value)
    if isinstance(value, (datetime, date, time)):
        return value.isoformat()
    if isinstance(value, timedelta):
        return value.total_seconds()
    if isinstance(value, UUID):
        return str(value)
    if isinstance(value, (bytes, bytearray)):
        return {"bytes": len(value)}
    if isinstance(value, memoryview):
        return {"bytes": value.nbytes}
    if isinstance(value, (dict, list, tuple)):
        if id(value) in ancestors:
            return safe_repr(value)
        inner = (*ancestors, id(value))
        if isinstance(value, dict):
            return {
                key if isinstance(key, str) else safe_text(key): _encode(item, inner)
                for key, item in value.items()
            }
        return [_encode(item, inner) for item in value]
    return safe_repr(value)
