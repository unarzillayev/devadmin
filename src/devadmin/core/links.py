from collections.abc import Callable, Mapping
from dataclasses import dataclass, field
from typing import Any

from devadmin.adapters.base import FieldInfo, FieldType
from devadmin.core.binding import stored_key
from devadmin.core.paths import Schema
from devadmin.core.values import parse_scalar

MAX_LINKS = 500
FORM_FIELDS = 1000
FORM_MARGIN = 10
LINK_INPUTS = 3
MAX_KEY_TEXT = 1000
MAX_RECORDED_LINKS = 20_000
SHOWN_BAD_KEYS = 5
TOO_MANY = f"More than {MAX_LINKS} links: too many to edit here."
NO_ROOM = "This form has too many inputs to edit these links here. Removing links from the fields above, saving and reloading the page lets you edit them."
OVER_LIMIT = f"At most {MAX_LINKS} links can be set here."


@dataclass
class Claim:
    need: int
    unit: int = 1
    limit: int = 0
    shares: bool = True
    fits: bool = False
    room: int = 0


def allot(budget: int, claims: list[Claim]) -> None:
    used = 0
    admitted = []
    for claim in claims:
        claim.fits = used + claim.need <= budget
        claim.room = 0
        if claim.fits:
            used += claim.need
            admitted.append(claim)
    sharing = [claim for claim in admitted if claim.shares]
    if not sharing:
        return
    share = max(budget - used, 0) // len(sharing)
    for claim in sharing:
        claim.room = max(0, min(claim.limit, share // max(claim.unit, 1)))


def room_message(room: int) -> str:
    if room == 0:
        return "This form cannot hold more links for this field. Removing links, saving and reloading the page leaves room for more."
    return f"At most {room} link{'' if room == 1 else 's'} can be added to this field in one save."


def hidden_note(count: int) -> str:
    if count == 1:
        return "1 linked row you cannot see is kept."
    return f"{count} linked rows you cannot see are kept."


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
    entries: list[list[Any]] = field(default_factory=list)
    bad: list[str] = field(default_factory=list)


def _candidates(value: str, key: FieldInfo) -> list[Any]:
    found: dict[str, Any] = {}
    if len(value) > MAX_KEY_TEXT:
        return []
    for text in dict.fromkeys((value, value.strip())):
        if text == "":
            continue
        try:
            parsed = parse_scalar(key, text)
        except ValueError:
            continue
        found.setdefault(key_text(parsed), parsed)
    return list(found.values())


def read_submitted(values: list[Any], key: FieldInfo, known: Mapping[str, Any]) -> Submitted:
    if not values:
        return Submitted(False)
    result = Submitted(True)
    for value in values:
        if not isinstance(value, str):
            result.bad.append("?")
            continue
        if value in known:
            result.entries.append([known[value]])
            continue
        if value.strip() == "":
            continue
        candidates = _candidates(value, key)
        if candidates:
            result.entries.append(candidates)
        else:
            result.bad.append(value[:50])
    return result


def resolve(entries: list[list[Any]], accepted: Callable[[str], bool]) -> tuple[list[Any], list[Any]]:
    keys: dict[str, Any] = {}
    missing: dict[str, Any] = {}
    for candidates in entries:
        chosen = next((candidate for candidate in candidates if accepted(key_text(candidate))), None)
        if chosen is None:
            missing.setdefault(key_text(candidates[0]), candidates[0])
        else:
            keys.setdefault(key_text(chosen), chosen)
    return list(keys.values()), list(missing.values())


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


def plan_links(
    current: list[Any],
    visible: set[str],
    wanted: list[Any],
    allowed: Callable[[Any], bool],
    shown: set[str] | None = None,
) -> Plan:
    seen = visible if shown is None else shown
    linked = {key_text(key) for key in current}
    hidden = [key for key in current if key_text(key) not in visible]
    wanted_texts = {key_text(key) for key in wanted}
    add = [key for key in wanted if key_text(key) not in linked and key_text(key) not in seen and allowed(key)]
    remove = [
        key
        for key in current
        if key_text(key) in visible and key_text(key) in seen and key_text(key) not in wanted_texts
    ]
    removed = {key_text(key) for key in remove}
    final = [key for key in current if key_text(key) not in removed] + add
    if hidden:
        kept = {key_text(key) for key in final}
        final += [key for key in hidden if key_text(key) not in kept]
    return Plan(add, remove, final)
