import json
import math
from datetime import UTC, date, datetime, time, timedelta, timezone
from decimal import Decimal
from enum import Enum, IntFlag
from typing import Any
from uuid import UUID, uuid4

import pytest

from devadmin.adapters.base import FieldInfo, FieldType, ModelInfo, Relation
from devadmin.history.diff import build_change
from devadmin.history.encoding import encode_row, encode_value
from devadmin.history.records import ActionRecord, ChangeRecord
from tests.app.models import Status


def _field(
    name: str,
    type: FieldType,
    *,
    column: str | None = None,
    pk: bool = False,
    nullable: bool = False,
    choices: list[tuple[Any, str]] | None = None,
    relation: Relation | None = None,
) -> FieldInfo:
    return FieldInfo(
        name=name,
        label=name.replace("_", " ").capitalize(),
        type=type,
        nullable=nullable,
        pk=pk,
        unique=pk,
        editable=not pk,
        max_length=None,
        choices=choices,
        has_default=False,
        relation=relation,
        column=column or name,
    )


@pytest.fixture
def book_info() -> ModelInfo:
    return ModelInfo(key="models.Book", name="Book", module="models", table="book", model=None)


@pytest.fixture
def book_fields() -> list[FieldInfo]:
    return [
        _field("id", FieldType.INT, pk=True),
        _field("title", FieldType.STR),
        _field("isbn", FieldType.STR),
        _field("price", FieldType.DECIMAL),
        _field("status", FieldType.ENUM, choices=[(member.value, member.name) for member in Status]),
        _field("published_on", FieldType.DATE, nullable=True),
        _field("meta", FieldType.JSON, nullable=True),
        _field("author", FieldType.FK, column="author_id", relation=Relation("fk", "models.Author", "id")),
        _field(
            "publisher",
            FieldType.FK,
            column="publisher_id",
            nullable=True,
            relation=Relation("fk", "models.Publisher", "id"),
        ),
        _field("tags", FieldType.M2M, relation=Relation("m2m", "models.Tag", "id")),
    ]


@pytest.fixture
def account_info() -> ModelInfo:
    return ModelInfo(key="models.Account", name="Account", module="models", table="account", model=None)


@pytest.fixture
def account_fields() -> list[FieldInfo]:
    return [
        _field("id", FieldType.INT, pk=True),
        _field("email", FieldType.STR),
        _field("password_hash", FieldType.STR, nullable=True),
        _field("is_superuser", FieldType.BOOL),
        _field("is_active", FieldType.BOOL),
        _field("api_token", FieldType.STR, nullable=True),
    ]


@pytest.fixture
def json_field() -> FieldInfo:
    return _field("meta", FieldType.JSON, nullable=True)


@pytest.fixture
def fk_field() -> FieldInfo:
    return _field("author", FieldType.FK, column="author_id", relation=Relation("fk", "models.Author", "id"))


@pytest.fixture
def enum_field() -> FieldInfo:
    return _field("status", FieldType.ENUM, choices=[(member.value, member.name) for member in Status])


def _book_row(**overrides: Any) -> dict[str, Any]:
    row = {
        "id": 1,
        "title": "T",
        "isbn": "978",
        "price": Decimal("9.90"),
        "status": Status.draft,
        "published_on": date(2026, 1, 2),
        "meta": {"k": 1},
        "author_id": 2,
        "publisher_id": None,
    }
    return {**row, **overrides}


class _BadRepr:
    def __repr__(self) -> str:
        raise RuntimeError("no repr")


class _BadEq:
    def __eq__(self, other: object) -> bool:
        raise RuntimeError("no eq")

    __hash__ = None

    def __repr__(self) -> str:
        return "BadEq"


class Color(Enum):
    red = Decimal("1.5")


def test_update_lists_only_changed_fields(book_info, book_fields):
    before = {"id": 1, "title": "Old", "price": Decimal("9.90"), "author_id": 2, "status": Status.draft}
    after = {**before, "title": "New", "author_id": 3}
    change = build_change("update", book_info, 1, "New", before, after, book_fields, set(), {"author": "Ann"}, {"author": "Bob"})
    assert change.changes == {
        "title": {"old": "Old", "new": "New"},
        "author": {"old": {"pk": 2, "repr": "Ann"}, "new": {"pk": 3, "repr": "Bob"}},
    }
    assert change.snapshot["price"] == "9.90"
    assert change.snapshot["status"] == {"value": "draft", "label": "draft"}


