import inspect
import uuid
from decimal import Decimal

import pytest

from devadmin.adapters.base import FieldType, Relation
from tests.app.kinds import (
    BigKey,
    CharKey,
    Document,
    Gadget,
    Headline,
    Level,
    Node,
    Preset,
    Profile,
    Shade,
    Signed,
    SmallKey,
    Sticker,
)
from tests.app.models import Account, Author, Book, Publisher, Review, Status, Tag


async def test_list_models_uses_app_label_and_class_name(db, adapter):
    keys = {m.key for m in adapter.list_models()}
    assert {"models.Book", "models.Author", "models.Account"} <= keys


async def test_describe_book(db, adapter):
    fields = {f.name: f for f in adapter.describe(Book)}
    assert fields["id"].pk and not fields["id"].editable
    assert fields["price"].type is FieldType.DECIMAL
    assert fields["status"].type is FieldType.ENUM
    assert fields["status"].choices == [("draft", "draft"), ("published", "published")]
    assert fields["author"].type is FieldType.FK
    assert fields["author"].relation == Relation("fk", "models.Author", "id")
    assert fields["author"].column == "author_id"
    assert fields["tags"].type is FieldType.M2M and not fields["tags"].editable
    assert "author_id" not in fields and "reviews" not in fields


async def test_parse_pk_rejects_garbage(db, adapter):
    assert adapter.parse_pk(Book, "12") == 12
    with pytest.raises(ValueError):
        adapter.parse_pk(Book, "abc")


async def test_to_dict_returns_columns(db, adapter):
    author = await Author.create(name="A")
    book = await Book.create(title="T", isbn="1", price=Decimal("9.90"), status="draft", author=author)
    row = adapter.to_dict(book)
    assert row["author_id"] == author.id and row["price"] == Decimal("9.90")
    assert "tags" not in row


async def test_list_models_describes_every_model_sorted_by_key(kinds_db, adapter):
    infos = adapter.list_models()
    assert [m.key for m in infos] == [
        "kinds.Badge", "kinds.BigKey", "kinds.Chain", "kinds.CharKey", "kinds.Crate", "kinds.Document", "kinds.Gadget", "kinds.Graft",
        "kinds.Headline", "kinds.Link", "kinds.Mirror", "kinds.Node", "kinds.Pairing", "kinds.Peer",
        "kinds.Pointer", "kinds.Preset", "kinds.Profile", "kinds.Shelf", "kinds.Signed", "kinds.Slot", "kinds.SmallKey",
        "kinds.Sticker", "kinds.Wide",
        "models.Account", "models.Author", "models.Book", "models.DevadminAction", "models.DevadminChange",
        "models.Publisher", "models.Review", "models.Tag",
    ]
    book = next(m for m in infos if m.key == "models.Book")
    assert (book.name, book.module, book.table, book.model) == ("Book", "tests.app.models", "book", Book)


async def test_describe_keeps_declaration_order(db, adapter):
    assert [f.name for f in adapter.describe(Book)] == [
        "id", "title", "isbn", "price", "status", "published_on", "meta", "author", "publisher", "tags",
    ]
    assert [f.name for f in adapter.describe(Author)] == ["id", "name", "bio"]


async def test_describe_book_attributes(db, adapter):
    fields = {f.name: f for f in adapter.describe(Book)}
    assert fields["published_on"].label == "Published on"
    assert fields["title"].type is FieldType.STR and fields["title"].max_length == 255
    assert fields["isbn"].unique and fields["isbn"].max_length == 20 and not fields["isbn"].nullable
    assert fields["published_on"].type is FieldType.DATE and fields["published_on"].nullable
    assert fields["meta"].type is FieldType.JSON
    assert fields["price"].max_length is None and fields["price"].choices is None
    assert fields["publisher"].nullable and fields["publisher"].editable
    assert fields["publisher"].relation == Relation("fk", "models.Publisher", "id")
    assert fields["tags"].relation == Relation("m2m", "models.Tag", "id")
    assert fields["tags"].column == "tags"
    assert fields["title"].column == "title" and fields["title"].editable
    assert fields["id"].has_default and not fields["title"].has_default
    assert fields["id"].relation is None


async def test_describe_account_defaults_and_types(db, adapter):
    fields = {f.name: f for f in adapter.describe(Account)}
    assert fields["is_superuser"].type is FieldType.BOOL and fields["is_superuser"].has_default
    assert fields["email"].unique and not fields["email"].has_default
    assert fields["password_hash"].nullable


