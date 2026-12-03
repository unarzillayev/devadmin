import json
import math
import re
import uuid
from collections.abc import Callable, Mapping
from dataclasses import dataclass
from datetime import UTC, date, datetime, time, tzinfo
from decimal import Decimal
from enum import Enum
from typing import Any, NamedTuple

from devadmin.adapters.base import FieldInfo, FieldType
from devadmin.core.binding import BoundAdmin
from devadmin.history.encoding import DEPTH_LIMIT, depth_exceeds
from devadmin.core.values import (
    ABOVE_MAX,
    BELOW_MIN,
    MAX_SIGNIFICANT_DIGITS,
    TOO_LARGE,
    TOO_MANY_DECIMAL_PLACES,
    decimal_problem,
    encodable,
    integer_problem,
    whole_number,
)

MAX_VALUE_LENGTH = 1_000_000
REQUIRED = "This field is required."
INVALID_CHOICE = "Not a valid choice."
INVALID_JSON = "Enter valid JSON."
TOO_DEEP_JSON = f"JSON nested more than {DEPTH_LIMIT} levels deep cannot be saved."
BLANK_OPTION = ("", "---------")

_INTEGER = re.compile(r"-?[0-9]+")
_DECIMAL = re.compile(r"[+-]?(?:[0-9]+(?:\.[0-9]*)?|\.[0-9]+)")
_DATE = re.compile(r"[0-9]{4}-[0-9]{2}-[0-9]{2}")
_TIME = re.compile(r"[0-9]{2}:[0-9]{2}(?::[0-9]{2}(?:\.[0-9]{1,6})?)?")
_DATETIME = re.compile(
    r"[0-9]{4}-[0-9]{2}-[0-9]{2}T[0-9]{2}:[0-9]{2}(?::[0-9]{2}(?:\.[0-9]{1,6})?)?(?:Z|[+-][0-9]{2}:[0-9]{2})?"
)
_STRINGS = frozenset({FieldType.STR, FieldType.TEXT})
_UNSTRIPPED = frozenset({FieldType.TEXT, FieldType.JSON})


@dataclass(frozen=True)
class FormField:
    info: FieldInfo
    widget: str
    readonly: bool
    is_new: bool = False

    @property
    def options(self) -> list[tuple[str, str]]:
        if self.info.type is FieldType.BOOL and self.info.nullable:
            return [BLANK_OPTION, ("1", "Yes"), ("0", "No")]
        if self.info.type is not FieldType.ENUM:
            return []
        choices = [(str(value), label) for value, label in self.info.choices or []]
        return [BLANK_OPTION, *choices] if self.info.nullable else choices


@dataclass
class FormResult:
    data: dict[str, Any]
    errors: dict[str, str]
    raw: dict[str, str]

    @property
    def ok(self) -> bool:
        return not self.errors


def _int(field: FieldInfo, text: str) -> int:
    if not _INTEGER.fullmatch(text):
        raise ValueError("Enter a whole number.")
    value = whole_number(text)
    problem = integer_problem(field, value)
    if problem is None:
        return value
    low, high = field.min_value, field.max_value
    if low is not None and high is not None:
        raise ValueError(f"Enter a whole number between {low} and {high}.")
    if problem == BELOW_MIN and low is not None:
        raise ValueError(f"Enter a whole number of at least {low}.")
    if problem == ABOVE_MAX and high is not None:
        raise ValueError(f"Enter a whole number of at most {high}.")
    raise ValueError("Enter a smaller number.")


def _decimal(field: FieldInfo, text: str) -> Decimal:
    if not _DECIMAL.fullmatch(text):
        raise ValueError("Enter a number.")
    value = Decimal(text)
    problem = decimal_problem(field, value)
    if problem is None:
        return value
    low, high = field.min_value, field.max_value
    if problem == TOO_MANY_DECIMAL_PLACES:
        raise ValueError(f"At most {field.decimal_places} decimal places.")
    outside = (low is not None and value < low) or (high is not None and value > high)
    if low is not None and high is not None and (problem != TOO_LARGE or outside):
        raise ValueError(f"Enter a number between {low} and {high}.")
    if problem == BELOW_MIN:
        raise ValueError(f"Enter a number of at least {low}.")
    if problem == ABOVE_MAX:
        raise ValueError(f"Enter a number of at most {high}.")
    raise ValueError(f"Enter a number with at most {MAX_SIGNIFICANT_DIGITS} digits.")


def _float(field: FieldInfo, text: str) -> float:
    if not _DECIMAL.fullmatch(text):
        raise ValueError("Enter a number.")
    value = float(text)
    if not math.isfinite(value):
        raise ValueError("Enter a number.")
    return value