def test_unchanged_update_is_none(book_info, book_fields):
    row = {"id": 1, "title": "Same"}
    assert build_change("update", book_info, 1, "Same", row, dict(row), book_fields, set(), {}, {}) is None


def test_sensitive_field_never_stores_values(account_info, account_fields):
    before = {"id": 1, "email": "a@b.uz", "password_hash": "pbkdf2$OLD-SECRET"}
    after = {**before, "password_hash": "pbkdf2$NEW-SECRET"}
    change = build_change("update", account_info, 1, "a@b.uz", before, after, account_fields, {"password_hash"}, {}, {})
    assert change.changes == {"password_hash": {"changed": True}}
    assert change.snapshot["password_hash"] == {"sensitive": True}
    stored = json.dumps(change.__dict__)
    assert "OLD-SECRET" not in stored and "NEW-SECRET" not in stored


@pytest.mark.parametrize("value", [Decimal("1.10"), datetime.now(UTC), date.today(), time(1, 2), uuid4(), b"\x00\x01", Status.draft, {"a": [1, {"b": None}]}, object()])
def test_any_value_encodes_to_json(value, json_field):
    json.dumps(encode_value(value, json_field))


def test_delete_keeps_the_before_row(book_info, book_fields):
    change = build_change("delete", book_info, 1, "T", {"id": 1, "title": "T"}, None, book_fields, set(), {}, {})
    assert change.op == "delete" and change.snapshot["title"] == "T" and change.changes == {}


@pytest.mark.parametrize(
    ("value", "expected"),
    [
        (None, None),
        (True, True),
        (False, False),
        (7, 7),
        ("text", "text"),
        (1.5, 1.5),
        (Decimal("9.90"), "9.90"),
        (datetime(2026, 1, 2, 3, 4, 5), "2026-01-02T03:04:05"),
        (datetime(2026, 1, 2, 3, 4, 5, tzinfo=timezone(timedelta(hours=5))), "2026-01-02T03:04:05+05:00"),
        (date(2026, 1, 2), "2026-01-02"),
        (time(1, 2, 3), "01:02:03"),
        (timedelta(minutes=2), 120.0),
        (UUID("12345678-1234-5678-1234-567812345678"), "12345678-1234-5678-1234-567812345678"),
        (Status.published, {"value": "published", "label": "published"}),
        (Color.red, {"value": "1.5", "label": "red"}),
        (b"\x00\x01\x02", {"bytes": 3}),
        (bytearray(b"ab"), {"bytes": 2}),
        (memoryview(b"abcd"), {"bytes": 4}),
        ({1: Decimal("2.0"), "d": date(2026, 1, 2)}, {"1": "2.0", "d": "2026-01-02"}),
        ([1, (2, Decimal("3"))], [1, [2, "3"]]),
        ({1, 2}, "{1, 2}"),
        (_BadRepr(), "<unrepresentable>"),
    ],
)
def test_encode_value_rules(value, expected, json_field):
    assert encode_value(value, json_field) == expected


def test_encode_value_keeps_nothing_of_an_object_but_its_repr(json_field):
    class Thing:
        def __repr__(self) -> str:
            return "Thing()"

    assert encode_value(Thing(), json_field) == "Thing()"


def test_null_foreign_key_is_none(fk_field):
    assert encode_value(None, fk_field, "Ann") is None


def test_foreign_key_wraps_encoded_key_and_repr(fk_field):
    key = UUID("12345678-1234-5678-1234-567812345678")
    assert encode_value(key, fk_field, "Ann") == {"pk": str(key), "repr": "Ann"}
    assert encode_value(2, fk_field) == {"pk": 2, "repr": None}


def test_plain_enum_value_is_looked_up_in_choices(enum_field):
    labelled = _field("status", FieldType.ENUM, choices=[("draft", "Draft copy")])
    assert encode_value("draft", labelled) == {"value": "draft", "label": "Draft copy"}
    assert encode_value("published", enum_field) == {"value": "published", "label": "published"}
    assert encode_value("gone", enum_field) == {"value": "gone", "label": "gone"}