async def test_describe_maps_every_field_kind(kinds_db, adapter):
    fields = {f.name: f for f in adapter.describe(Gadget)}
    expected = {
        "id": FieldType.UUID,
        "code": FieldType.STR,
        "count": FieldType.INT,
        "big": FieldType.INT,
        "small": FieldType.INT,
        "ratio": FieldType.FLOAT,
        "happened_at": FieldType.DATETIME,
        "at_time": FieldType.TIME,
        "created_at": FieldType.DATETIME,
        "updated_at": FieldType.DATETIME,
        "level": FieldType.ENUM,
        "duration": FieldType.UNSUPPORTED,
        "blob": FieldType.UNSUPPORTED,
        "owner": FieldType.FK,
    }
    assert {name: f.type for name, f in fields.items()} == expected
    assert fields["level"].choices == [(1, "low"), (2, "high")]
    assert fields["owner"].relation == Relation("fk", "kinds.CharKey", "code")
    assert fields["owner"].column == "owner_ref"
    assert fields["owner"].unique
    assert fields["count"].has_default and not fields["big"].has_default
    assert fields["id"].pk and fields["id"].editable and fields["id"].has_default


async def test_describe_marks_auto_and_unsupported_fields_not_editable(kinds_db, adapter):
    fields = {f.name: f for f in adapter.describe(Gadget)}
    for name in ("created_at", "updated_at", "duration", "blob"):
        assert not fields[name].editable, name
    assert fields["created_at"].has_default and fields["updated_at"].has_default
    assert fields["happened_at"].editable and not fields["happened_at"].has_default


async def test_describe_skips_backward_relations(kinds_db, adapter):
    assert [f.name for f in adapter.describe(CharKey)] == ["code"]
    assert [f.name for f in adapter.describe(Author)] == ["id", "name", "bio"]
    assert [f.name for f in adapter.describe(Tag)] == ["id", "name"]
    assert [f.name for f in adapter.describe(Publisher)] == ["id", "name"]
    assert [f.name for f in adapter.describe(Gadget)][-1] == "owner"


async def test_describe_skips_reverse_side_of_many_to_many(db, adapter):
    assert [f.name for f in adapter.describe(Tag)] == ["id", "name"]
    tags = {f.name: f for f in adapter.describe(Book)}["tags"]
    assert tags.type is FieldType.M2M and tags.relation == Relation("m2m", "models.Tag", "id")


async def test_describe_char_primary_key_is_editable(kinds_db, adapter):
    code = adapter.describe(CharKey)[0]
    assert code.pk and code.editable and code.type is FieldType.STR and not code.has_default


async def test_fk_relation_targets_the_to_field(kinds_db, adapter):
    gadget = {f.name: f for f in adapter.describe(Sticker)}["gadget"]
    assert gadget.relation == Relation("fk", "kinds.Gadget", "code")
    assert gadget.column == "gadget_id"
    assert [f.name for f in adapter.describe(Sticker)] == ["id", "gadget"]


async def test_one_to_one_primary_key(kinds_db, adapter):
    fields = adapter.describe(Profile)
    assert [f.name for f in fields] == ["gadget", "note"]
    gadget = fields[0]
    assert gadget.pk and gadget.type is FieldType.FK and gadget.unique
    assert gadget.column == "gadget_id" and gadget.editable and not gadget.has_default
    assert gadget.relation == Relation("fk", "kinds.Gadget", "id")
    value = uuid.uuid4()
    assert adapter.parse_pk(Profile, str(value)) == value
    with pytest.raises(ValueError):
        adapter.parse_pk(Profile, "12")
    target = await Gadget.create(code="g1")
    profile = await Profile.create(gadget=target, note="n")
    assert adapter.to_dict(profile) == {"gadget_id": target.id, "note": "n"}
    assert adapter.pk_of(profile) == target.id
    assert adapter.repr_of(profile) == f"Profile #{target.id}"


@pytest.mark.parametrize(
    ("model", "low", "high"),
    [(Book, -(2**31), 2**31 - 1), (SmallKey, -(2**15), 2**15 - 1), (BigKey, -(2**63), 2**63 - 1)],
)
async def test_parse_pk_respects_integer_range(kinds_db, adapter, model, low, high):
    assert adapter.parse_pk(model, str(low)) == low
    assert adapter.parse_pk(model, str(high)) == high
    for raw in (str(low - 1), str(high + 1), "99999999999999999999"):
        with pytest.raises(ValueError):
            adapter.parse_pk(model, raw)


async def test_parse_pk_by_key_kind(kinds_db, adapter):
    value = uuid.uuid4()
    assert adapter.parse_pk(Gadget, str(value)) == value
    assert adapter.parse_pk(CharKey, "AB-1") == "AB-1"
    assert adapter.parse_pk(Book, "-3") == -3


@pytest.mark.parametrize("raw", ["", " ", "1.5", "1_2", " 12", "12abc"])
async def test_parse_pk_rejects_bad_integers(db, adapter, raw):
    with pytest.raises(ValueError):
        adapter.parse_pk(Book, raw)


