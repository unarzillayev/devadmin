import uuid
from decimal import Decimal

import pytest

from devadmin.adapters.base import FieldInfo, FieldType
from devadmin.core.values import parse_scalar


def info(kind: FieldType, **extra) -> FieldInfo:
    values = {
        "name": "value",
        "label": "Value",
        "type": kind,
        "nullable": False,
        "pk": False,
        "unique": False,
        "editable": True,
        "max_length": None,
        "choices": None,
        "has_default": False,
        "relation": None,
        "column": "value",
    }
    return FieldInfo(**{**values, **extra})


def test_text_is_returned_as_is():
    assert parse_scalar(info(FieldType.STR), " a ") == " a "
    assert parse_scalar(info(FieldType.TEXT), "") == ""
    assert parse_scalar(info(FieldType.TEXT), "x" * 10_000) == "x" * 10_000


@pytest.mark.parametrize("kind", [FieldType.STR, FieldType.TEXT])
@pytest.mark.parametrize("text", ["a\x00b", "\x00", "a\ud800", "\udfff"])
def test_text_with_nul_or_lone_surrogates_is_rejected(kind, text):
    with pytest.raises(ValueError):
        parse_scalar(info(kind), text)


def test_text_longer_than_max_length_is_rejected():
    code = info(FieldType.STR, max_length=10)
    assert parse_scalar(code, "x" * 10) == "x" * 10
    assert parse_scalar(code, "\u00e9" * 10) == "\u00e9" * 10
    with pytest.raises(ValueError):
        parse_scalar(code, "x" * 11)
    assert parse_scalar(info(FieldType.STR), "x" * 1000) == "x" * 1000


def test_integers_use_the_field_bounds():
    small = info(FieldType.INT, min_value=-32768, max_value=32767)
    assert parse_scalar(small, "32767") == 32767 and parse_scalar(small, "-32768") == -32768
    for text in ("32768", "-32769", "1.0", "+1", " 1", "1e3", "abc", "", "9" * 5000):
        with pytest.raises(ValueError):
            parse_scalar(small, text)


def test_integers_without_bounds_use_the_int64_range():
    plain = info(FieldType.INT)
    assert parse_scalar(plain, str(2**63 - 1)) == 2**63 - 1 and parse_scalar(plain, str(-(2**63))) == -(2**63)
    for text in (str(2**63), str(-(2**63) - 1)):
        with pytest.raises(ValueError):
            parse_scalar(plain, text)


def test_decimals_use_scale_and_bounds():
    price = info(FieldType.DECIMAL, min_value=Decimal("-999.99"), max_value=Decimal("999.99"), decimal_places=2)
    assert parse_scalar(price, "999.99") == Decimal("999.99")
    assert parse_scalar(price, "-999.99") == Decimal("-999.99")
    assert parse_scalar(price, "1.500") == Decimal("1.5") and parse_scalar(price, "7") == Decimal("7")
    for text in ("1000", "-1000.00", "1.001", "1e2", "NaN", "Infinity", "1,5", ".5", "5.", ""):
        with pytest.raises(ValueError):
            parse_scalar(price, text)


def test_decimals_without_bounds_allow_forty_significant_digits():
    plain = info(FieldType.DECIMAL)
    forty = "1" * 20 + "." + "1" * 20
    assert parse_scalar(plain, forty) == Decimal(forty)
    assert parse_scalar(plain, "000" + "1" * 37 + ".300") == Decimal("1" * 37 + ".3")
    with pytest.raises(ValueError):
        parse_scalar(plain, "1" * 21 + "." + "1" * 20)


def test_uuids_accept_only_the_canonical_spellings():
    value = uuid.uuid4()
    field = info(FieldType.UUID)
    assert parse_scalar(field, str(value)) == value
    assert parse_scalar(field, value.hex) == value
    assert parse_scalar(field, str(value).upper()) == value
    hyphenated = str(value)
    for text in (
        "not-a-uuid",
        "{" + hyphenated + "}",
        "urn:uuid:" + hyphenated,
        " " + hyphenated,
        hyphenated + " ",
        hyphenated.replace("-", "_"),
        hyphenated.replace("-", "")[:31],
        value.hex[:8] + "-" + value.hex[8:],
        hyphenated[:-1] + "\u0661",
        "\uff11" * 32,
        "",
    ):
        with pytest.raises(ValueError):
            parse_scalar(field, text)


@pytest.mark.parametrize("kind", [FieldType.BOOL, FieldType.DATE, FieldType.FK, FieldType.JSON, FieldType.FLOAT])
def test_other_types_cannot_be_read(kind):
    with pytest.raises(ValueError):
        parse_scalar(info(kind), "1")


def test_integers_ignore_any_number_of_leading_zeros():
    plain = info(FieldType.INT)
    assert parse_scalar(plain, "0" * 5000 + "7") == 7
    assert parse_scalar(plain, "-" + "0" * 5000) == 0
    assert parse_scalar(plain, "-" + "0" * 5000 + "12") == -12
    small = info(FieldType.INT, min_value=-32768, max_value=32767)
    assert parse_scalar(small, "0" * 30 + "32767") == 32767