def test_self_referencing_containers_do_not_recurse_forever(json_field):
    items: list[Any] = [1]
    items.append(items)
    mapping: dict[str, Any] = {"a": 1}
    mapping["self"] = mapping
    assert encode_value(items, json_field) == [1, "[1, [...]]"]
    assert encode_value(mapping, json_field) == {"a": 1, "self": "{'a': 1, 'self': {...}}"}


def test_shared_container_that_is_not_a_cycle_is_encoded_twice(json_field):
    shared = [Decimal("1")]
    assert encode_value([shared, shared], json_field) == [["1"], ["1"]]


def test_encode_row_is_keyed_by_field_name_and_skips_absent_and_m2m(book_fields):
    raw = {"id": 1, "author_id": 2, "publisher_id": None, "price": Decimal("1.00")}
    encoded = encode_row(raw, book_fields, set(), {"author": "Ann"})
    assert encoded == {"id": 1, "price": "1.00", "author": {"pk": 2, "repr": "Ann"}, "publisher": None}


def test_encode_row_hides_sensitive_fields_even_when_null(account_fields):
    encoded = encode_row({"id": 1, "password_hash": None, "api_token": "t"}, account_fields, {"password_hash", "api_token"}, {})
    assert encoded == {"id": 1, "password_hash": {"sensitive": True}, "api_token": {"sensitive": True}}


def test_create_lists_every_non_null_field(book_info, book_fields):
    after = _book_row()
    change = build_change("create", book_info, 1, "T", None, after, book_fields, set(), {}, {"author": "Ann"})
    assert change.op == "create"
    assert change.changes == {
        "id": {"old": None, "new": 1},
        "title": {"old": None, "new": "T"},
        "isbn": {"old": None, "new": "978"},
        "price": {"old": None, "new": "9.90"},
        "status": {"old": None, "new": {"value": "draft", "label": "draft"}},
        "published_on": {"old": None, "new": "2026-01-02"},
        "meta": {"old": None, "new": {"k": 1}},
        "author": {"old": None, "new": {"pk": 2, "repr": "Ann"}},
    }
    assert change.snapshot["publisher"] is None
    assert "tags" not in change.snapshot


def test_create_marks_set_sensitive_fields_as_changed_only(account_info, account_fields):
    after = {"id": 1, "email": "a@b.uz", "password_hash": "secret", "is_superuser": False, "is_active": True, "api_token": None}
    change = build_change("create", account_info, 1, "a@b.uz", None, after, account_fields, {"password_hash", "api_token"}, {}, {})
    assert change.changes["password_hash"] == {"changed": True}
    assert "api_token" not in change.changes
    assert change.changes["is_superuser"] == {"old": None, "new": False}
    assert change.snapshot["api_token"] == {"sensitive": True}
    assert "secret" not in json.dumps(change.__dict__)


def test_sensitive_field_that_did_not_change_is_not_in_changes(account_info, account_fields):
    before = {"id": 1, "email": "a@b.uz", "password_hash": "x"}
    after = {**before, "email": "c@b.uz"}
    change = build_change("update", account_info, 1, "c@b.uz", before, after, account_fields, {"password_hash"}, {}, {})
    assert change.changes == {"email": {"old": "a@b.uz", "new": "c@b.uz"}}


def test_equal_decimals_with_different_scale_are_not_a_change(book_info, book_fields):
    before = {"id": 1, "price": Decimal("9.90")}
    after = {"id": 1, "price": Decimal("9.9")}
    assert build_change("update", book_info, 1, "T", before, after, book_fields, set(), {}, {}) is None


def test_missing_column_is_not_a_change(book_info, book_fields):
    before = {"id": 1, "title": "T", "published_on": None}
    after = {"id": 1, "title": "T", "isbn": "978"}
    assert build_change("update", book_info, 1, "T", before, after, book_fields, set(), {}, {}) is None


def test_fk_repr_change_alone_is_not_a_change(book_info, book_fields):
    row = {"id": 1, "author_id": 2}
    assert build_change("update", book_info, 1, "T", row, dict(row), book_fields, set(), {"author": "Ann"}, {"author": "Annie"}) is None