def _valid_text(text: str) -> bool:
    try:
        text.encode("utf-8")
    except UnicodeEncodeError:
        return False
    return True


def _check_text(text: str) -> str:
    if "\x00" in text:
        raise ValueError("Null characters are not allowed.")
    if not _valid_text(text):
        raise ValueError("Enter valid text.")
    return text


def _str(field: FieldInfo, text: str) -> str:
    _check_text(text)
    if field.max_length is not None and len(text) > field.max_length:
        raise ValueError(f"At most {field.max_length} characters.")
    return text


def _text(field: FieldInfo, text: str) -> str:
    return _check_text(text)


def _date(field: FieldInfo, text: str) -> date:
    if not _DATE.fullmatch(text):
        raise ValueError("Enter a valid date.")
    try:
        return date.fromisoformat(text)
    except ValueError:
        raise ValueError("Enter a valid date.") from None


def _time(field: FieldInfo, text: str) -> time:
    if not _TIME.fullmatch(text):
        raise ValueError("Enter a valid time.")
    try:
        return time.fromisoformat(text).replace(tzinfo=UTC)
    except ValueError:
        raise ValueError("Enter a valid time.") from None


def _datetime(field: FieldInfo, text: str, zone: tzinfo = UTC) -> datetime:
    if not _DATETIME.fullmatch(text):
        raise ValueError("Enter a valid date and time.")
    try:
        value = datetime.fromisoformat(text)
        if value.tzinfo is None:
            moment = value.replace(tzinfo=zone).astimezone(UTC)
            skipped = moment.astimezone(zone).replace(tzinfo=None) != value
        else:
            moment, skipped = value.astimezone(UTC), False
    except (ValueError, OverflowError):
        raise ValueError("Enter a valid date and time.") from None
    if skipped:
        raise ValueError(f"This time does not exist in {_zone_name(zone)}: the clocks skip it.")
    return moment


def _zone_name(zone: tzinfo) -> str:
    return getattr(zone, "key", None) or str(zone)


def _enum(field: FieldInfo, text: str) -> Any:
    for value, _ in field.choices or []:
        if str(value) == text:
            return value
    raise ValueError(INVALID_CHOICE)


def _reject_constant(name: str) -> Any:
    raise ValueError(name)


def _finite_float(text: str) -> float:
    value = float(text)
    if not math.isfinite(value):
        raise ValueError(text)
    return value


def _json_strings_valid(value: Any) -> bool:
    pending = [value]
    while pending:
        item = pending.pop()
        if isinstance(item, str):
            if "\x00" in item or not _valid_text(item):
                return False
        elif isinstance(item, dict):
            pending.extend(item.keys())
            pending.extend(item.values())
        elif isinstance(item, list):
            pending.extend(item)
    return True


def _json(field: FieldInfo, text: str) -> Any:
    try:
        value = json.loads(text, parse_constant=_reject_constant, parse_float=_finite_float)
    except RecursionError:
        raise ValueError(TOO_DEEP_JSON) from None
    except ValueError:
        raise ValueError(INVALID_JSON) from None
    if depth_exceeds(value):
        raise ValueError(TOO_DEEP_JSON)
    if not _json_strings_valid(value):
        raise ValueError(INVALID_JSON)
    if value is None:
        if field.nullable:
            return None
        raise ValueError(REQUIRED)
    return value


def _uuid(field: FieldInfo, text: str) -> uuid.UUID:
    try:
        return uuid.UUID(text)
    except ValueError:
        raise ValueError("Enter a valid UUID.") from None


def _key(field: FieldInfo, text: str) -> str:
    return _check_text(text)


def _plain(value: Any) -> str:
    return str(value)


def _decimal_text(value: Decimal) -> str:
    return format(value, "f")


def _float_text(value: float) -> str:
    return format(Decimal(repr(value)), "f")


def _bool_text(value: Any) -> str:
    return "on" if value else ""


def _iso(value: date) -> str:
    return value.isoformat()


def _timespec(value: time | datetime) -> str:
    return "milliseconds" if value.microsecond // 1000 else "seconds"


def _time_text(value: time) -> str:
    if value.utcoffset() is not None:
        value = datetime.combine(date(2000, 1, 2), value).astimezone(UTC).time()
    clock = value.replace(tzinfo=None)
    return clock.isoformat(timespec=_timespec(clock))


def _datetime_text(value: datetime, zone: tzinfo = UTC) -> str:
    if value.tzinfo is not None:
        value = _converted(value, zone) or _converted(value, UTC) or value
    moment = value.replace(tzinfo=None)
    return moment.isoformat(timespec=_timespec(moment))