@pytest.mark.parametrize("raw", ["", "not-a-uuid"])
async def test_parse_pk_rejects_bad_uuid(kinds_db, adapter, raw):
    with pytest.raises(ValueError):
        adapter.parse_pk(Gadget, raw)


async def test_parse_pk_rejects_empty_string_key(kinds_db, adapter):
    with pytest.raises(ValueError):
        adapter.parse_pk(CharKey, "")


async def test_to_dict_keeps_orm_values_and_every_column(db, adapter):
    author = await Author.create(name="A")
    book = await Book.create(
        title="T", isbn="1", price=Decimal("9.90"), status=Status.published, author=author, meta={"a": 1}
    )
    row = adapter.to_dict(book)
    assert set(row) == {
        "id", "title", "isbn", "price", "status", "published_on", "meta", "author_id", "publisher_id",
    }
    assert row["status"] is Status.published
    assert isinstance(row["price"], Decimal)
    assert row["publisher_id"] is None and row["meta"] == {"a": 1} and row["id"] == book.id


async def test_to_dict_uses_custom_column_names(kinds_db, adapter):
    owner = await CharKey.create(code="K1")
    gadget = await Gadget.create(code="g", owner=owner, level=Level.high)
    row = adapter.to_dict(gadget)
    assert row["owner_ref"] == "K1" and "owner_id" not in row
    assert row["level"] is Level.high


async def test_to_dict_is_synchronous_and_returns_plain_values(db, adapter):
    author = await Author.create(name="A")
    await Book.create(title="T", isbn="1", price=Decimal("1"), status="draft", author=author)
    book = await Book.get(isbn="1")
    row = adapter.to_dict(book)
    assert not inspect.iscoroutinefunction(adapter.to_dict)
    assert row["author_id"] == author.id
    assert not any(inspect.isawaitable(value) for value in row.values())


async def test_pk_and_repr(db, adapter):
    author = await Author.create(name="Tolstoy")
    review = await Review.create(body="ok", rating=5)
    assert adapter.pk_of(author) == author.id
    assert adapter.repr_of(author) == "Tolstoy"
    assert adapter.repr_of(review) == f"Review #{review.id}"


async def test_repr_prefers_name_over_title(kinds_db, adapter):
    row = await Headline.create(name="Named", title="Titled", code=Shade.red, label="Labelled")
    assert adapter.repr_of(row) == "Named"


@pytest.mark.parametrize("blank", [None, "", "   "])
async def test_repr_skips_a_blank_naming_field(kinds_db, adapter, blank):
    row = await Headline.create(name=blank, title="Titled", label="Labelled")
    assert adapter.repr_of(row) == "Titled"


async def test_repr_never_uses_a_sensitive_field(kinds_db, adapter):
    row = await Headline.create(name="Named", title="Titled")
    adapter.hide_from_names({"kinds.Headline": {"name", "title"}})
    assert adapter.repr_of(row) == f"Headline #{row.pk}"


async def test_repr_ignores_an_enum_code_field(kinds_db, adapter):
    row = await Headline.create(name=" ", title="", code=Shade.red, label="Labelled")
    assert adapter.repr_of(row) == "Labelled"


async def test_repr_falls_back_to_class_and_key_when_every_naming_field_is_blank(kinds_db, adapter):
    row = await Headline.create(name="", title=" ", code=Shade.red, label="\t")
    assert adapter.repr_of(row) == f"Headline #{row.id}"


async def test_repr_without_naming_fields_is_class_and_key(kinds_db, adapter):
    gadget = await Gadget.create(code="g1")
    profile = await Profile.create(gadget=gadget, note="a note")
    review = await Review.create(body="ok", rating=5)
    assert adapter.repr_of(profile) == f"Profile #{gadget.id}"
    assert adapter.repr_of(review) == f"Review #{review.id}"


async def test_repr_of_a_model_with_str_ignores_naming_fields(kinds_db, adapter):
    row = await Signed.create(name="Named")
    assert adapter.repr_of(row) == f"signed {row.id}"


async def test_repr_uses_plain_character_fields_of_the_test_models(kinds_db, adapter):
    assert adapter.repr_of(await Gadget.create(code="g2")) == "g2"
    assert adapter.repr_of(await Document.create(title="Doc")) == "Doc"
    assert adapter.repr_of(await Node.create(name="root")) == "root"


async def test_db_fixture_registers_only_the_test_app(db, adapter):
    assert [m.key for m in adapter.list_models()] == [
        "models.Account", "models.Author", "models.Book", "models.DevadminAction", "models.DevadminChange",
        "models.Publisher", "models.Review", "models.Tag",
    ]