def test_fk_set_to_null_records_none(book_info, book_fields):
    before = {"id": 1, "publisher_id": 4}
    after = {"id": 1, "publisher_id": None}
    change = build_change("update", book_info, 1, "T", before, after, book_fields, set(), {"publisher": "Pub"}, {})
    assert change.changes == {"publisher": {"old": {"pk": 4, "repr": "Pub"}, "new": None}}


def test_values_that_cannot_be_compared_fall_back_to_their_encoding(book_info, book_fields):
    same = build_change("update", book_info, 1, "T", {"id": 1, "meta": _BadEq()}, {"id": 1, "meta": _BadEq()}, book_fields, set(), {}, {})
    assert same is None
    other = build_change("update", book_info, 1, "T", {"id": 1, "meta": _BadEq()}, {"id": 1, "meta": [1]}, book_fields, set(), {}, {})
    assert other.changes == {"meta": {"old": "BadEq", "new": [1]}}


def test_unsupported_field_is_still_encoded(book_info):
    fields = [_field("id", FieldType.INT, pk=True), _field("blob", FieldType.UNSUPPORTED)]
    change = build_change("update", book_info, 1, "T", {"id": 1, "blob": {1, 2}}, {"id": 1, "blob": {3}}, fields, set(), {}, {})
    assert change.changes == {"blob": {"old": "{1, 2}", "new": "{3}"}}


def test_record_identity_and_field_labels(book_info, book_fields):
    before = _book_row()
    after = _book_row(title="New")
    change = build_change("update", book_info, 1, 12345, before, after, book_fields, set(), {}, {})
    assert isinstance(change, ChangeRecord)
    assert (change.model_key, change.object_pk, change.object_repr, change.op) == ("models.Book", "1", "12345", "update")
    assert change.field_labels == {
        "id": {"label": "Id", "type": "int"},
        "title": {"label": "Title", "type": "str"},
        "isbn": {"label": "Isbn", "type": "str"},
        "price": {"label": "Price", "type": "decimal"},
        "status": {"label": "Status", "type": "enum"},
        "published_on": {"label": "Published on", "type": "date"},
        "meta": {"label": "Meta", "type": "json"},
        "author": {"label": "Author", "type": "fk"},
        "publisher": {"label": "Publisher", "type": "fk"},
    }


def test_field_labels_cover_only_fields_in_the_snapshot(book_info, book_fields):
    change = build_change("delete", book_info, 1, "T", {"id": 1, "title": "T"}, None, book_fields, set(), {}, {})
    assert set(change.field_labels) == {"id", "title"}


def test_delete_uses_reprs_from_before(book_info, book_fields):
    change = build_change("delete", book_info, 1, "T", _book_row(), None, book_fields, set(), {"author": "Ann"}, {"author": "X"})
    assert change.snapshot["author"] == {"pk": 2, "repr": "Ann"}


@pytest.mark.parametrize(
    ("op", "before", "after"),
    [
        ("upsert", {"id": 1}, {"id": 1}),
        ("create", {"id": 1}, None),
        ("update", None, {"id": 1}),
        ("update", {"id": 1}, None),
        ("delete", None, {"id": 1}),
    ],
)
def test_invalid_arguments_raise(op, before, after, book_info, book_fields):
    with pytest.raises(ValueError):
        build_change(op, book_info, 1, "T", before, after, book_fields, set(), {}, {})


def test_every_record_is_json_safe(book_info, book_fields):
    loop: list[Any] = []
    loop.append(loop)
    awkward = [
        Decimal("1.10"),
        datetime.now(UTC),
        date.today(),
        time(1, 2),
        uuid4(),
        b"\x00\x01",
        Status.draft,
        {"a": [1, {"b": None}]},
        object(),
        float("nan"),
        {"nested": [{"price": Decimal("2.50")}]},
        loop,
        _BadRepr(),
        10**5000,
    ]
    for value in awkward:
        before = _book_row(meta=value, title=value, price=value)
        after = _book_row(meta=[value], title="New", price=Decimal("1"))
        for op, b, a in (("create", None, after), ("update", before, after), ("delete", before, None)):
            change = build_change(op, book_info, value, value, b, a, book_fields, set(), {"author": "Ann"}, {"author": "Bob"})
            json.dumps(change.__dict__, allow_nan=False)