def _converted(value: datetime, zone: tzinfo) -> datetime | None:
    try:
        return value.astimezone(zone)
    except OverflowError:
        return None


def _enum_text(value: Any) -> str:
    return str(value.value if isinstance(value, Enum) else value)


def _json_text(value: Any) -> str:
    return json.dumps(value, ensure_ascii=False, indent=2, sort_keys=False)


class _Kind(NamedTuple):
    widget: str
    parse: Callable[[FieldInfo, str], Any] | None
    text: Callable[[Any], str]


_KINDS: dict[FieldType, _Kind] = {
    FieldType.INT: _Kind("number", _int, _plain),
    FieldType.DECIMAL: _Kind("number", _decimal, _decimal_text),
    FieldType.FLOAT: _Kind("number", _float, _float_text),
    FieldType.STR: _Kind("text", _str, _plain),
    FieldType.TEXT: _Kind("textarea", _text, _plain),
    FieldType.BOOL: _Kind("checkbox", None, _bool_text),
    FieldType.DATE: _Kind("date", _date, _iso),
    FieldType.DATETIME: _Kind("datetime-local", _datetime, _datetime_text),
    FieldType.TIME: _Kind("time", _time, _time_text),
    FieldType.ENUM: _Kind("select", _enum, _enum_text),
    FieldType.JSON: _Kind("json", _json, _json_text),
    FieldType.UUID: _Kind("text", _uuid, _plain),
    FieldType.FK: _Kind("autocomplete", _key, _plain),
    FieldType.M2M: _Kind("links", None, _plain),
    FieldType.UNSUPPORTED: _Kind("readonly", None, _plain),
}

_NULLABLE_BOOL: dict[str, bool | None] = {"": None, "1": True, "0": False}


def _widget(info: FieldInfo) -> str:
    if info.type is FieldType.BOOL and info.nullable:
        return "select"
    return _KINDS[info.type].widget


def _parse_bool(field: FieldInfo, raw: str | None) -> bool | None:
    if not field.nullable:
        return raw is not None and raw != ""
    text = (raw or "").strip()
    if text not in _NULLABLE_BOOL:
        raise ValueError(INVALID_CHOICE)
    return _NULLABLE_BOOL[text]


def _blank(field: FieldInfo, raw: str | None) -> bool:
    if raw is None:
        return True
    if field.type is FieldType.TEXT:
        return raw == ""
    return raw.strip() == ""


def parse_field(field: FieldInfo, raw: str | None, zone: tzinfo = UTC) -> Any:
    if raw is not None and len(raw) > MAX_VALUE_LENGTH:
        raise ValueError("Value is too long.")
    if field.type is FieldType.BOOL:
        return _parse_bool(field, raw)
    parse = _KINDS[field.type].parse
    if parse is None:
        raise ValueError("This field cannot be edited.")
    if _blank(field, raw):
        if field.nullable:
            return None
        if field.type in _STRINGS:
            return ""
        raise ValueError(REQUIRED)
    if field.type is FieldType.TEXT:
        text = raw.replace("\r\n", "\n")
    elif field.type in _UNSTRIPPED:
        text = raw
    else:
        text = raw.strip()
    if field.type is FieldType.DATETIME:
        return _datetime(field, text, zone)
    return parse(field, text)


def form_fields(admin: BoundAdmin, sensitive: set[str], *, is_new: bool, view_only: bool) -> list[FormField]:
    by_name = {info.name: info for info in admin.fields}
    hidden = set(sensitive) | admin.sensitive
    result = []
    for name in admin.form_fields:
        info = by_name.get(name)
        if info is None or name in hidden:
            continue
        widget = _widget(info)
        editable = info.editable or (info.type is FieldType.M2M and info.relation is not None)
        readonly = (
            view_only
            or not editable
            or name in admin.readonly_fields
            or widget == "readonly"
            or (info.pk and not is_new)
        )
        result.append(FormField(info=info, widget=widget, readonly=readonly, is_new=is_new))
    return result


def _omitted_on_create(field: FormField, raw: str | None) -> bool:
    info = field.info
    if not (info.has_default and _blank(info, raw)):
        return False
    if info.pk:
        return True
    return not info.nullable and info.type not in _STRINGS and info.type is not FieldType.BOOL


def _same_value(info: FieldInfo, first: Any, second: Any) -> bool:
    if info.type is FieldType.JSON:
        return json.dumps(first, sort_keys=True) == json.dumps(second, sort_keys=True)
    return type(first) is type(second) and first == second


def _line_endings(text: str) -> str:
    return text.replace("\r\n", "\n").replace("\r", "\n")


