import sys
import types

import pytest
from tortoise import Tortoise, connections, fields
from tortoise.exceptions import ConfigurationError, IntegrityError, OperationalError
from tortoise.fields.relational import OneToOneFieldInstance
from tortoise.models import Model
from tortoise.transactions import in_transaction

from devadmin.adapters.base import M2MLinks
from devadmin.adapters.tortoise import related
from devadmin.adapters.tortoise.introspect import model_key
from tests.app.kinds import CharKey, Gadget, Graft, Link, Mirror, Node, Pairing, Pointer, Profile, Shelf, Sticker
from tests.app.models import Author, Book, Publisher, Review, Tag


def keys(rows):
    return [(r.model_key, r.pk) for r in rows]


async def test_cascade_setnull_and_restrict_are_separated(db, adapter):
    publisher = await Publisher.create(name="P")
    author = await Author.create(name="A")
    book = await Book.create(title="T", isbn="1", price=1, status="draft", author=author, publisher=publisher)
    review = await Review.create(body="b", rating=5, book=book)

    by_author = await adapter.collect_related([author], limit=1000)
    assert [(r.model_key, r.pk) for r in by_author.cascaded] == [("models.Book", book.id)]
    assert [(r.model_key, r.pk, r.nulled_field) for r in by_author.nulled] == [("models.Review", review.id, "book")]
    assert by_author.blocking == [] and not by_author.truncated
    assert by_author.cascaded[0].raw["title"] == "T"

    by_publisher = await adapter.collect_related([publisher], limit=1000)
    assert [(r.model_key, r.pk) for r in by_publisher.blocking] == [("models.Book", book.id)]


async def test_limit_truncates(db, adapter, author_with_30_books):
    rows = await adapter.collect_related([author_with_30_books], limit=10)
    assert rows.truncated and len(rows.cascaded) <= 11


async def test_related_row_carries_repr_raw_and_nulled_field(db, adapter):
    author = await Author.create(name="A")
    book = await Book.create(title="T", isbn="1", price=1, status="draft", author=author)
    review = await Review.create(body="b", rating=5, book=book)

    rows = await adapter.collect_related([author], limit=1000)
    assert rows.cascaded[0].repr == "T" and rows.cascaded[0].nulled_field is None
    assert rows.cascaded[0].raw == adapter.to_dict(book)
    assert rows.nulled[0].repr == f"Review #{review.id}"
    assert rows.nulled[0].raw == adapter.to_dict(review) and rows.nulled[0].raw["book_id"] == book.id


async def test_blocking_rows_are_not_followed(db, adapter, publisher_with_book):
    book = await Book.get(publisher_id=publisher_with_book.id)
    await Review.create(body="b", rating=5, book=book)

    rows = await adapter.collect_related([publisher_with_book], limit=1000)
    assert keys(rows.blocking) == [("models.Book", book.id)]
    assert rows.cascaded == [] and rows.nulled == []


async def test_limit_counts_cascaded_and_nulled_rows(db, adapter, author_with_books_and_reviews):
    exact = await adapter.collect_related([author_with_books_and_reviews], limit=5)
    assert not exact.truncated and len(exact.cascaded) == 3 and len(exact.nulled) == 2

    over = await adapter.collect_related([author_with_books_and_reviews], limit=4)
    assert over.truncated and len(over.cascaded) + len(over.nulled) <= 5


async def test_truncation_loads_at_most_limit_plus_one_rows(db, adapter, author_with_30_books):
    rows = await adapter.collect_related([author_with_30_books], limit=10)
    assert len(rows.cascaded) == 11 and rows.nulled == []


async def test_queries_are_batched_not_per_row(db, adapter, author_with_30_books, count_queries):
    books = await Book.filter(author=author_with_30_books).order_by("id")
    for book in books:
        await Review.create(body="b", rating=1, book=book)

    with count_queries() as counter:
        rows = await adapter.collect_related([author_with_30_books], limit=1000)
    assert len(rows.cascaded) == 30 and len(rows.nulled) == 30
    assert counter.count <= 3