def test_action_record_holds_its_fields():
    record = ActionRecord(actor_id="1", actor_repr="root@b.uz", kind="update", summary="", source="panel", ip=None, meta={})
    assert (record.actor_id, record.kind, record.source, record.meta) == ("1", "update", "panel", {})


def test_nan_of_a_float_field_is_stored_as_text():
    float_field = _field("ratio", FieldType.FLOAT, nullable=True)
    for value, text in ((float("nan"), "nan"), (float("inf"), "inf")):
        encoded = encode_value(value, float_field)
        assert encoded == text and not math.isfinite(float(encoded))


def test_a_json_value_holding_nan_or_infinity_is_stored_as_a_marker(json_field):
    from devadmin.history.encoding import NonFinite

    for value in (float("nan"), [1, float("inf")], {"a": [float("-inf")]}):
        encoded = encode_value(value, json_field)
        assert isinstance(encoded, NonFinite) and encoded["non_finite"] is True
    assert encode_value([1.5], json_field) == [1.5]


def test_too_deep_structure_still_encodes(json_field):
    deep: list[Any] = []
    for _ in range(100_000):
        deep = [deep]
    json.dumps(encode_value(deep, json_field))


def test_sensitive_foreign_key_stores_neither_key_nor_repr(book_info, book_fields):
    sensitive = {"author"}
    created = build_change(
        "create", book_info, 1, "T", None, _book_row(author_id=987654), book_fields, sensitive, {}, {"author": "NEW-AUTHOR-REPR"}
    )
    assert created.changes["author"] == {"changed": True}
    assert created.snapshot["author"] == {"sensitive": True}
    updated = build_change(
        "update",
        book_info,
        1,
        "T",
        _book_row(author_id=123456),
        _book_row(author_id=987654),
        book_fields,
        sensitive,
        {"author": "OLD-AUTHOR-REPR"},
        {"author": "NEW-AUTHOR-REPR"},
    )
    assert updated.changes == {"author": {"changed": True}}
    assert updated.snapshot["author"] == {"sensitive": True}
    for change in (created, updated):
        stored = json.dumps(change.__dict__)
        for secret in ("OLD-AUTHOR-REPR", "NEW-AUTHOR-REPR", "123456", "987654"):
            assert secret not in stored


def test_sensitive_json_field_stores_no_content(book_info, book_fields):
    sensitive = {"meta"}
    before = _book_row(meta={"key": "OLD-JSON-SECRET", "nested": ["OLD-NESTED"]})
    after = _book_row(meta={"key": "NEW-JSON-SECRET"})
    updated = build_change("update", book_info, 1, "T", before, after, book_fields, sensitive, {}, {})
    deleted = build_change("delete", book_info, 1, "T", before, None, book_fields, sensitive, {}, {})
    assert updated.changes == {"meta": {"changed": True}}
    assert updated.snapshot["meta"] == {"sensitive": True}
    assert deleted.snapshot["meta"] == {"sensitive": True}
    for change in (updated, deleted):
        stored = json.dumps(change.__dict__)
        for secret in ("OLD-JSON-SECRET", "NEW-JSON-SECRET", "OLD-NESTED"):
            assert secret not in stored


@pytest.mark.parametrize("nan", [float("nan"), Decimal("NaN"), Decimal("sNaN")])
def test_nan_that_stays_nan_is_not_a_change(nan, book_info, book_fields):
    before = {"id": 1, "price": nan}
    after = {"id": 1, "price": Decimal("NaN") if isinstance(nan, Decimal) else float("nan")}
    assert build_change("update", book_info, 1, "T", before, after, book_fields, set(), {}, {}) is None


@pytest.mark.parametrize("nan", [float("nan"), Decimal("NaN"), Decimal("sNaN")])
def test_nan_to_a_number_and_back_is_a_change(nan, book_info, book_fields):
    number = Decimal("1.50")
    to_number = build_change("update", book_info, 1, "T", {"id": 1, "price": nan}, {"id": 1, "price": number}, book_fields, set(), {}, {})
    to_nan = build_change("update", book_info, 1, "T", {"id": 1, "price": number}, {"id": 1, "price": nan}, book_fields, set(), {}, {})
    assert to_number.changes["price"]["new"] == "1.50"
    assert to_nan.changes["price"]["old"] == "1.50"


