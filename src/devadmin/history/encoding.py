import hashlib
import math
from datetime import date, datetime, time, timedelta
from decimal import Decimal
from enum import Enum
from typing import Any
from uuid import UUID

from devadmin.adapters.base import FieldInfo, FieldType

UNREPRESENTABLE = "<unrepresentable>"
SENSITIVE = {"sensitive": True}
DEPTH_LIMIT = 100
_NESTED = (dict, list, tuple)


class TooDeep(dict):
    pass


def _members(item: Any) -> list[Any]:
    return list(item.values()) if isinstance(item, dict) else list(item)


def _height(value: Any) -> int:
    heights: dict[int, int] = {}
    opened: set[int] = set()
    stack: list[tuple[Any, bool]] = [(value, False)]
    while stack:
        node, done = stack.pop()
        key = id(node)
        if done:
            opened.discard(key)
            height = 1
            for child in _members(node):
                if isinstance(child, _NESTED) and id(child) in heights:
                    height = max(height, heights[id(child)] + 1)
            heights[key] = height
            continue
        if key in heights or key in opened:
            continue
        opened.add(key)
        stack.append((node, True))
        for child in _members(node):
            if isinstance(child, _NESTED) and id(child) not in heights and id(child) not in opened:
                stack.append((child, False))
    return heights[id(value)]


def depth_exceeds(value: Any, limit: int = DEPTH_LIMIT) -> bool:
    if not isinstance(value, _NESTED):
        return False
    return _height(value) > limit


def copy_tree(value: Any) -> Any:
    if not isinstance(value, (dict, list)):
        return value
    copies: dict[int, Any] = {}
    root: Any = {} if isinstance(value, dict) else []
    copies[id(value)] = root
    pending = [(value, root)]
    while pending:
        source, target = pending.pop()
        items = source.items() if isinstance(source, dict) else enumerate(source)
        for key, child in items:
            copied = child
            if isinstance(child, (dict, list)):
                copied = copies.get(id(child))
                if copied is None:
                    copied = {} if isinstance(child, dict) else []
                    copies[id(child)] = copied
                    pending.append((child, copied))
            if isinstance(target, dict):
                target[key] = copied
            else:
                target.append(copied)
    return root


_CYCLE = hashlib.sha256(b"cycle").digest()


def _sized(data: bytes) -> bytes:
    return len(data).to_bytes(8, "big") + data


def _leaf(value: Any) -> bytes:
    tag = type(value).__name__.encode("utf-8", "replace")
    return b"V" + _sized(tag) + _sized(safe_repr(value).encode("utf-8", "replace"))


def _part(child: Any, memo: dict[int, bytes]) -> bytes:
    if isinstance(child, _NESTED):
        return b"C" + memo.get(id(child), _CYCLE)
    return _leaf(child)


def _node_digest(node: Any, memo: dict[int, bytes]) -> bytes:
    if isinstance(node, dict):
        hasher = hashlib.sha256(b"D")
        entries = sorted(((_leaf(key), child) for key, child in node.items()), key=lambda entry: entry[0])
    else:
        hasher = hashlib.sha256(b"T" if isinstance(node, tuple) else b"L")
        entries = [(b"", child) for child in node]
    hasher.update(len(entries).to_bytes(8, "big"))
    for key, child in entries:
        hasher.update(key)
        hasher.update(_part(child, memo))
    return hasher.digest()


def digest(value: Any) -> str:
    if not isinstance(value, _NESTED):
        return hashlib.sha256(_leaf(value)).hexdigest()
    memo: dict[int, bytes] = {}
    opened: set[int] = set()
    stack: list[tuple[Any, bool]] = [(value, False)]
    while stack:
        node, done = stack.pop()
        key = id(node)
        if done:
            opened.discard(key)
            memo[key] = _node_digest(node, memo)
            continue
        if key in memo or key in opened:
            continue
        opened.add(key)
        stack.append((node, True))
        for child in _members(node):
            if isinstance(child, _NESTED) and id(child) not in memo and id(child) not in opened:
                stack.append((child, False))
    return memo[id(value)].hex()


def too_deep_marker(value: Any) -> TooDeep:
    return TooDeep(too_deep=DEPTH_LIMIT, digest=digest(value))


class NonFinite(dict):
    pass


def has_non_finite(value: Any) -> bool:
    pending = [value]
    seen: set[int] = set()
    while pending:
        item = pending.pop()
        if isinstance(item, float) and not math.isfinite(item):
            return True
        if isinstance(item, _NESTED) and id(item) not in seen:
            seen.add(id(item))
            pending.extend(_members(item))
    return False


def non_finite_marker(value: Any) -> NonFinite:
    return NonFinite(non_finite=True, digest=digest(value))


def is_non_finite(value: Any) -> bool:
    return (
        isinstance(value, dict)
        and set(value) == {"non_finite", "digest"}
        and value["non_finite"] is True
        and isinstance(value["digest"], str)
    )


def unrecorded_kind(value: Any, label_entry: Any = None) -> str | None:
    flags = label_entry if isinstance(label_entry, dict) else {}
    if isinstance(value, TooDeep) or (flags.get("too_deep") is True and is_too_deep(value)):
        return "too_deep"
    if isinstance(value, NonFinite) or (flags.get("non_finite") is True and is_non_finite(value)):
        return "non_finite"
    return None


def is_too_deep(value: Any) -> bool:
    return (
        isinstance(value, dict)
        and set(value) == {"too_deep", "digest"}
        and value["too_deep"] == DEPTH_LIMIT
        and isinstance(value["digest"], str)
    )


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
    if isinstance(value, _NESTED) and depth_exceeds(value):
        return too_deep_marker(value)
    if field.type is FieldType.JSON and has_non_finite(value):
        return non_finite_marker(value)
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