async def test_several_starting_objects_are_one_operation(db, adapter, books):
    by_two = await adapter.collect_related([books[0], books[1]], limit=1000)
    assert by_two.cascaded == [] and by_two.nulled == [] and by_two.blocking == []

    authors = await Author.all().order_by("id")
    rows = await adapter.collect_related(authors, limit=1000)
    assert keys(rows.cascaded) == [("models.Book", book.id) for book in books]


async def test_a_row_pointing_at_two_starting_objects_appears_once(kinds_db, adapter):
    first = await Gadget.create(code="g1")
    second = await Gadget.create(code="g2")
    pairing = await Pairing.create(left=first, right=second)
    looped = await Pairing.create(left=first, right=first)

    rows = await adapter.collect_related([first, second], limit=1000)
    assert keys(rows.cascaded) == [("kinds.Pairing", pairing.id), ("kinds.Pairing", looped.id)]


async def test_matches_on_to_field_and_custom_column(kinds_db, adapter):
    owner = await CharKey.create(code="k1")
    gadget = await Gadget.create(code="g1")
    other = await Gadget.create(code="g2", owner=owner)
    sticker = await Sticker.create(gadget=gadget)
    await Sticker.create(gadget=other)
    profile = await Profile.create(gadget=gadget, note="n")

    rows = await adapter.collect_related([gadget], limit=1000)
    assert keys(rows.cascaded) == [("kinds.Profile", profile.gadget_id), ("kinds.Sticker", sticker.id)]

    by_owner = await adapter.collect_related([owner], limit=1000)
    assert [(r.model_key, r.pk, r.nulled_field) for r in by_owner.nulled] == [("kinds.Gadget", other.id, "owner")]
    assert by_owner.cascaded == [] and by_owner.blocking == []


async def test_self_reference_three_levels(kinds_db, adapter):
    root = await Node.create(name="root")
    child = await Node.create(name="child", parent=root)
    grandchild = await Node.create(name="grandchild", parent=child)
    sibling = await Node.create(name="sibling", parent=root)

    rows = await adapter.collect_related([root], limit=1000)
    assert keys(rows.cascaded) == [("kinds.Node", child.id), ("kinds.Node", grandchild.id), ("kinds.Node", sibling.id)]

    from_child = await adapter.collect_related([child], limit=1000)
    assert keys(from_child.cascaded) == [("kinds.Node", grandchild.id)]


async def test_two_row_cycle_stops(kinds_db, adapter):
    first = await Node.create(name="a")
    second = await Node.create(name="b", parent=first)
    await Node.filter(id=first.id).update(parent_id=second.id)
    first = await Node.get(id=first.id)

    rows = await adapter.collect_related([first], limit=1000)
    assert keys(rows.cascaded) == [("kinds.Node", second.id)]
    assert rows.nulled == [] and rows.blocking == []


async def test_nulled_row_moves_to_cascaded_when_reached_by_cascade(kinds_db, adapter):
    root = await Node.create(name="root")
    child = await Node.create(name="child", parent=root)
    nulled_first = await Link.create(source=child, target=root)
    cascaded_first = await Link.create(source=root, target=child)

    rows = await adapter.collect_related([root], limit=1000)
    assert keys(rows.cascaded) == [
        ("kinds.Link", nulled_first.id),
        ("kinds.Link", cascaded_first.id),
        ("kinds.Node", child.id),
    ]
    assert rows.nulled == [] and rows.blocking == []


async def test_set_default_is_reported_as_nulled(kinds_db, adapter):
    root = await Node.create(name="root")
    link = await Link.create(reset=root)

    rows = await adapter.collect_related([root], limit=1000)
    assert [(r.model_key, r.pk, r.nulled_field) for r in rows.nulled] == [("kinds.Link", link.id, "reset")]


async def test_restrict_and_no_action_block(kinds_db, adapter):
    root = await Node.create(name="root")
    child = await Node.create(name="child", parent=root)
    guarded = await Link.create(guard=child)
    held = await Link.create(hold=root)
    nulled_and_held = await Link.create(target=root, hold=child)

    rows = await adapter.collect_related([root], limit=1000)
    assert keys(rows.blocking) == [
        ("kinds.Link", guarded.id),
        ("kinds.Link", held.id),
        ("kinds.Link", nulled_and_held.id),
    ]
    assert keys(rows.cascaded) == [("kinds.Node", child.id)] and rows.nulled == []