def test_int_too_long_for_json_is_stored_as_decimal_text(json_field):
    huge = 10**5000
    encoded = encode_value(huge, json_field)
    assert encoded == "1" + "0" * 5000
    json.dumps(encoded)
    assert encode_value(10**100, json_field) == 10**100


def test_flag_member_without_a_name_has_a_text_label(json_field):
    class Perm(IntFlag):
        read = 1

    assert encode_value(Perm(0), json_field) == {"value": 0, "label": "0"}


def test_field_labels_mark_sensitive_fields_only(account_info, account_fields):
    after = {"id": 1, "email": "a@b.uz", "password_hash": None}
    change = build_change("create", account_info, 1, "a@b.uz", None, after, account_fields, {"password_hash"}, {}, {})
    assert change.field_labels == {
        "id": {"label": "Id", "type": "int"},
        "email": {"label": "Email", "type": "str"},
        "password_hash": {"label": "Password hash", "type": "str", "sensitive": True},
    }


def test_json_content_that_looks_masked_is_told_apart_by_field_labels(book_info, book_fields):
    change = build_change("delete", book_info, 1, "T", {"id": 1, "meta": {"sensitive": True}}, None, book_fields, set(), {}, {})
    assert change.snapshot["meta"] == {"sensitive": True}
    assert change.field_labels["meta"] == {"label": "Meta", "type": "json"}


def test_rows_are_read_by_column_and_written_by_field_name(book_info):
    fields = [
        _field("id", FieldType.INT, pk=True),
        _field("title", FieldType.STR, column="book_title"),
        _field("writer", FieldType.FK, column="author_ref", relation=Relation("fk", "models.Author", "id")),
    ]
    before = {"id": 1, "book_title": "Old", "author_ref": 2, "title": "IGNORED", "writer_id": 99}
    after = {"id": 1, "book_title": "New", "author_ref": 3, "title": "IGNORED", "writer_id": 99}
    assert encode_row(after, fields, set(), {"writer": "Bob"}) == {
        "id": 1,
        "title": "New",
        "writer": {"pk": 3, "repr": "Bob"},
    }
    change = build_change("update", book_info, 1, "New", before, after, fields, set(), {"writer": "Ann"}, {"writer": "Bob"})
    assert change.changes == {
        "title": {"old": "Old", "new": "New"},
        "writer": {"old": {"pk": 2, "repr": "Ann"}, "new": {"pk": 3, "repr": "Bob"}},
    }
    assert set(change.snapshot) == set(change.field_labels) == {"id", "title", "writer"}


# Many-to-many links


CLASSIC = {"pk": 1, "repr": "classic"}
RUSSIAN = {"pk": 2, "repr": "russian"}
DRAMA = {"pk": 3, "repr": "drama"}


def test_a_create_records_its_links_as_that_fields_change(book_info, book_fields):
    after = {"id": 1, "title": "T"}
    change = build_change(
        "create", book_info, 1, "T", None, after, book_fields, set(), {}, {}, links_after={"tags": [CLASSIC]}
    )
    assert change.changes["tags"] == {"old": [], "new": [CLASSIC]}
    assert change.field_labels["tags"] == {"label": "Tags", "type": "m2m"}
    assert "tags" not in change.snapshot
    empty = build_change("create", book_info, 1, "T", None, after, book_fields, set(), {}, {}, links_after={"tags": []})
    assert "tags" not in empty.changes and "tags" not in empty.field_labels


def test_an_update_records_old_and_new_sets_only_when_they_differ(book_info, book_fields):
    row = {"id": 1, "title": "T"}
    same = build_change(
        "update", book_info, 1, "T", row, dict(row), book_fields, set(), {}, {},
        links_before={"tags": [CLASSIC, RUSSIAN]}, links_after={"tags": [RUSSIAN, {"pk": 1, "repr": "renamed"}]},
    )
    assert same is None
    changed = build_change(
        "update", book_info, 1, "T", row, dict(row), book_fields, set(), {}, {},
        links_before={"tags": [CLASSIC, RUSSIAN]}, links_after={"tags": [RUSSIAN, DRAMA]},
    )
    assert changed.changes == {"tags": {"old": [CLASSIC, RUSSIAN], "new": [RUSSIAN, DRAMA]}}
    assert changed.field_labels["tags"] == {"label": "Tags", "type": "m2m"}


