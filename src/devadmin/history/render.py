import json
import re
from dataclasses import dataclass
from datetime import UTC, datetime, tzinfo
from typing import Any

from devadmin.adapters.base import FieldInfo
from devadmin.history.diff import CHANGED
from devadmin.history.encoding import SENSITIVE, safe_text
from devadmin.history.records import ChangeRecord

EMPTY = "-"
PLACEHOLDER = "\ufffd"
_LINE_BREAKING = re.compile("[\x00-\x1f\x7f-\x9f\u061c\u200b\u200e\u200f\ufeff\u2028\u2029\u202a-\u202e\u2066-\u2069\ud800-\udfff]")
_INVISIBLE = re.compile("[\x00-\x08\x0b\x0c\x0e-\x1f\x7f-\x9f\u061c\u200b\u200e\u200f\ufeff\u2028\u2029\u202a-\u202e\u2066-\u2069\ud800-\udfff]")


@dataclass(frozen=True)
class DiffRow:
    label: str
    old: str
    new: str
    removed: bool
    sensitive: bool


def printable_line(text: Any) -> str:
    return _LINE_BREAKING.sub(PLACEHOLDER, text if isinstance(text, str) else safe_text(text))


def printable_text(text: Any) -> str:
    return _INVISIBLE.sub(PLACEHOLDER, text if isinstance(text, str) else safe_text(text))


def render_change(change: ChangeRecord, current_fields: list[FieldInfo], zone: tzinfo = UTC) -> list[DiffRow]:
    try:
        return _rows(change, current_fields, zone)
    except Exception:
        return [DiffRow("(unreadable change)", EMPTY, EMPTY, False, False)]


def _rows(change: Any, current_fields: list[FieldInfo], zone: tzinfo) -> list[DiffRow]:
    position = {field.name: index for index, field in enumerate(current_fields)}
    labels = change.field_labels if isinstance(change.field_labels, dict) else {}
    is_snapshot = change.op == "delete"
    stored = change.snapshot if is_snapshot else change.changes
    if not isinstance(stored, dict):
        return []
    present = sorted((name for name in stored if name in position), key=position.__getitem__)
    removed = [name for name in stored if name not in position]
    return [
        _row(name, stored[name], labels.get(name), is_snapshot, name not in position, zone)
        for name in present + removed
    ]


def _row(name: Any, stored: Any, label_entry: Any, is_snapshot: bool, removed: bool, zone: tzinfo) -> DiffRow:
    label, kind, marked = _label(name, label_entry)
    if is_snapshot:
        if marked or (stored == SENSITIVE and kind != "json"):
            return DiffRow(label, "", "", removed, True)
        return DiffRow(label, _display(stored, kind, zone), EMPTY, removed, False)
    if marked or stored == CHANGED:
        return DiffRow(label, "", "", removed, True)
    if isinstance(stored, dict) and ("old" in stored or "new" in stored):
        old, new = _display(stored.get("old"), kind, zone), _display(stored.get("new"), kind, zone)
        return DiffRow(label, old, new, removed, False)
    return DiffRow(label, EMPTY, _display(stored, kind, zone), removed, False)


def _label(name: Any, entry: Any) -> tuple[str, str | None, bool]:
    fallback = printable_line(safe_text(name))
    if not isinstance(entry, dict):
        return fallback, None, False
    label = entry.get("label")
    kind = entry.get("type")
    return (
        printable_line(label) if isinstance(label, str) and label else fallback,
        kind if isinstance(kind, str) else None,
        entry.get("sensitive") is True,
    )


def display_value(value: Any, kind: str | None, zone: tzinfo = UTC) -> str:
    return _display(value, kind, zone)


def _display(value: Any, kind: str | None, zone: tzinfo) -> str:
    try:
        text = _text(value, kind, zone)
    except Exception:
        text = safe_text(value)
    return printable_text(text)


def _text(value: Any, kind: str | None, zone: tzinfo) -> str:
    if value is None:
        return EMPTY
    if kind == "datetime" and isinstance(value, str):
        return _moment(value, zone)
    if kind == "json":
        return _json(value, indent=2)
    if isinstance(value, dict):
        keys = set(value)
        if kind in ("fk", None) and "pk" in keys and keys <= {"pk", "repr"}:
            return _foreign_key(value["pk"], value.get("repr"))
        if kind in ("enum", None) and keys == {"value", "label"}:
            return _scalar(value["label"])
        if kind in ("unsupported", None) and keys == {"bytes"} and type(value["bytes"]) is int:
            return f"{value['bytes']} bytes"
    return _scalar(value)


def _moment(text: str, zone: tzinfo) -> str:
    try:
        value = datetime.fromisoformat(text)
        if value.utcoffset() is None:
            return text
        local = value.astimezone(zone)
    except (ValueError, OverflowError):
        return text
    return text if local.utcoffset() == value.utcoffset() else local.isoformat()


def _foreign_key(pk: Any, repr: Any) -> str:
    key = f"#{_scalar(pk)}"
    if repr is None:
        return key
    return f"{printable_line(_scalar(repr))} ({key})"


def _scalar(value: Any) -> str:
    if value is None:
        return EMPTY
    if isinstance(value, bool):
        return "yes" if value else "no"
    if isinstance(value, str):
        return value
    if isinstance(value, (int, float)):
        return str(value)
    return _json(value)


def _json(value: Any, indent: int | None = None) -> str:
    try:
        return json.dumps(value, ensure_ascii=False, sort_keys=True, indent=indent, default=safe_text)
    except Exception:
        return safe_text(value)