def _unchanged(info: FieldInfo, submitted: str, initial: str, zone: tzinfo) -> bool:
    if _line_endings(submitted) in (_line_endings(initial), _line_endings(encodable(initial))):
        return True
    try:
        initial_value = parse_field(info, initial, zone)
        if info.type is not FieldType.JSON and _value_text(info, initial_value, zone) != initial:
            return False
        return _same_value(info, parse_field(info, submitted, zone), initial_value)
    except ValueError:
        return False


def untouched(
    fields: list[FormField],
    submitted: Mapping[str, Any],
    initial: Mapping[str, str],
    zone: tzinfo = UTC,
    zones: Mapping[str, tzinfo] | None = None,
) -> bool:
    for field in fields:
        if field.readonly or field.widget == "links":
            continue
        name = field.info.name
        raw = submitted.get(name)
        if raw is not None and not isinstance(raw, str):
            return False
        text = ("on" if raw else "") if field.widget == "checkbox" else (raw or "")
        if not _unchanged(field.info, text, initial.get(name, ""), (zones or {}).get(name, zone)):
            return False
    return True


def parse_form(
    fields: list[FormField],
    submitted: Mapping[str, str],
    initial: Mapping[str, str] | None = None,
    zone: tzinfo = UTC,
    zones: Mapping[str, tzinfo] | None = None,
) -> FormResult:
    result = FormResult(data={}, errors={}, raw={})
    for field in fields:
        if field.readonly or field.widget == "links":
            continue
        info = field.info
        name = info.name
        field_zone = (zones or {}).get(name, zone)
        raw = submitted.get(name)
        if raw is not None and not isinstance(raw, str):
            result.raw[name] = ""
            result.errors[name] = "Enter a valid value."
            continue
        if field.widget == "checkbox":
            result.raw[name] = "on" if raw else ""
        else:
            result.raw[name] = "" if raw is None else raw
        if field.is_new:
            if _omitted_on_create(field, raw):
                continue
            if info.pk and _blank(info, raw):
                result.errors[name] = REQUIRED
                continue
        elif initial is not None and _unchanged(info, raw or "", initial.get(name, ""), field_zone):
            continue
        try:
            result.data[name] = parse_field(info, raw, field_zone)
        except ValueError as exc:
            result.errors[name] = str(exc)
    return result


def resolve_fk_values(
    fields: list[FormField], result: FormResult, convert: Callable[[FieldInfo, str], Any]
) -> None:
    for field in fields:
        name = field.info.name
        if field.readonly or field.info.type is not FieldType.FK or result.data.get(name) is None:
            continue
        try:
            result.data[name] = convert(field.info, result.data[name])
        except ValueError:
            del result.data[name]
            result.errors[name] = INVALID_CHOICE


def _value_text(info: FieldInfo, value: Any, zone: tzinfo = UTC) -> str:
    if value is None:
        return ""
    if info.type is FieldType.BOOL and info.nullable:
        return "1" if value else "0"
    try:
        if info.type is FieldType.DATETIME:
            return _datetime_text(value, zone)
        return _KINDS[info.type].text(value)
    except Exception:
        pass
    try:
        return str(value)
    except Exception:
        return ""


UNREADABLE = "The stored value cannot be read."


def stored_text(info: FieldInfo, stored: Any) -> str:
    if depth_exceeds(stored):
        raise ValueError(UNREADABLE)
    try:
        return _stored_text(info, stored)
    except (ValueError, TypeError, ArithmeticError, OverflowError, RecursionError):
        raise ValueError(UNREADABLE) from None


def _stored_text(info: FieldInfo, stored: Any) -> str:
    if stored is None:
        return ""
    kind = info.type
    if kind is FieldType.FK:
        if not (isinstance(stored, dict) and "pk" in stored):
            raise ValueError(stored)
        return _scalar_text(stored["pk"])
    if kind is FieldType.ENUM:
        if isinstance(stored, dict) and set(stored) == {"value", "label"}:
            stored = stored["value"]
        return _scalar_text(stored)
    if kind is FieldType.BOOL:
        if not isinstance(stored, bool):
            raise ValueError(stored)
        return _value_text(info, stored)
    if kind is FieldType.JSON:
        return _json_text(stored)
    if kind is FieldType.DATETIME:
        value = datetime.fromisoformat(_string(stored))
        if value.utcoffset() is None:
            return _datetime_text(value)
        return value.astimezone(UTC).isoformat()
    if kind is FieldType.TIME:
        return _time_text(time.fromisoformat(_string(stored)))
    if kind is FieldType.DATE:
        return date.fromisoformat(_string(stored)).isoformat()
    if kind is FieldType.DECIMAL:
        return _decimal_text(Decimal(_scalar_text(stored)))
    if kind is FieldType.FLOAT:
        if isinstance(stored, bool) or not isinstance(stored, (int, float)):
            raise ValueError(stored)
        return _float_text(float(stored))
    if kind is FieldType.INT:
        return _scalar_text(stored)
    if kind in (FieldType.STR, FieldType.TEXT, FieldType.UUID):
        return _string(stored)
    raise ValueError(kind)