class _Rollback(Exception):
    pass


async def _deletes(objs) -> bool:
    try:
        async with in_transaction():
            for obj in objs:
                await obj.delete()
            raise _Rollback
    except _Rollback:
        return True
    except IntegrityError:
        return False


def _dialect() -> str:
    return connections.get("default").capabilities.dialect


async def _restricting_shape(shape, field):
    if shape == "two_starts":
        start = await Node.create(name="start")
        link = await Link.create(**{field: start})
        return [start, link], link
    root = await Node.create(name="root")
    child = await Node.create(name="child", parent=root)
    if shape == "shallow":
        link = await Link.create(source=root, **{field: child})
    elif shape == "grandparent":
        link = await Link.create(source=child, **{field: root})
    else:
        grandchild = await Node.create(name="grandchild", parent=child)
        link = await Link.create(source=grandchild, **{field: child})
    return [root], link


async def test_child_restricting_its_grandparent_blocks(kinds_db, adapter):
    objs, link = await _restricting_shape("grandparent", "guard")

    rows = await adapter.collect_related(objs, limit=1000)
    assert keys(rows.blocking) == [("kinds.Link", link.id)]
    assert ("kinds.Link", link.id) not in keys(rows.cascaded)
    assert not await _deletes(objs)


async def test_cascaded_row_restricting_a_cascaded_parent_blocks(kinds_db, adapter):
    objs, link = await _restricting_shape("three_level", "guard")

    rows = await adapter.collect_related(objs, limit=1000)
    assert keys(rows.blocking) == [("kinds.Link", link.id)]
    assert [key[0] for key in keys(rows.cascaded)] == ["kinds.Node", "kinds.Node"]
    assert not await _deletes(objs)


async def test_starting_object_restricting_another_starting_object_blocks(kinds_db, adapter):
    objs, link = await _restricting_shape("two_starts", "guard")

    rows = await adapter.collect_related(objs, limit=1000)
    assert keys(rows.blocking) == [("kinds.Link", link.id)]
    assert not await _deletes(objs)


async def test_shallow_restricting_cascaded_row_blocks_deliberately_conservative(kinds_db, adapter):
    objs, link = await _restricting_shape("shallow", "guard")

    rows = await adapter.collect_related(objs, limit=1000)
    assert keys(rows.blocking) == [("kinds.Link", link.id)]
    assert [key[0] for key in keys(rows.cascaded)] == ["kinds.Node"]
    assert await _deletes(objs)


async def test_row_restricting_itself_does_not_block(kinds_db, adapter):
    alone = await Node.create(name="alone")
    alone.guard = alone
    await alone.save()
    root = await Node.create(name="root")
    child = await Node.create(name="child", parent=root)
    child.hold = child
    await child.save()

    assert (await adapter.collect_related([alone], limit=1000)).blocking == []
    assert await _deletes([alone])
    rows = await adapter.collect_related([root], limit=1000)
    assert rows.blocking == [] and keys(rows.cascaded) == [("kinds.Node", child.id)]
    assert await _deletes([root])


NO_ACTION_DELETES_ON = {
    "shallow": {"sqlite", "postgres"},
    "grandparent": {"sqlite"},
    "three_level": {"sqlite"},
    "two_starts": set(),
}


@pytest.mark.parametrize("shape", list(NO_ACTION_DELETES_ON))
async def test_no_action_shapes_block_conservatively(kinds_db, adapter, shape):
    objs, link = await _restricting_shape(shape, "hold")

    rows = await adapter.collect_related(objs, limit=1000)
    assert keys(rows.blocking) == [("kinds.Link", link.id)]
    assert await _deletes(objs) == (_dialect() in NO_ACTION_DELETES_ON[shape])


async def test_starting_objects_are_not_reported_as_cascaded_or_nulled(kinds_db, adapter):
    root = await Node.create(name="root")
    child = await Node.create(name="child", parent=root)
    link = await Link.create(source=root, target=child)

    rows = await adapter.collect_related([root, child], limit=1000)
    assert keys(rows.cascaded) == [("kinds.Link", link.id)]
    assert rows.nulled == [] and rows.blocking == []


