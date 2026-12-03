import json
from typing import Any

from devadmin.adapters.base import FieldInfo, FieldType, ModelInfo
from devadmin.history.encoding import (
    SENSITIVE,
    NonFinite,
    TooDeep,
    encode_row,
    encode_value,
    is_nan,
    link_fields,
    link_keys,
    safe_text,
    tracked_fields,
)
from devadmin.history.records import ChangeRecord

CHANGED = {"changed": True}


def build_change(
    op: str,
    info: ModelInfo,
    pk: Any,
    repr: str,
    before: dict | None,
    after: dict | None,
    fields: list[FieldInfo],
    sensitive: set[str],
    fk_reprs_before: dict[str, str],
    fk_reprs_after: dict[str, str],
    links_before: dict[str, Any] | None = None,
    links_after: dict[str, Any] | None = None,
    linked_from: list[dict[str, Any]] | None = None,
) -> ChangeRecord | None:
    if op not in ("create", "update", "delete"):
        raise ValueError(f"unknown op {op!r}")
    if op in ("create", "update") and after is None:
        raise ValueError(f"{op} needs the row after the change")
    if op in ("update", "delete") and before is None:
        raise ValueError(f"{op} needs the row before the change")

    if op == "create":
        changes = _created(after, fields, sensitive, fk_reprs_after)
        changes.update(_links_created(links_after or {}, fields, sensitive))
    elif op == "update":
        changes = _updated(before, after, fields, sensitive, fk_reprs_before, fk_reprs_after)
        changes.update(_links_updated(links_before or {}, links_after or {}, fields, sensitive))
        if not changes:
            return None
    else:
        changes = {"linked_from": linked_from} if linked_from else {}

    if op == "delete":
        snapshot = encode_row(before, fields, sensitive, fk_reprs_before)
        snapshot.update(_links_deleted(links_before or {}, fields, sensitive))
    else:
        snapshot = encode_row(after, fields, sensitive, fk_reprs_after)
    flags: dict[str, set[str]] = {}
    for name, value in snapshot.items():
        flags.setdefault(name, set()).update(_flags(value))
    for name, entry in changes.items():
        if isinstance(entry, dict):
            for side in ("old", "new"):
                flags.setdefault(name, set()).update(_flags(entry.get(side)))
    field_labels = {
        field.name: _field_label(field, sensitive, flags.get(field.name, set()))
        for field in fields
        if field.name in snapshot or (op != "delete" and field.name in changes)
    }
    return ChangeRecord(
        model_key=info.key,
        object_pk=safe_text(pk),
        object_repr=safe_text(repr),
        op=op,
        changes=changes,
        snapshot=snapshot,
        field_labels=field_labels,
    )


def _flags(value: Any) -> set[str]:
    if isinstance(value, TooDeep):
        return {"too_deep"}
    if isinstance(value, NonFinite):
        return {"non_finite"}
    return set()


def _field_label(field: FieldInfo, sensitive: set[str], flags: set[str] | None = None) -> dict[str, Any]:
    label: dict[str, Any] = {"label": field.label, "type": field.type.value}
    if field.name in sensitive:
        label["sensitive"] = True
    for flag in sorted(flags or ()):
        label[flag] = True
    return label


def _created(
    after: dict, fields: list[FieldInfo], sensitive: set[str], fk_reprs: dict[str, str]
) -> dict[str, Any]:
    changes = {}
    for field in tracked_fields(fields):
        value = after.get(field.column)
        if value is None:
            continue
        if field.name in sensitive:
            changes[field.name] = dict(CHANGED)
        else:
            changes[field.name] = {"old": None, "new": encode_value(value, field, fk_reprs.get(field.name))}
    return changes


def _links_created(after: dict[str, Any], fields: list[FieldInfo], sensitive: set[str]) -> dict[str, Any]:
    changes = {}
    for field in link_fields(fields):
        new = after.get(field.name)
        if field.name in sensitive or not isinstance(new, list) or not new:
            continue
        changes[field.name] = {"old": [], "new": new}
    return changes


def _links_updated(
    before: dict[str, Any], after: dict[str, Any], fields: list[FieldInfo], sensitive: set[str]
) -> dict[str, Any]:
    changes = {}
    for field in link_fields(fields):
        old, new = before.get(field.name), after.get(field.name)
        if field.name in sensitive or link_keys(old) is None or link_keys(new) is None:
            continue
        if link_keys(old) != link_keys(new):
            changes[field.name] = {"old": old, "new": new}
    return changes


def _links_deleted(before: dict[str, Any], fields: list[FieldInfo], sensitive: set[str]) -> dict[str, Any]:
    snapshot = {}
    for field in link_fields(fields):
        if field.name not in before:
            continue
        snapshot[field.name] = dict(SENSITIVE) if field.name in sensitive else before[field.name]
    return snapshot


def _updated(
    before: dict,
    after: dict,
    fields: list[FieldInfo],
    sensitive: set[str],
    fk_reprs_before: dict[str, str],
    fk_reprs_after: dict[str, str],
) -> dict[str, Any]:
    changes = {}
    for field in tracked_fields(fields):
        if field.column not in before or field.column not in after:
            continue
        old, new = before[field.column], after[field.column]
        if _same(old, new, field):
            continue
        if field.name in sensitive:
            changes[field.name] = dict(CHANGED)
        else:
            changes[field.name] = {
                "old": encode_value(old, field, fk_reprs_before.get(field.name)),
                "new": encode_value(new, field, fk_reprs_after.get(field.name)),
            }
    return changes


def _same(old: Any, new: Any, field: FieldInfo) -> bool:
    if field.type is FieldType.JSON:
        return _json_text(old, field) == _json_text(new, field)
    if is_nan(old) or is_nan(new):
        return is_nan(old) and is_nan(new)
    try:
        if old == new:
            return True
    except Exception:
        return encode_value(old, field) == encode_value(new, field)
    if isinstance(old, (dict, list)) and isinstance(new, (dict, list)):
        return encode_value(old, field) == encode_value(new, field)
    return False


def _json_text(value: Any, field: FieldInfo) -> str:
    return json.dumps(encode_value(value, field), sort_keys=True, default=repr)