@pytest.mark.parametrize(
    ("name", "low", "high"),
    [("count", -(2**31), 2**31 - 1), ("small", -(2**15), 2**15 - 1), ("big", -(2**63), 2**63 - 1)],
)
async def test_integer_fields_describe_their_bounds(kinds_db, adapter, name, low, high):
    info = next(f for f in adapter.describe(Gadget) if f.name == name)
    assert (info.min_value, info.max_value, info.decimal_places) == (low, high, None)


async def test_decimal_field_describes_its_bounds_and_scale(db, adapter):
    price = next(f for f in adapter.describe(Book) if f.name == "price")
    assert (price.min_value, price.max_value, price.decimal_places) == (
        Decimal("-99999999.99"),
        Decimal("99999999.99"),
        2,
    )


async def test_other_fields_have_no_bounds(kinds_db, adapter):
    for model in (Book, Gadget, Profile, Sticker):
        for info in adapter.describe(model):
            if info.type not in (FieldType.INT, FieldType.DECIMAL):
                assert (info.min_value, info.max_value, info.decimal_places) == (None, None, None), info.name


async def test_describe_reports_static_defaults(kinds_db, adapter):
    account = {f.name: f for f in adapter.describe(Account)}
    preset = {f.name: f for f in adapter.describe(Preset)}
    gadget = {f.name: f for f in adapter.describe(Gadget)}
    assert account["is_active"].default is True and account["is_superuser"].default is False
    assert preset["state"].default == "pending" and preset["state"].has_default
    assert preset["level"].default is Level.high
    assert preset["enabled"].default is True
    assert preset["serial"].default is None and preset["serial"].has_default
    assert preset["note"].default is None and not preset["note"].has_default
    assert gadget["id"].default is None and gadget["id"].has_default
    assert gadget["created_at"].default is None and gadget["created_at"].has_default
    assert gadget["count"].default == 0
    assert next(f for f in adapter.describe(Document) if f.name == "settings").default == {}


async def test_decimal_bounds_are_exact_for_wide_columns(kinds_db, adapter):
    from decimal import localcontext

    from tests.app.kinds import Wide

    expected = {
        "whole": (Decimal("-" + "9" * 30), Decimal("9" * 30), 0),
        "fine": (Decimal("-" + "9" * 38 + ".99"), Decimal("9" * 38 + ".99"), 2),
    }
    for context_precision in (None, 3):
        if context_precision is None:
            described = {f.name: f for f in adapter.describe(Wide)}
        else:
            with localcontext(prec=context_precision):
                described = {f.name: f for f in adapter.describe(Wide)}
        for name, (low, high, places) in expected.items():
            info = described[name]
            assert (info.min_value, info.max_value, info.decimal_places) == (low, high, places)
            assert str(info.max_value) == str(high) and str(info.min_value) == str(low)


async def test_fk_to_a_model_keyed_by_a_one_to_one_is_described_as_unsupported(kinds_db, adapter):
    from tests.app.kinds import Pointer

    prof = {f.name: f for f in adapter.describe(Pointer)}["prof"]
    assert (prof.type, prof.editable, prof.relation, prof.column) == (FieldType.UNSUPPORTED, False, None, "prof_id")
    pointer = Pointer(id=7)
    assert adapter.to_dict(pointer) == {"id": 7}
    assert await adapter.fk_reprs(pointer) == {}


def test_an_unreadable_static_default_is_reported_as_none():
    from tortoise import fields as tortoise_fields
    from tortoise.models import Model

    from devadmin.adapters.tortoise.introspect import describe

    class OddDefaults(Model):
        id = tortoise_fields.IntField(primary_key=True)
        broken_json = tortoise_fields.JSONField(default="{not json")
        good_json = tortoise_fields.JSONField(default='{"a": 1}')
        bad_status = tortoise_fields.CharEnumField(Status, default="archived")
        good_status = tortoise_fields.CharEnumField(Status, default="draft")
        bad_level = tortoise_fields.IntEnumField(Level, default=7)

    fields = {info.name: info for info in describe(OddDefaults)}
    for name in ("broken_json", "bad_status", "bad_level"):
        assert fields[name].default is None and fields[name].has_default, name
    assert fields["good_json"].default == {"a": 1}
    assert fields["good_status"].default is Status.draft


def test_static_default_guards_a_hand_built_field():
    from tortoise import fields as tortoise_fields

    from devadmin.adapters.tortoise.introspect import _static_default

    assert _static_default(tortoise_fields.JSONField(default=b"[1,"), FieldType.JSON, False) is None
    assert _static_default(tortoise_fields.JSONField(default="[1]"), FieldType.JSON, False) == [1]
    assert _static_default(tortoise_fields.CharEnumField(Status, default="gone"), FieldType.ENUM, False) is None
    assert _static_default(tortoise_fields.IntEnumField(Level, default=2), FieldType.ENUM, False) is Level.high