async def test_blocking_rows_are_capped_and_do_not_count_toward_the_limit(kinds_db, adapter):
    root = await Node.create(name="root")
    for number in range(205, 100, -1):
        await Link.create(id=number, guard=root)

    rows = await adapter.collect_related([root], limit=10)
    assert keys(rows.blocking) == [("kinds.Link", number) for number in range(101, 201)]
    assert not rows.truncated


async def test_foreign_key_without_database_constraint_is_ignored(kinds_db, adapter):
    root = await Node.create(name="root")
    await Link.create(loose=root)

    rows = await adapter.collect_related([root], limit=1000)
    assert rows.cascaded == [] and rows.nulled == [] and rows.blocking == []


async def _snapshot(adapter):
    rows = {("kinds.Node", n.id): adapter.to_dict(n) for n in await Node.all()}
    rows.update({("kinds.Link", n.id): adapter.to_dict(n) for n in await Link.all()})
    return rows


async def test_prediction_matches_what_the_database_does(kinds_db, adapter):
    root = await Node.create(name="root")
    child = await Node.create(name="child", parent=root)
    grandchild = await Node.create(name="grandchild", parent=child)
    survivor = await Node.create(name="survivor")
    await Link.create(source=child, target=root)
    await Link.create(source=root)
    await Link.create(target=grandchild)
    await Link.create(reset=child, source=survivor)
    await Link.create(loose=root, target=survivor)

    rows = await adapter.collect_related([root], limit=1000)
    assert rows.blocking == [] and not rows.truncated and len(rows.nulled) == 2
    before = await _snapshot(adapter)

    await root.delete()

    after = await _snapshot(adapter)
    assert set(before) - set(after) == {("kinds.Node", root.id)} | set(keys(rows.cascaded))
    nulled = {(r.model_key, r.pk): r for r in rows.nulled}
    for key, row in after.items():
        expected = dict(before[key])
        if key in nulled:
            assert nulled[key].raw == before[key]
            expected[f"{nulled[key].nulled_field}_id"] = None
        assert row == expected


async def test_blocked_prediction_matches_the_database(kinds_db, adapter):
    root = await Node.create(name="root")
    await Link.create(hold=root)

    rows = await adapter.collect_related([root], limit=1000)
    assert len(rows.blocking) == 1

    with pytest.raises(IntegrityError):
        await root.delete()
    assert await Node.filter(id=root.id).exists()


async def test_deleting_a_profile_ignores_foreign_keys_tortoise_does_not_store(kinds_db, adapter):
    from tests.app.kinds import Pointer

    gadget = await Gadget.create(code="pointed")
    profile = await Profile.create(gadget=gadget, note="n")
    assert Pointer._meta.fields_map["prof"].related_model is Profile
    rows = await adapter.collect_related([profile], 100)
    assert rows.cascaded == [] and rows.nulled == [] and rows.blocking == []


def _one_to_one_keyed(*extra):
    class Root(Model):
        id = fields.IntField(primary_key=True)

    class Keyed(Model):
        root = fields.OneToOneField("probe.Root", related_name="keyed", primary_key=True, on_delete=fields.CASCADE)

    module = types.ModuleType("devadmin_one_to_one_probe")
    for model in (Root, Keyed, *extra):
        setattr(module, model.__name__, model)
    return module


async def _init_isolated(monkeypatch, module):
    monkeypatch.setitem(sys.modules, module.__name__, module)
    try:
        await Tortoise.init(db_url="sqlite://:memory:", modules={"probe": [module.__name__]})
        await Tortoise.generate_schemas()
    finally:
        await connections.close_all()
        Tortoise.apps.clear()


async def test_a_to_field_naming_the_key_column_is_rejected_when_the_referencing_model_is_initialised_first(
    monkeypatch,
):
    class Explicit(Model):
        id = fields.IntField(primary_key=True)
        keyed = fields.ForeignKeyField("probe.Keyed", to_field="root_id", null=True, on_delete=fields.CASCADE)

    with pytest.raises(ConfigurationError, match="no field named"):
        await _init_isolated(monkeypatch, _one_to_one_keyed(Explicit))