@pytest.mark.parametrize("text", ["9" * 5000, "-" + "9" * 5000, "1" + "0" * 4400, "9" * 21, "x" * 5000])
def test_unacceptable_integers_have_a_short_fixed_message(text):
    for field in (info(FieldType.INT), info(FieldType.INT, min_value=-32768, max_value=32767)):
        with pytest.raises(ValueError) as caught:
            parse_scalar(field, text)
        message = str(caught.value)
        assert "Exceeds" not in message and len(message) < 100
        assert text[:30] not in message


@pytest.mark.parametrize("field, accepted, rejected", [
    (info(FieldType.INT, min_value=0), ["0", "9223372036854775807"], ["-1", "9223372036854775808"]),
    (info(FieldType.INT, max_value=10), ["10", "-9223372036854775808"], ["11", "-9223372036854775809"]),
    (info(FieldType.DECIMAL, min_value=Decimal("0")), ["0", "123456"], ["-0.01"]),
    (info(FieldType.DECIMAL, max_value=Decimal("10")), ["10", "-99999"], ["10.01"]),
])
def test_one_sided_bounds_are_checked_on_their_own(field, accepted, rejected):
    for text in accepted:
        parse_scalar(field, text)
    for text in rejected:
        with pytest.raises(ValueError):
            parse_scalar(field, text)


def test_size_caps():
    with pytest.raises(ValueError):
        parse_scalar(info(FieldType.INT, min_value=-(10**30), max_value=10**30), "1" + "0" * 20)
    assert parse_scalar(info(FieldType.INT, min_value=-(10**30), max_value=10**30), "1" + "0" * 19) == 10**19
    with pytest.raises(ValueError):
        parse_scalar(info(FieldType.DECIMAL), "0." + "1" * 41)


def test_range_checks_name_the_limit_that_failed():
    from devadmin.core.values import (
        ABOVE_MAX,
        BELOW_MIN,
        TOO_LARGE,
        TOO_MANY_DECIMAL_PLACES,
        decimal_problem,
        integer_problem,
        whole_number,
    )

    small = info(FieldType.INT, min_value=-5, max_value=5)
    assert integer_problem(small, -6) == BELOW_MIN
    assert integer_problem(small, 6) == ABOVE_MAX
    assert integer_problem(small, 5) is None
    assert integer_problem(info(FieldType.INT), 2**63) == ABOVE_MAX
    assert integer_problem(info(FieldType.INT), None) == TOO_LARGE
    assert whole_number("-" + "0" * 5000 + "42") == -42
    assert whole_number("9" * 21) is None
    price = info(FieldType.DECIMAL, min_value=Decimal("0"), max_value=Decimal("10"), decimal_places=2)
    assert decimal_problem(price, Decimal("-0.01")) == BELOW_MIN
    assert decimal_problem(price, Decimal("10.01")) == ABOVE_MAX
    assert decimal_problem(price, Decimal("1.005")) == TOO_MANY_DECIMAL_PLACES
    assert decimal_problem(price, Decimal("1.500")) is None
    assert decimal_problem(info(FieldType.DECIMAL), Decimal("1" * 41)) == TOO_LARGE
    assert decimal_problem(info(FieldType.DECIMAL), Decimal("1" * 40)) is None
    assert decimal_problem(info(FieldType.DECIMAL), Decimal("1" + "0" * 40)) == TOO_LARGE
    assert decimal_problem(info(FieldType.DECIMAL), Decimal("0." + "0" * 50 + "1")) is None
    assert decimal_problem(info(FieldType.DECIMAL), Decimal("0." + "1" * 41)) == TOO_LARGE
    assert decimal_problem(info(FieldType.DECIMAL), Decimal("0")) is None


def test_decimal_places_are_reported_before_size():
    from devadmin.core.values import TOO_LARGE, TOO_MANY_DECIMAL_PLACES, decimal_problem

    price = info(FieldType.DECIMAL, min_value=Decimal("-99999999.99"), max_value=Decimal("99999999.99"), decimal_places=2)
    assert decimal_problem(price, Decimal("1." + "1" * 45)) == TOO_MANY_DECIMAL_PLACES
    assert decimal_problem(price, Decimal("1" * 41)) == TOO_LARGE


@pytest.mark.parametrize("text", ["--5", "", "abc", "-", "+5", "5 ", "\u0661", "1.0"])
def test_whole_number_checks_its_own_input(text):
    from devadmin.core.values import whole_number

    with pytest.raises(ValueError) as caught:
        whole_number(text)
    assert str(caught.value) == "not a whole number"


def test_whole_number_reads_valid_text():
    from devadmin.core.values import whole_number

    assert whole_number("-0042") == -42 and whole_number("0") == 0 and whole_number("9" * 21) is None