def stored_value(info: FieldInfo, stored: Any, convert: Callable[[FieldInfo, str], Any] | None = None) -> Any:
    if stored is None:
        if info.nullable:
            return None
        raise ValueError(REQUIRED)
    kind = info.type
    if kind in _STRINGS:
        if not isinstance(stored, str):
            raise ValueError(UNREADABLE)
        if len(stored) > MAX_VALUE_LENGTH:
            raise ValueError("Value is too long.")
        return _str(info, stored) if kind is FieldType.STR else _text(info, stored)
    if kind is FieldType.BOOL:
        if not isinstance(stored, bool):
            raise ValueError(UNREADABLE)
        return stored
    if kind is FieldType.DATETIME:
        return _stored_moment(stored)
    if kind is FieldType.TIME:
        return _stored_clock(stored)
    text = stored_text(info, stored)
    if kind is FieldType.FK:
        key = _key(info, text)
        if convert is None:
            return key
        try:
            return convert(info, key)
        except ValueError:
            raise ValueError(INVALID_CHOICE) from None
    if kind is FieldType.JSON:
        return _json(info, text)
    parse = _KINDS[kind].parse
    if parse is None:
        raise ValueError("This field cannot be edited.")
    return parse(info, text)


def _stored_moment(stored: Any) -> datetime:
    try:
        value = datetime.fromisoformat(_string(stored))
        return value if value.utcoffset() is None else value.astimezone(UTC)
    except (ValueError, TypeError, OverflowError):
        raise ValueError(UNREADABLE) from None


def _stored_clock(stored: Any) -> time:
    try:
        return _utc_clock(time.fromisoformat(_string(stored)))
    except (ValueError, TypeError, OverflowError):
        raise ValueError(UNREADABLE) from None


def _utc_clock(value: time) -> time:
    if value.utcoffset() is not None:
        value = datetime.combine(date(2000, 1, 2), value).astimezone(UTC).time()
    return value.replace(tzinfo=UTC)


def _plain_value(value: Any) -> Any:
    return value.value if isinstance(value, Enum) else value


def same_value(info: FieldInfo, first: Any, second: Any) -> bool:
    first, second = _plain_value(first), _plain_value(second)
    if first is None or second is None:
        return first is None and second is None
    kind = info.type
    if kind is FieldType.JSON:
        return _same_value(info, first, second)
    if kind is FieldType.DATETIME and isinstance(first, datetime) and isinstance(second, datetime):
        if (first.utcoffset() is None) == (second.utcoffset() is None):
            return first == second
        return False
    if kind is FieldType.TIME and isinstance(first, time) and isinstance(second, time):
        return _utc_clock(first) == _utc_clock(second)
    if kind in (FieldType.INT, FieldType.DECIMAL, FieldType.FLOAT):
        numbers = (int, float, Decimal)
        if isinstance(first, bool) or isinstance(second, bool):
            return False
        return isinstance(first, numbers) and isinstance(second, numbers) and first == second
    return type(first) is type(second) and first == second


def _string(value: Any) -> str:
    if not isinstance(value, str):
        raise ValueError(value)
    return value


def _scalar_text(value: Any) -> str:
    if isinstance(value, bool) or not isinstance(value, (str, int)):
        raise ValueError(value)
    return str(value)


def _raw_value(field: FormField, raw_row: dict[str, Any]) -> Any:
    info = field.info
    if field.is_new and info.column not in raw_row:
        return info.default
    return raw_row.get(info.column)


def initial_values(fields: list[FormField], raw_row: dict[str, Any], zone: tzinfo = UTC) -> dict[str, str]:
    return {field.info.name: _value_text(field.info, _raw_value(field, raw_row), zone) for field in fields}


def field_zones(fields: list[FormField], raw_row: dict[str, Any], zone: tzinfo) -> dict[str, tzinfo]:
    zones = {}
    for field in fields:
        value = _raw_value(field, raw_row)
        aware = field.info.type is FieldType.DATETIME and isinstance(value, datetime) and value.tzinfo is not None
        zones[field.info.name] = UTC if aware and _converted(value, zone) is None else zone
    return zones