async def test_a_to_field_naming_the_key_column_resolves_when_the_one_to_one_keyed_model_is_initialised_first(
    monkeypatch,
):
    from devadmin.adapters.tortoise import TortoiseAdapter

    class Later(Model):
        id = fields.IntField(primary_key=True)
        note = fields.CharField(max_length=20, default="")
        keyed = fields.ForeignKeyField(
            "probe.Keyed", to_field="root_id", related_name="laters", null=True, on_delete=fields.CASCADE
        )

    module = _one_to_one_keyed(Later)
    assert sorted(name for name in vars(module) if not name.startswith("_")) == ["Keyed", "Later", "Root"]
    monkeypatch.setitem(sys.modules, module.__name__, module)
    try:
        await Tortoise.init(db_url="sqlite://:memory:", modules={"probe": [module.__name__]})
        await Tortoise.generate_schemas()
        Keyed, Root = module.Keyed, module.Root
        assert Later._meta.fields_db_projection["keyed_id"] == "keyed_id"
        root = await Root.create(id=7)
        other_root = await Root.create(id=8)
        keyed = await Keyed.create(root=root)
        other = await Keyed.create(root=other_root)
        mine = await Later.create(note="mine", keyed=keyed)
        await Later.create(note="theirs", keyed=other)
        assert (await Later.get(id=mine.id)).keyed_id == 7
        rows = await TortoiseAdapter().collect_related([keyed], 100)
        assert keys(rows.cascaded) == [("probe.Later", mine.id)]
        assert rows.nulled == [] and rows.blocking == []
    finally:
        await connections.close_all()
        Tortoise.apps.clear()


async def test_sqlite_cannot_create_a_table_keyed_by_a_one_to_one_keyed_model(monkeypatch):
    class Deeper(Model):
        keyed = fields.OneToOneField("probe.Keyed", related_name="deeper", primary_key=True, on_delete=fields.CASCADE)

    with pytest.raises(OperationalError):
        await _init_isolated(monkeypatch, _one_to_one_keyed(Deeper))


async def test_tortoise_stores_no_column_for_a_relation_to_a_one_to_one_keyed_model(kinds_db, adapter):
    for model, name in ((Pointer, "prof"), (Mirror, "profile"), (Graft, "parent")):
        field = model._meta.fields_map[name]
        assert isinstance(field.related_model._meta.pk, OneToOneFieldInstance)
        assert field.source_field not in model._meta.fields_db_projection
    gadget = await Gadget.create(code="g")
    other = await Gadget.create(code="o")
    profile = await Profile.create(gadget=gadget)
    graft = await Graft.create(gadget=gadget)
    await Graft.create(gadget=other, parent=graft)
    await Pointer.create(prof=profile)
    mirror = await Mirror.create(note="m", profile=profile)

    assert await Pointer.all().count() == 0
    assert adapter.to_dict(await Mirror.get(id=mirror.id)) == {"id": mirror.id, "note": "m"}
    assert adapter.to_dict(await Graft.get(gadget_id=other.id)) == {"gadget_id": other.id}


async def test_the_referenced_value_is_the_scalar_the_parent_stores(kinds_db):
    gadget = await Gadget.create(code="g")
    profile = await Profile.create(gadget=gadget)
    graft = await Graft.create(gadget=gadget)

    assert related.referenced_value(profile, Pointer._meta.fields_map["prof"]) == gadget.id
    assert related.referenced_value(profile, Mirror._meta.fields_map["profile"]) == gadget.id
    assert related.referenced_value(graft, Graft._meta.fields_map["parent"]) == gadget.id
    assert related.referenced_value(gadget, Sticker._meta.fields_map["gadget"]) == "g"
    assert related.referenced_value(gadget, Profile._meta.fields_map["gadget"]) == gadget.id


async def _present(models):
    return {(model_key(model), row.pk) for model in models for row in await model.all()}


