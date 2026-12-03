import re
import uuid
from decimal import Decimal
from typing import Any

from devadmin.adapters.base import FieldInfo, FieldType

_SURROGATES = re.compile("[\ud800-\udfff]")
BELOW_MIN = "below_min"
ABOVE_MAX = "above_max"
TOO_MANY_DECIMAL_PLACES = "too_many_decimal_places"
TOO_LARGE = "too_large"
MAX_INTEGER_DIGITS = 20
MAX_SIGNIFICANT_DIGITS = 40

_INTEGER = re.compile(r"-?[0-9]+")
_DECIMAL = re.compile(r"-?[0-9]{1,40}(\.[0-9]{1,40})?")
_INT64_MIN = -(2**63)
_INT64_MAX = 2**63 - 1
_NOT_A_WHOLE_NUMBER = "not a whole number"
_PROBLEMS = {
    BELOW_MIN: "the number is below the minimum",
    ABOVE_MAX: "the number is above the maximum",
    TOO_MANY_DECIMAL_PLACES: "the number has too many decimal places",
    TOO_LARGE: "the number has too many digits",
}
_UUID = re.compile(r"[0-9a-fA-F]{32}|[0-9a-fA-F]{8}-[0-9a-fA-F]{4}-[0-9a-fA-F]{4}-[0-9a-fA-F]{4}-[0-9a-fA-F]{12}")


def parse_scalar(field: FieldInfo, text: str) -> Any:
    if field.type in (FieldType.STR, FieldType.TEXT):
        return _text(field, text)
    if field.type is FieldType.INT:
        return _integer(field, text)
    if field.type is FieldType.DECIMAL:
        return _decimal(field, text)
    if field.type is FieldType.UUID:
        if _UUID.fullmatch(text) is None:
            raise ValueError(f"{field.name}: {text!r} is not a UUID")
        return uuid.UUID(text)
    raise ValueError(f"{field.name}: a {field.type} value cannot be read from text")


def _text(field: FieldInfo, text: str) -> str:
    if "\x00" in text:
        raise ValueError(f"{field.name}: the text contains a NUL character")
    try:
        text.encode("utf-8")
    except UnicodeEncodeError:
        raise ValueError(f"{field.name}: the text is not valid UTF-8") from None
    if field.type is FieldType.STR and field.max_length is not None and len(text) > field.max_length:
        raise ValueError(f"{field.name}: the text is longer than {field.max_length} characters")
    return text


def whole_number(text: str) -> int | None:
    if _INTEGER.fullmatch(text) is None:
        raise ValueError(_NOT_A_WHOLE_NUMBER)
    digits = text.lstrip("-").lstrip("0") or "0"
    if len(digits) > MAX_INTEGER_DIGITS:
        return None
    return -int(digits) if text.startswith("-") else int(digits)


def integer_problem(field: FieldInfo, value: int | None) -> str | None:
    if value is None:
        return TOO_LARGE
    low = _INT64_MIN if field.min_value is None else field.min_value
    high = _INT64_MAX if field.max_value is None else field.max_value
    if value < low:
        return BELOW_MIN
    if value > high:
        return ABOVE_MAX
    return None


def _significant_digits_and_places(value: Decimal) -> tuple[int, int]:
    _, digits, exponent = value.as_tuple()
    if not isinstance(exponent, int):
        return MAX_SIGNIFICANT_DIGITS + 1, 0
    end = len(digits)
    while end > 0 and digits[end - 1] == 0 and exponent < 0:
        end -= 1
        exponent += 1
    start = 0
    while start < end and digits[start] == 0:
        start += 1
    if start == end:
        return 0, 0
    return end - start + max(exponent, 0), max(-exponent, 0)


def decimal_problem(field: FieldInfo, value: Decimal) -> str | None:
    significant, places = _significant_digits_and_places(value)
    if field.decimal_places is not None and places > field.decimal_places:
        return TOO_MANY_DECIMAL_PLACES
    if significant > MAX_SIGNIFICANT_DIGITS:
        return TOO_LARGE
    if field.min_value is not None and value < field.min_value:
        return BELOW_MIN
    if field.max_value is not None and value > field.max_value:
        return ABOVE_MAX
    return None


def _integer(field: FieldInfo, text: str) -> int:
    if _INTEGER.fullmatch(text) is None:
        raise ValueError(f"{field.name}: {_NOT_A_WHOLE_NUMBER}")
    value = whole_number(text)
    problem = integer_problem(field, value)
    if problem is not None:
        raise ValueError(f"{field.name}: {_PROBLEMS[problem]}")
    return value


def _decimal(field: FieldInfo, text: str) -> Decimal:
    if _DECIMAL.fullmatch(text) is None:
        raise ValueError(f"{field.name}: not a decimal number")
    value = Decimal(text)
    problem = decimal_problem(field, value)
    if problem is not None:
        raise ValueError(f"{field.name}: {_PROBLEMS[problem]}")
    return value


def encodable(text: str) -> str:
    return _SURROGATES.sub("\ufffd", text)
