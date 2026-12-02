from collections.abc import Callable, Mapping
from dataclasses import dataclass, field
from typing import Any

from devadmin.adapters.base import FieldInfo, FieldType
from devadmin.core.binding import stored_key
from devadmin.core.paths import Schema
from devadmin.core.values import parse_scalar

MAX_LINKS = 500
LINK_BUDGET = 800
MAX_KEY_TEXT = 1000
SHOWN_BAD_KEYS = 5
TOO_MANY = f"More than {MAX_LINKS} links: too many to edit here."
NO_ROOM = "Too many links in this form to edit them all here; save the other link fields first."
OVER_LIMIT = f"At most {MAX_LINKS} links can be set here."


def target_key(schema: Schema, info: FieldInfo) -> FieldInfo | None:
    if info.type is not FieldType.M2M or info.relation is None:
        return None
    target = schema.get(info.relation.target)
    if target is None:
        return None
    key = target.get(info.relation.target_pk)
    if key is None:
        key = next((candidate for candidate in target.values() if candidate.pk), None)
    if key is None:
        return None
    return stored_key(schema, key)


def key_text(value: Any) -> str:
    return str(value)


@dataclass
class Submitted:
    present: bool
    keys: list[Any] = field(default_factory=list)
    bad: list[str] = field(default_factory=list)


def read_submitted(values: list[Any], key: FieldInfo, known: Mapping[str, Any]) -> Submitted:
    if not values:
        return Submitted(False)
    result = Submitted(True)
    seen: set[str] = set()
    for value in values:
        if not isinstance(value, str):
            result.bad.append("?")
            continue
        if value in known:
            parsed = known[value]
        elif value.strip() == "":
            continue
        else:
            try:
                if len(value) > MAX_KEY_TEXT:
                    raise ValueError(value)
                parsed = parse_scalar(key, value.strip())
            except ValueError:
                result.bad.append(value[:50])
                continue
        text = key_text(parsed)
        if text not in seen:
            seen.add(text)
            result.keys.append(parsed)
    return result


def choice_message(texts: list[str]) -> str:
    shown = ", ".join(texts[:SHOWN_BAD_KEYS])
    more = f" and {len(texts) - SHOWN_BAD_KEYS} more" if len(texts) > SHOWN_BAD_KEYS else ""
    return f"Not a valid choice: {shown}{more}."


def bad_keys_message(bad: list[str]) -> str:
    return choice_message([repr(text) for text in bad])


def missing_keys_message(keys: list[Any]) -> str:
    return choice_message([f"#{key_text(key)[:50]}" for key in keys])


@dataclass(frozen=True)
class Plan:
    add: list[Any]
    remove: list[Any]
    final: list[Any]


def plan_links(current: list[Any], visible: set[str], wanted: list[Any], allowed: Callable[[Any], bool]) -> Plan:
    linked = {key_text(key) for key in current}
    hidden = [key for key in current if key_text(key) not in visible]
    wanted_texts = {key_text(key) for key in wanted}
    add = [key for key in wanted if key_text(key) not in linked and allowed(key)]
    remove = [key for key in current if key_text(key) in visible and key_text(key) not in wanted_texts]
    removed = {key_text(key) for key in remove}
    final = [key for key in current if key_text(key) not in removed] + add
    if hidden:
        kept = {key_text(key) for key in final}
        final += [key for key in hidden if key_text(key) not in kept]
    return Plan(add, remove, final)