async def _removed_by_delete(objs, models):
    before = await _present(models)
    try:
        async with in_transaction():
            for obj in objs:
                await obj.delete()
            removed = before - await _present(models)
            raise _Rollback
    except _Rollback:
        return removed


async def test_a_one_to_one_keyed_chain_matches_the_database(kinds_db, adapter):
    gadget = await Gadget.create(code="g")
    other = await Gadget.create(code="o")
    profile = await Profile.create(gadget=gadget, note="n")
    graft = await Graft.create(gadget=gadget)
    await Graft.create(gadget=other, parent=graft)
    await Mirror.create(profile=profile)
    await Pointer.create(prof=profile)
    sticker = await Sticker.create(gadget=gadget)

    rows = await adapter.collect_related([gadget], limit=1000)
    assert keys(rows.cascaded) == [
        ("kinds.Graft", gadget.id),
        ("kinds.Profile", gadget.id),
        ("kinds.Sticker", sticker.id),
    ]
    assert rows.nulled == [] and rows.blocking == [] and not rows.truncated
    models = [Gadget, Profile, Graft, Mirror, Pointer, Sticker]
    assert await _removed_by_delete([gadget], models) == {("kinds.Gadget", gadget.id), *keys(rows.cascaded)}


@pytest.mark.postgres
async def test_deleting_a_one_to_one_keyed_row_matches_the_database(kinds_db, adapter):
    gadget = await Gadget.create(code="g")
    profile = await Profile.create(gadget=gadget, note="n")
    await Mirror.create(profile=profile)
    await Pointer.create(prof=profile)

    rows = await adapter.collect_related([profile], limit=1000)
    assert rows.cascaded == [] and rows.nulled == [] and rows.blocking == []
    models = [Gadget, Profile, Mirror, Pointer]
    assert await _removed_by_delete([profile], models) == {("kinds.Profile", gadget.id)}


async def _books_and_tags():
    author = await Author.create(name="A")
    first = await Book.create(title="1", isbn="1", price=1, status="draft", author=author)
    second = await Book.create(title="2", isbn="2", price=1, status="draft", author=author)
    tags = [await Tag.create(name=name) for name in ("a", "b", "c")]
    await first.tags.add(*tags)
    await second.tags.add(tags[0])
    return author, first, second, tags


def _book_tags(count):
    return [M2MLinks(model_key="models.Book", field="tags", other_model_key="models.Tag", count=count)]


async def test_m2m_links_count_link_rows_on_either_side(db, adapter):
    author, first, second, tags = await _books_and_tags()

    assert await adapter.m2m_links([tags[0]]) == _book_tags(2)
    assert await adapter.m2m_links([first]) == _book_tags(3)
    assert await adapter.m2m_links([tags[0], tags[1]]) == _book_tags(3)
    assert await adapter.m2m_links([first, second]) == _book_tags(4)
    assert await adapter.m2m_links([first, tags[0]]) == _book_tags(4)


async def test_m2m_links_omit_relations_without_links(db, adapter):
    author, *_ = await _books_and_tags()

    assert await adapter.m2m_links([await Tag.create(name="lonely")]) == []
    assert await adapter.m2m_links([author]) == []
    assert await adapter.m2m_links([]) == []


async def test_m2m_links_issue_one_count_query_per_relation(db, adapter, count_queries):
    author, first, second, tags = await _books_and_tags()

    with count_queries() as counter:
        assert await adapter.m2m_links([first, second, *tags]) == _book_tags(4)
    assert counter.count == 1
    with count_queries() as counter:
        assert await adapter.m2m_links([author]) == []
    assert counter.count == 0


async def test_m2m_links_convert_keys_and_order_by_model_then_field(kinds_db, adapter):
    gadget = await Gadget.create(code="g")
    first, second = await CharKey.create(code="k1"), await CharKey.create(code="k2")
    shelf = await Shelf.create()
    await shelf.keys.add(first, second)

    assert await adapter.m2m_links([gadget]) == []
    assert await adapter.m2m_links([first]) == [M2MLinks("kinds.Shelf", "keys", "kinds.CharKey", 1)]
    assert await adapter.m2m_links([shelf, gadget]) == [M2MLinks("kinds.Shelf", "keys", "kinds.CharKey", 2)]
    author, book, *_ = await _books_and_tags()
    assert await adapter.m2m_links([first, book]) == [
        M2MLinks("kinds.Shelf", "keys", "kinds.CharKey", 1),
        *_book_tags(3),
    ]