def test_a_delete_stores_its_links_in_the_snapshot_and_the_links_to_it_in_changes(book_info, book_fields):
    before = {"id": 1, "title": "T"}
    linked_from = [{"model": "models.Review", "field": "books", "rows": [{"pk": 7, "repr": "R"}]}]
    change = build_change(
        "delete", book_info, 1, "T", before, None, book_fields, set(), {}, {},
        links_before={"tags": [CLASSIC]}, linked_from=linked_from,
    )
    assert change.snapshot["tags"] == [CLASSIC]
    assert change.changes == {"linked_from": linked_from}
    assert change.field_labels["tags"] == {"label": "Tags", "type": "m2m"}
    plain = build_change("delete", book_info, 1, "T", before, None, book_fields, set(), {}, {})
    assert plain.changes == {} and "tags" not in plain.snapshot


def test_sensitive_links_store_no_keys(book_info, book_fields):
    before = {"id": 1, "title": "T"}
    deleted = build_change(
        "delete", book_info, 1, "T", before, None, book_fields, {"tags"}, {}, {}, links_before={"tags": [CLASSIC]}
    )
    assert deleted.snapshot["tags"] == {"sensitive": True}
    assert deleted.field_labels["tags"] == {"label": "Tags", "type": "m2m", "sensitive": True}
    updated = build_change(
        "update", book_info, 1, "T", before, dict(before), book_fields, {"tags"}, {}, {},
        links_before={"tags": []}, links_after={"tags": [CLASSIC]},
    )
    assert updated is None


def test_encode_links_sorts_by_key_and_drops_repeats():
    from devadmin.history.encoding import encode_links

    assert encode_links([(10, "b"), (9, "a"), (10, "again"), ("x", None)]) == [
        {"pk": 9, "repr": "a"}, {"pk": 10, "repr": "b"}, {"pk": "x", "repr": None}
    ]
    uuid = UUID("12345678-1234-5678-1234-567812345678")
    assert encode_links([(uuid, "u")]) == [{"pk": str(uuid), "repr": "u"}]


def _deep(depth: int, inner=None) -> list:
    value = [] if inner is None else inner
    for _ in range(depth - 1):
        value = [value]
    return value


def test_the_too_deep_digest_cannot_be_forged_by_crafted_keys():
    from devadmin.history.encoding import digest

    assert digest({"a": "x", "b": "y"}) != digest({"a=str:'x';key:b": "y"})
    assert digest(["a", "b"]) != digest(["ab"]) and digest([1]) != digest(["1"]) and digest({"1": 1}) != digest({1: 1})
    assert digest({"a": [1]}) != digest({"a": 1}) and digest([[]]) != digest([[], []])


def test_shared_sub_objects_are_neither_shallow_nor_cycles():
    from devadmin.history.encoding import depth_exceeds, digest

    shared = _deep(60)
    deep_second = [shared, [_deep(50, [shared])]]
    deep_first = [[_deep(50, [shared])], shared]
    assert depth_exceeds(deep_second) and depth_exceeds(deep_first)
    copy = _deep(60)
    assert digest([shared, shared]) == digest([shared, copy])
    looped: list = []
    looped.append(looped)
    assert not depth_exceeds(looped) and digest(looped) != digest([[]])


@pytest.mark.parametrize(
    ("old", "new"),
    [({"a": 1}, {"a": True}), (0, False), ([1.0], [1]), ({"a": None}, {}), ("1", 1)],
)
def test_json_values_that_differ_only_in_type_are_a_change(book_info, book_fields, old, new):
    before = {"id": 1, "meta": old}
    change = build_change("update", book_info, 1, "T", before, {"id": 1, "meta": new}, book_fields, set(), {}, {})
    assert change is not None and set(change.changes) == {"meta"}


def test_json_objects_with_the_same_keys_in_another_order_are_unchanged(book_info, book_fields):
    before = {"id": 1, "meta": {"a": 1, "b": [1, 2]}}
    after = {"id": 1, "meta": {"b": [1, 2], "a": 1}}
    assert build_change("update", book_info, 1, "T", before, after, book_fields, set(), {}, {}) is None