async def test_m2m_links_count_uuid_keyed_links(kinds_db, adapter):
    gadget = await Gadget.create(code="g")
    other = await Gadget.create(code="o")
    shelf = await Shelf.create()
    await shelf.gadgets.add(gadget, other)

    assert await adapter.m2m_links([gadget]) == [M2MLinks("kinds.Shelf", "gadgets", "kinds.Gadget", 1)]
    assert await adapter.m2m_links([shelf]) == [M2MLinks("kinds.Shelf", "gadgets", "kinds.Gadget", 2)]


async def test_m2m_links_count_only_links_the_delete_removes(kinds_db, adapter):
    from tests.app.kinds import Crate

    key = await CharKey.create(code="K1")
    crate = await Crate.create(name="c")
    await crate.kept.add(key)
    await crate.held.add(key)
    await crate.loose.add(key)
    kept_only = [M2MLinks("kinds.Crate", "kept", "kinds.CharKey", 1)]
    assert await adapter.m2m_links([key]) == kept_only
    assert await adapter.m2m_links([crate]) == kept_only


async def test_a_restrict_m2m_link_blocks_the_delete(kinds_db):
    from tests.app.kinds import Crate

    key = await CharKey.create(code="K1")
    crate = await Crate.create(name="c")
    await crate.held.add(key)
    with pytest.raises(IntegrityError):
        async with in_transaction():
            await key.delete()
    assert await CharKey.filter(code="K1").exists()


def test_the_link_count_reads_the_through_table_unqualified(db, monkeypatch):
    monkeypatch.setattr(Book._meta, "schema", "audit")
    field = Book._meta.fields_map["tags"]
    statement = related._link_count_statement(Book, field, [1, 2], [3])
    sql = statement.get_sql()
    assert 'FROM "book_tag"' in sql
    assert "audit" not in sql


# Link rows of many-to-many fields


def test_link_fields_list_declared_fields_and_whether_a_delete_removes_their_links(kinds_db, adapter):
    from devadmin.adapters.base import LinkField

    fields = {(link.model_key, link.field): link for link in adapter.link_fields()}
    assert fields[("models.Book", "tags")] == LinkField("models.Book", "tags", "models.Tag", True)
    assert fields[("kinds.Peer", "friends")] == LinkField("kinds.Peer", "friends", "kinds.Peer", True)
    assert not fields[("kinds.Crate", "held")].removed_with_ends
    assert not fields[("kinds.Crate", "loose")].removed_with_ends
    assert fields[("kinds.Crate", "kept")].removed_with_ends
    assert ("models.Tag", "books") not in fields


async def test_links_are_added_read_counted_and_removed_by_key(db, adapter):
    author = await Author.create(name="A")
    book = await Book.create(title="T", isbn="1", price=1, status="draft", author=author)
    other = await Book.create(title="U", isbn="2", price=1, status="draft", author=author)
    first, second, third = [await Tag.create(name=name) for name in ("a", "b", "c")]
    assert await adapter.add_links(Book, "tags", book.id, [first.id, second.id]) == 2
    assert await adapter.add_links(Book, "tags", book.id, [second.id, third.id, third.id]) == 1
    await adapter.add_links(Book, "tags", other.id, [first.id])
    assert await adapter.read_links(Book, "tags", [book.id], "owner", 10) == [
        (book.id, first.id), (book.id, second.id), (book.id, third.id)
    ]
    assert await adapter.read_links(Book, "tags", [book.id], "owner", 2) == [(book.id, first.id), (book.id, second.id)]
    assert await adapter.read_links(Book, "tags", [first.id], "target", 10) == [(book.id, first.id), (other.id, first.id)]
    assert await adapter.count_links(Book, "tags", [book.id, other.id], "owner") == {book.id: 3, other.id: 1}
    assert await adapter.count_links(Book, "tags", [first.id, third.id], "target") == {first.id: 2, third.id: 1}
    assert await adapter.remove_links(Book, "tags", book.id, [first.id, third.id]) == 2
    assert [tag.id for tag in await book.tags.all()] == [second.id]
    assert [tag.id for tag in await other.tags.all()] == [first.id]
    assert await adapter.add_links(Book, "tags", book.id, []) == 0
    assert await adapter.remove_links(Book, "tags", book.id, []) == 0


async def test_links_to_uuid_and_string_keys(kinds_db, adapter):
    gadget = await Gadget.create(code="g")
    key = await CharKey.create(code="K-1")
    shelf = await Shelf.create()
    await adapter.add_links(Shelf, "gadgets", shelf.id, [gadget.id])
    await adapter.add_links(Shelf, "keys", shelf.id, ["K-1"])
    assert await adapter.read_links(Shelf, "gadgets", [shelf.id], "owner", 10) == [(shelf.id, gadget.id)]
    assert await adapter.read_links(Shelf, "gadgets", [gadget.id], "target", 10) == [(shelf.id, gadget.id)]
    assert await adapter.read_links(Shelf, "keys", [shelf.id], "owner", 10) == [(shelf.id, "K-1")]
    assert await adapter.count_links(Shelf, "gadgets", [gadget.id], "target") == {gadget.id: 1}
    assert [row.id for row in await shelf.gadgets.all()] == [gadget.id]
    assert [row.id for row in await key.shelves.all()] == [shelf.id]
    assert await adapter.remove_links(Shelf, "gadgets", shelf.id, [gadget.id]) == 1
    assert await shelf.gadgets.all() == []


async def test_self_referential_links_with_a_custom_through_table_and_keys(kinds_db, adapter):
    from tests.app.kinds import Peer

    ann, bob, cid = [await Peer.create(name=name) for name in ("ann", "bob", "cid")]
    await adapter.add_links(Peer, "friends", ann.id, [bob.id, cid.id])
    await adapter.add_links(Peer, "friends", bob.id, [ann.id])
    assert [peer.name for peer in await ann.friends.all().order_by("id")] == ["bob", "cid"]
    assert [peer.name for peer in await bob.friend_of.all()] == ["ann"]
    assert await adapter.read_links(Peer, "friends", [ann.id], "target", 10) == [(bob.id, ann.id)]
    assert await adapter.read_links(Peer, "friends", [ann.id], "owner", 10) == [(ann.id, bob.id), (ann.id, cid.id)]
    await adapter.remove_links(Peer, "friends", ann.id, [bob.id])
    assert [peer.name for peer in await ann.friends.all()] == ["cid"]
    assert [peer.name for peer in await bob.friends.all()] == ["ann"]


@pytest.mark.parametrize("name", ["books", "name", "nope"])
async def test_link_methods_accept_only_declared_many_to_many_fields(db, adapter, name):
    with pytest.raises(ValueError):
        await adapter.read_links(Tag, name, [1], "owner", 10)
    with pytest.raises(ValueError):
        await adapter.add_links(Tag, name, 1, [1])


async def test_link_writes_are_split_into_statements_of_at_most_400_pairs(db, adapter, monkeypatch):
    author = await Author.create(name="A")
    book = await Book.create(title="T", isbn="1", price=1, status="draft", author=author)
    await Tag.bulk_create([Tag(name=f"t{number}") for number in range(500)])
    keys = [tag.id for tag in await Tag.all()]
    connection = Book._meta.db
    statements = []
    execute = connection.execute_query

    async def recorded(query, values=None):
        statements.append((query, len(values or [])))
        return await execute(query, values)

    monkeypatch.setattr(connection, "execute_query", recorded)
    assert await adapter.add_links(Book, "tags", book.id, keys) == 500
    inserts = [count for query, count in statements if query.lstrip().upper().startswith("INSERT")]
    assert len(inserts) == 2 and max(inserts) <= 800
    statements.clear()
    assert await adapter.remove_links(Book, "tags", book.id, keys) == 500
    deletes = [count for query, count in statements if query.lstrip().upper().startswith("DELETE")]
    assert len(deletes) == 2 and max(deletes) <= 401
    assert await book.tags.all() == []
