import asyncio
import re
from datetime import UTC, datetime, timedelta, timezone

import pytest
from tortoise import connections
from tortoise.queryset import DeleteQuery
from tortoise.utils import get_schema_sql

import devadmin
from devadmin.adapters.tortoise.models import DevadminAction, DevadminChange
from devadmin.history.records import ActionRecord, ChangeRecord, HistoryEntry
from tests.app.kinds import Gadget, Pairing
from tests.app.models import Account, Author, Book, Publisher


def _action(**overrides) -> ActionRecord:
    values = dict(
        actor_id=None, actor_repr="system", kind="custom", summary="s", source="code", ip=None, meta={}
    )
    values.update(overrides)
    return ActionRecord(**values)


def _change(**overrides) -> ChangeRecord:
    values = dict(
        model_key="models.Book",
        object_pk="1",
        object_repr="Old",
        op="update",
        changes={"title": {"old": "A", "new": "B"}},
        snapshot={"title": "B"},
        field_labels={"title": {"label": "Title", "type": "str"}},
    )
    values.update(overrides)
    return ChangeRecord(**values)


async def test_action_writes_one_action_and_its_changes(db, history, adapter, author):
    book = await Book.create(title="Old", isbn="1", price=1, status="draft", author=author)
    async with history.action(actor=None, summary="Bulk rename") as act:
        before = history.snapshot(book)
        book.title = "New"
        await book.save()
        await act.record_update(book, before=before)
    entries = await adapter.history.object_history("models.Book", str(book.id), 0, 10)
    assert len(entries) == 1
    assert entries[0].summary == "Bulk rename" and entries[0].source == "code"
    assert entries[0].changes[0].changes == {"title": {"old": "Old", "new": "New"}}


async def test_nothing_is_written_when_nothing_changed(db, history, adapter, book):
    async with history.action(actor=None, summary="noop") as act:
        await act.record_update(book, before=history.snapshot(book))
    assert await adapter.history.recent(0, 10) == []


async def test_nothing_is_written_when_the_block_raises(db, history, adapter, book):
    with pytest.raises(RuntimeError):
        async with history.action(actor=None, summary="boom") as act:
            await act.record_create(book)
            raise RuntimeError
    assert await adapter.history.recent(0, 10) == []


async def test_history_rolls_back_with_the_callers_transaction(db, history, adapter, book):
    with pytest.raises(RuntimeError):
        async with adapter.atomic():
            async with history.action(actor=None, summary="x") as act:
                await act.record_create(book)
            raise RuntimeError
    assert await adapter.history.recent(0, 10) == []


async def test_purge_removes_old_actions_only(db, history, adapter, book, old_action_id):
    removed = await adapter.history.purge(older_than=datetime.now(UTC) - timedelta(days=365))
    assert removed == 1
    assert await DevadminChange.filter(action_id=old_action_id).count() == 0


def test_proxy_raises_before_configuration():
    with pytest.raises(RuntimeError, match="devadmin is not configured"):
        devadmin.history.snapshot(object())


async def test_proxy_action_raises_before_configuration():
    with pytest.raises(RuntimeError, match="devadmin is not configured"):
        async with devadmin.history.action(actor=None, summary="x"):
            pass


async def test_proxy_delegates_to_the_bound_history(db, bound_history, adapter, book):
    async with devadmin.history.action(actor=None, summary="via proxy") as act:
        before = devadmin.history.snapshot(book)
        book.title = "New"
        await book.save()
        await act.record_update(book, before=before)
    entries = await adapter.history.recent(0, 10)
    assert [entry.summary for entry in entries] == ["via proxy"]


def test_proxy_raises_again_after_unbinding(history):
    devadmin.history.bind(history)
    devadmin.history.bind(None)
    with pytest.raises(RuntimeError, match="devadmin is not configured"):
        devadmin.history.snapshot(object())


def test_history_package_is_still_the_package():
    from devadmin import history

    assert history.__name__ == "devadmin.history"
    assert history.__path__


async def test_committed_caller_transaction_keeps_the_history(db, history, adapter, book):
    async with adapter.atomic():
        async with history.action(actor=None, summary="x") as act:
            await act.record_create(book)
    assert [entry.summary for entry in await adapter.history.recent(0, 10)] == ["x"]


async def test_insert_outside_a_transaction_is_all_or_nothing(db, adapter, monkeypatch):
    async def fail(*args, **kwargs):
        raise RuntimeError("disk full")

    monkeypatch.setattr(DevadminChange, "bulk_create", fail)
    with pytest.raises(RuntimeError, match="disk full"):
        await adapter.history.insert(_action(), [_change()])
    assert await DevadminAction.all().count() == 0


async def test_insert_inside_a_transaction_rolls_back_with_it(db, adapter):
    with pytest.raises(RuntimeError):
        async with adapter.atomic():
            await adapter.history.insert(_action(), [_change()])
            raise RuntimeError
    assert await DevadminAction.all().count() == 0
    assert await DevadminChange.all().count() == 0


async def test_insert_returns_the_action_id_and_stores_every_field(db, adapter):
    action_id = await adapter.history.insert(
        _action(actor_id="7", actor_repr="root@b.uz", kind="update", summary="S", source="panel",
                ip="10.0.0.1", meta={"k": [1, 2]}),
        [_change(), _change(object_pk="2", op="create")],
    )
    row = await DevadminAction.get(id=action_id)
    assert (row.actor_id, row.actor_repr, row.kind, row.summary, row.source, row.ip, row.meta) == (
        "7", "root@b.uz", "update", "S", "panel", "10.0.0.1", {"k": [1, 2]}
    )
    assert row.created_at.tzinfo is not None
    changes = await DevadminChange.filter(action_id=action_id).order_by("id")
    assert [(c.object_pk, c.op) for c in changes] == [("1", "update"), ("2", "create")]
    assert changes[0].changes == {"title": {"old": "A", "new": "B"}}
    assert changes[0].snapshot == {"title": "B"}
    assert changes[0].field_labels == {"title": {"label": "Title", "type": "str"}}


async def test_insert_truncates_reprs_and_keeps_the_summary_whole(db, adapter):
    action_id = await adapter.history.insert(
        _action(actor_repr="a" * 300, summary="s" * 5000), [_change(object_repr="r" * 300)]
    )
    row = await DevadminAction.get(id=action_id)
    change = await DevadminChange.get(action_id=action_id)
    assert row.actor_repr == "a" * 255 and row.summary == "s" * 5000
    assert change.object_repr == "r" * 255


async def test_insert_stores_an_empty_meta_for_none(db, adapter):
    action_id = await adapter.history.insert(_action(meta=None), [])
    assert (await DevadminAction.get(id=action_id)).meta == {}


@pytest.mark.parametrize(
    "action, change",
    [
        (dict(kind="bogus"), {}),
        (dict(source="cli"), {}),
        (dict(actor_id="1" * 65), {}),
        (dict(ip="1" * 46), {}),
        ({}, dict(object_pk="1" * 256)),
        ({}, dict(model_key="m" * 256)),
        ({}, dict(op="merge")),
    ],
)
async def test_insert_rejects_values_it_cannot_store_faithfully(db, adapter, action, change):
    with pytest.raises(ValueError):
        await adapter.history.insert(_action(**action), [_change(**change)])
    assert await DevadminAction.all().count() == 0


@pytest.mark.parametrize("kind", ["create", "update", "delete", "action", "custom", "login", "login_failed", "export"])
async def test_insert_accepts_every_kind(db, adapter, kind):
    await adapter.history.insert(_action(kind=kind), [])
    assert [entry.kind for entry in await adapter.history.recent(0, 10)] == [kind]


async def test_insert_accepts_keys_of_exactly_255_characters(db, adapter):
    await adapter.history.insert(_action(), [_change(object_pk="1" * 255, model_key="m" * 255)])
    entries = await adapter.history.object_history("m" * 255, "1" * 255, 0, 10)
    assert len(entries) == 1


async def test_recent_is_newest_first_with_all_changes(db, adapter):
    first = await adapter.history.insert(_action(summary="first"), [_change(), _change(object_pk="2")])
    login = await adapter.history.insert(_action(summary="login", kind="login"), [])
    entries = await adapter.history.recent(0, 10)
    assert [(e.action_id, e.summary) for e in entries] == [(login, "login"), (first, "first")]
    assert entries[0].changes == []
    assert [c.object_pk for c in entries[1].changes] == ["1", "2"]
    assert all(isinstance(c, ChangeRecord) for c in entries[1].changes)
    assert isinstance(entries[0], HistoryEntry)
    assert entries[0].created_at.tzinfo is not None


async def test_recent_pages(db, adapter):
    ids = [await adapter.history.insert(_action(summary=str(n)), []) for n in range(5)]
    assert [e.action_id for e in await adapter.history.recent(1, 2)] == [ids[3], ids[2]]
    assert await adapter.history.recent(5, 2) == []


async def test_object_history_lists_only_that_objects_changes(db, adapter):
    both = await adapter.history.insert(
        _action(summary="both"), [_change(object_pk="1"), _change(object_pk="2"), _change(model_key="models.Author")]
    )
    other = await adapter.history.insert(_action(summary="other"), [_change(object_pk="2")])
    mine = await adapter.history.insert(_action(summary="mine"), [_change(object_pk="1", op="delete")])
    entries = await adapter.history.object_history("models.Book", "1", 0, 10)
    assert [e.action_id for e in entries] == [mine, both]
    assert [(c.model_key, c.object_pk) for c in entries[1].changes] == [("models.Book", "1")]
    assert entries[0].changes[0].op == "delete"
    assert other not in [e.action_id for e in entries]


async def test_object_history_pages(db, adapter):
    ids = [await adapter.history.insert(_action(summary=str(n)), [_change()]) for n in range(5)]
    page = await adapter.history.object_history("models.Book", "1", 2, 2)
    assert [e.action_id for e in page] == [ids[2], ids[1]]


async def test_order_is_by_id_when_timestamps_are_equal(db, adapter):
    ids = [await adapter.history.insert(_action(summary=str(n)), [_change()]) for n in range(3)]
    moment = datetime.now(UTC) - timedelta(days=1)
    await DevadminAction.all().update(created_at=moment)
    assert [e.action_id for e in await adapter.history.recent(0, 10)] == ids[::-1]
    assert [e.action_id for e in await adapter.history.object_history("models.Book", "1", 0, 10)] == ids[::-1]


@pytest.mark.parametrize("size", [1, 12])
async def test_reads_use_two_queries_whatever_the_page_size(db, adapter, count_queries, size):
    for number in range(size):
        await adapter.history.insert(_action(), [_change(), _change(object_pk=str(number + 100))])
    with count_queries() as counter:
        assert len(await adapter.history.recent(0, 50)) == size
    assert counter.count == 2
    with count_queries() as counter:
        assert len(await adapter.history.object_history("models.Book", "1", 0, 50)) == size
    assert counter.count == 2


async def test_purge_works_in_batches_and_counts_actions(db, adapter):
    old = datetime.now(UTC) - timedelta(days=400)
    for _ in range(5):
        action_id = await adapter.history.insert(_action(), [_change(), _change(object_pk="2")])
        await DevadminAction.filter(id=action_id).update(created_at=old)
    kept = await adapter.history.insert(_action(summary="kept"), [_change()])
    assert await adapter.history.purge(older_than=datetime.now(UTC) - timedelta(days=365), batch=2) == 5
    assert [e.action_id for e in await adapter.history.recent(0, 10)] == [kept]
    assert await DevadminChange.all().count() == 1


async def test_purge_commits_each_batch_on_its_own(db, adapter, monkeypatch):
    old = datetime.now(UTC) - timedelta(days=400)
    for _ in range(3):
        action_id = await adapter.history.insert(_action(), [_change()])
        await DevadminAction.filter(id=action_id).update(created_at=old)
    original = DeleteQuery._execute
    calls = []

    async def fail_on_second_batch(self):
        calls.append(self.model)
        if self.model is DevadminAction and calls.count(DevadminAction) == 2:
            raise RuntimeError("crash")
        return await original(self)

    monkeypatch.setattr(DeleteQuery, "_execute", fail_on_second_batch)
    with pytest.raises(RuntimeError, match="crash"):
        await adapter.history.purge(older_than=datetime.now(UTC) - timedelta(days=365), batch=1)
    monkeypatch.undo()
    assert await DevadminAction.all().count() == 2
    assert await DevadminChange.all().count() == 2


async def test_purge_compares_instants_not_wall_clock_text(db, adapter):
    action_id = await adapter.history.insert(_action(), [_change()])
    created = (await DevadminAction.get(id=action_id)).created_at
    tashkent = timezone(timedelta(hours=5))
    just_before = (created - timedelta(seconds=1)).astimezone(tashkent)
    just_after = (created + timedelta(seconds=1)).astimezone(tashkent)
    assert await adapter.history.purge(older_than=just_before) == 0
    assert await adapter.history.purge(older_than=just_after) == 1


async def test_purge_rejects_naive_datetimes_and_empty_batches(db, adapter):
    with pytest.raises(ValueError):
        await adapter.history.purge(older_than=datetime.now())
    with pytest.raises(ValueError):
        await adapter.history.purge(older_than=datetime.now(UTC), batch=0)


async def test_snapshot_is_a_copy_that_later_changes_do_not_reach(db, history, author):
    book = await Book.create(title="Old", isbn="1", price=1, status="draft", author=author, meta={"a": [1]})
    before = history.snapshot(book)
    book.title = "New"
    book.meta["a"].append(2)
    assert before["title"] == "Old" and before["meta"] == {"a": [1]}
    assert before is not history.snapshot(book)


async def test_json_mutated_in_place_is_recorded(db, history, adapter, author):
    book = await Book.create(title="Old", isbn="1", price=1, status="draft", author=author, meta={"a": [1]})
    async with history.action(actor=None, summary="json") as act:
        before = history.snapshot(book)
        book.meta["a"].append(2)
        await book.save()
        await act.record_update(book, before=before)
    [entry] = await adapter.history.object_history("models.Book", str(book.id), 0, 10)
    assert entry.changes[0].changes == {"meta": {"old": {"a": [1]}, "new": {"a": [1, 2]}}}


async def test_actor_none_is_the_system(db, history, book):
    async with history.action(actor=None, summary="x") as act:
        await act.record_create(book)
    row = await DevadminAction.get()
    assert (row.actor_id, row.actor_repr, row.kind, row.source, row.ip, row.meta) == (
        None, "system", "custom", "code", None, {}
    )


async def test_actor_is_stored_by_key_and_repr(db, history, book):
    account = await Account.create(email="root@b.uz")
    async with history.action(
        actor=account, summary="x", kind="update", source="panel", ip="127.0.0.1", meta={"path": "/b"}
    ) as act:
        await act.record_create(book)
    row = await DevadminAction.get()
    assert (row.actor_id, row.actor_repr, row.kind, row.source, row.ip, row.meta) == (
        str(account.id), "root@b.uz", "update", "panel", "127.0.0.1", {"path": "/b"}
    )


async def test_record_create_stores_the_current_state(db, history, adapter, book, author):
    async with history.action(actor=None, summary="add") as act:
        await act.record_create(book)
    [entry] = await adapter.history.object_history("models.Book", str(book.id), 0, 10)
    [change] = entry.changes
    assert change.op == "create" and change.object_repr == "Old"
    assert change.changes["title"] == {"old": None, "new": "Old"}
    assert change.snapshot["author"] == {"pk": author.id, "repr": "Leo Tolstoy"}


async def test_record_update_resolves_the_old_foreign_key_text(db, history, adapter, book, author):
    other = await Author.create(name="Fyodor Dostoevsky")
    async with history.action(actor=None, summary="move") as act:
        before = history.snapshot(book)
        book.author = other
        await book.save()
        await act.record_update(book, before=before)
    [entry] = await adapter.history.object_history("models.Book", str(book.id), 0, 10)
    assert entry.changes[0].changes == {
        "author": {"old": {"pk": author.id, "repr": "Leo Tolstoy"}, "new": {"pk": other.id, "repr": "Fyodor Dostoevsky"}}
    }


async def test_old_foreign_key_text_costs_one_query_per_target_model(db, history, book, author, count_queries):
    other = await Author.create(name="Other")
    book.publisher = await Publisher.create(name="First house")
    await book.save()
    house = await Publisher.create(name="House")
    before = history.snapshot(book)
    book.author = other
    book.publisher = house
    await book.save()
    async with history.action(actor=None, summary="x") as act:
        with count_queries() as given:
            await act.record_update(
                book, before=before, fk_reprs_before={"author": "Leo Tolstoy", "publisher": "First house"}
            )
    async with history.action(actor=None, summary="y") as act:
        with count_queries() as resolved:
            await act.record_update(book, before=before)
    assert resolved.count == given.count + 2


async def test_given_old_foreign_key_text_is_used(db, history, adapter, book, author):
    other = await Author.create(name="Other")
    async with history.action(actor=None, summary="x") as act:
        before = history.snapshot(book)
        book.author = other
        await book.save()
        await act.record_update(book, before=before, fk_reprs_before={"author": "Given"})
    [entry] = await adapter.history.object_history("models.Book", str(book.id), 0, 10)
    assert entry.changes[0].changes["author"]["old"] == {"pk": author.id, "repr": "Given"}


async def test_unchanged_update_makes_no_queries_for_foreign_keys(db, history, book, count_queries):
    async with history.action(actor=None, summary="x") as act:
        with count_queries() as counter:
            await act.record_update(book, before=history.snapshot(book))
    assert counter.count == 0


async def test_sensitive_fields_are_not_stored(db, history, adapter):
    account = await Account.create(email="a@b.uz", password_hash="hash:OLD-SECRET")
    async with history.action(actor=None, summary="pw") as act:
        before = history.snapshot(account)
        account.password_hash = "hash:NEW-SECRET"
        await account.save()
        await act.record_update(account, before=before)
    [entry] = await adapter.history.object_history("models.Account", str(account.id), 0, 10)
    assert entry.changes[0].changes == {"password_hash": {"changed": True}}
    assert "SECRET" not in repr(entry)


async def test_record_delete_is_built_from_the_given_values(db, history, adapter, book, author, count_queries):
    info = next(m for m in adapter.list_models() if m.key == "models.Book")
    before = history.snapshot(book)
    await book.delete()
    async with history.action(actor=None, summary="del") as act:
        with count_queries() as counter:
            await act.record_delete(info, book.id, "Old", before, fk_reprs_before={"author": "Leo Tolstoy"})
    assert counter.count == 0
    [entry] = await adapter.history.object_history("models.Book", str(book.id), 0, 10)
    [change] = entry.changes
    assert change.op == "delete" and change.changes == {} and change.object_repr == "Old"
    assert change.snapshot["title"] == "Old"
    assert change.snapshot["author"] == {"pk": author.id, "repr": "Leo Tolstoy"}


async def test_add_appends_a_ready_record(db, history, adapter):
    async with history.action(actor=None, summary="x") as act:
        act.add(_change(object_pk="9"))
    [entry] = await adapter.history.object_history("models.Book", "9", 0, 10)
    assert entry.changes == [_change(object_pk="9")]


async def test_two_updates_of_one_object_make_one_change(db, history, adapter, book):
    async with history.action(actor=None, summary="loop") as act:
        for title in ("Middle", "New"):
            before = history.snapshot(book)
            book.title = title
            await book.save()
            await act.record_update(book, before=before)
    [entry] = await adapter.history.object_history("models.Book", str(book.id), 0, 10)
    assert entry.changes[0].changes == {"title": {"old": "Old", "new": "New"}}
    assert entry.changes[0].snapshot["title"] == "New"


async def test_merged_updates_keep_old_foreign_key_text_from_the_start(db, history, adapter, book, author):
    second = await Author.create(name="Second")
    third = await Author.create(name="Third")
    async with history.action(actor=None, summary="loop") as act:
        before = history.snapshot(book)
        book.title = "New"
        await book.save()
        await act.record_update(book, before=before)
        before = history.snapshot(book)
        book.author = second
        await book.save()
        await act.record_update(book, before=before)
        before = history.snapshot(book)
        book.author = third
        await book.save()
        await act.record_update(book, before=before)
    [entry] = await adapter.history.object_history("models.Book", str(book.id), 0, 10)
    assert entry.changes[0].changes == {
        "title": {"old": "Old", "new": "New"},
        "author": {"old": {"pk": author.id, "repr": "Leo Tolstoy"}, "new": {"pk": third.id, "repr": "Third"}},
    }


async def test_updates_that_cancel_out_record_nothing(db, history, adapter, book):
    async with history.action(actor=None, summary="loop") as act:
        for title in ("Middle", "Old"):
            before = history.snapshot(book)
            book.title = title
            await book.save()
            await act.record_update(book, before=before)
    assert await adapter.history.recent(0, 10) == []


async def test_create_then_update_stays_a_create_with_the_final_values(db, history, adapter, author):
    async with history.action(actor=None, summary="x") as act:
        book = await Book.create(title="Old", isbn="1", price=1, status="draft", author=author)
        await act.record_create(book)
        before = history.snapshot(book)
        book.title = "New"
        await book.save()
        await act.record_update(book, before=before)
    [entry] = await adapter.history.object_history("models.Book", str(book.id), 0, 10)
    [change] = entry.changes
    assert change.op == "create" and change.changes["title"] == {"old": None, "new": "New"}


async def test_create_then_delete_records_nothing_for_that_object(db, history, adapter, author):
    info = next(m for m in adapter.list_models() if m.key == "models.Book")
    async with history.action(actor=None, summary="x") as act:
        book = await Book.create(title="Old", isbn="1", price=1, status="draft", author=author)
        await act.record_create(book)
        before = history.snapshot(book)
        await book.delete()
        await act.record_delete(info, book.id, "Old", before)
        await act.record_create(author)
    [entry] = await adapter.history.recent(0, 10)
    assert [(c.model_key, c.op) for c in entry.changes] == [("models.Author", "create")]


async def test_update_then_delete_is_a_delete_of_the_starting_row(db, history, adapter, book, author):
    info = next(m for m in adapter.list_models() if m.key == "models.Book")
    async with history.action(actor=None, summary="x") as act:
        before = history.snapshot(book)
        book.title = "New"
        await book.save()
        await act.record_update(book, before=before)
        before = history.snapshot(book)
        await book.delete()
        await act.record_delete(info, book.id, "New", before)
    [entry] = await adapter.history.object_history("models.Book", str(book.id), 0, 10)
    [change] = entry.changes
    assert change.op == "delete" and change.snapshot["title"] == "Old"
    assert change.snapshot["author"] == {"pk": author.id, "repr": "Leo Tolstoy"}


async def test_creating_an_already_recorded_object_is_an_error(db, history, book):
    async with history.action(actor=None, summary="x") as act:
        await act.record_create(book)
        with pytest.raises(ValueError):
            await act.record_create(book)


async def test_changes_keep_the_order_they_were_recorded_in(db, history, adapter, book, author):
    async with history.action(actor=None, summary="x") as act:
        await act.record_create(author)
        await act.record_create(book)
    [entry] = await adapter.history.recent(0, 10)
    assert [c.model_key for c in entry.changes] == ["models.Author", "models.Book"]


async def test_nested_blocks_make_one_action(db, history, adapter, book, author):
    async with history.action(actor=None, summary="outer") as outer:
        await outer.record_create(author)
        async with history.action(actor=None, summary="inner", kind="action") as inner:
            before = history.snapshot(book)
            book.title = "New"
            await book.save()
            await inner.record_update(book, before=before)
        assert await adapter.history.recent(0, 10) == []
    [entry] = await adapter.history.recent(0, 10)
    assert entry.summary == "outer" and entry.kind == "custom"
    assert [(c.model_key, c.op) for c in entry.changes] == [("models.Author", "create"), ("models.Book", "update")]


async def test_nested_changes_merge_with_the_outer_ones(db, history, adapter, book):
    async with history.action(actor=None, summary="outer") as outer:
        before = history.snapshot(book)
        book.title = "Middle"
        await book.save()
        await outer.record_update(book, before=before)
        async with history.action(actor=None, summary="inner") as inner:
            before = history.snapshot(book)
            book.title = "New"
            await book.save()
            await inner.record_update(book, before=before)
    [entry] = await adapter.history.recent(0, 10)
    assert [c.changes for c in entry.changes] == [{"title": {"old": "Old", "new": "New"}}]


async def test_a_failed_nested_block_adds_nothing_to_the_outer_action(db, history, adapter, book, author):
    async with history.action(actor=None, summary="outer") as outer:
        await outer.record_create(author)
        with pytest.raises(RuntimeError):
            async with history.action(actor=None, summary="inner") as inner:
                await inner.record_create(book)
                raise RuntimeError
    [entry] = await adapter.history.recent(0, 10)
    assert [c.model_key for c in entry.changes] == ["models.Author"]


async def test_blocks_after_a_nested_one_are_top_level_again(db, history, adapter, book, author):
    async with history.action(actor=None, summary="first") as outer:
        await outer.record_create(author)
        async with history.action(actor=None, summary="nested") as inner:
            before = history.snapshot(book)
            book.title = "Middle"
            await book.save()
            await inner.record_update(book, before=before)
    async with history.action(actor=None, summary="second") as act:
        before = history.snapshot(book)
        book.title = "New"
        await book.save()
        await act.record_update(book, before=before)
    entries = await adapter.history.recent(0, 10)
    assert [e.summary for e in entries] == ["second", "first"]
    assert [c.changes for c in entries[0].changes] == [{"title": {"old": "Middle", "new": "New"}}]
    assert [c.model_key for c in entries[1].changes] == ["models.Author", "models.Book"]


async def test_concurrent_tasks_each_write_their_own_action(db, history, adapter, author):
    first = await Book.create(title="First", isbn="1", price=1, status="draft", author=author)
    second = await Book.create(title="Second", isbn="2", price=1, status="draft", author=author)
    both_inside = asyncio.Barrier(2)

    async def record(book: Book, summary: str) -> None:
        async with history.action(actor=None, summary=summary) as act:
            await both_inside.wait()
            await act.record_create(book)
            await asyncio.sleep(0)

    await asyncio.gather(record(first, "a"), record(second, "b"))
    entries = {e.summary: e for e in await adapter.history.recent(0, 10)}
    assert set(entries) == {"a", "b"}
    assert [c.object_pk for c in entries["a"].changes] == [str(first.id)]
    assert [c.object_pk for c in entries["b"].changes] == [str(second.id)]


async def test_recording_after_the_block_ended_is_an_error(db, history, book):
    async with history.action(actor=None, summary="x") as act:
        pass
    with pytest.raises(RuntimeError):
        await act.record_create(book)


async def test_bad_kind_or_source_is_rejected_when_the_block_starts(db, history):
    with pytest.raises(ValueError):
        async with history.action(actor=None, summary="x", kind="bogus"):
            pytest.fail("the block must not run")
    with pytest.raises(ValueError):
        async with history.action(actor=None, summary="x", source="cli"):
            pytest.fail("the block must not run")


async def test_each_model_is_described_once_per_history(db, history, adapter, author, monkeypatch):
    calls = []
    describe = adapter.describe

    def counting(model):
        calls.append(model)
        return describe(model)

    monkeypatch.setattr(adapter, "describe", counting)
    async with history.action(actor=None, summary="bulk") as act:
        for number in range(5):
            book = await Book.create(title=f"B{number}", isbn=str(number), price=1, status="draft", author=author)
            await act.record_create(book)
    assert calls.count(Book) == 1
    [entry] = await adapter.history.recent(0, 10)
    assert len(entry.changes) == 5


async def test_a_task_outliving_its_parent_block_writes_its_own_action(db, history, adapter, book, author):
    outer_done = asyncio.Event()

    async def later() -> None:
        await outer_done.wait()
        async with history.action(actor=None, summary="later") as act:
            await act.record_create(book)

    async with history.action(actor=None, summary="outer") as act:
        await act.record_create(author)
        task = asyncio.create_task(later())
    outer_done.set()
    await task
    assert [e.summary for e in await adapter.history.recent(0, 10)] == ["later", "outer"]


async def test_tables_carry_the_declared_indexes(db):
    sql = get_schema_sql(connections.get("default"), safe=False)
    index_columns = re.findall(r'CREATE INDEX [^\n]* ON "(devadmin_\w+)" \(([^)]*)\)', sql)
    assert sorted(index_columns) == [
        ("devadmin_action", '"actor_id", "created_at"'),
        ("devadmin_action", '"created_at"'),
        ("devadmin_change", '"action_id"'),
        ("devadmin_change", '"model_key", "object_pk", "id"'),
    ]


async def _child_outliving_parent(history, adapter, book, author, change_book: bool) -> list[HistoryEntry]:
    child_inside = asyncio.Event()
    parent_done = asyncio.Event()

    async def child() -> None:
        async with history.action(actor=None, summary="child") as act:
            child_inside.set()
            await parent_done.wait()
            if change_book:
                before = history.snapshot(book)
                book.title = "New"
                await book.save()
                await act.record_update(book, before=before)

    async with history.action(actor=None, summary="parent") as act:
        await act.record_create(author)
        task = asyncio.create_task(child())
        await child_inside.wait()
    parent_done.set()
    await task
    return await adapter.history.recent(0, 10)


async def test_a_nested_block_that_outlives_its_parent_writes_its_own_action(db, history, adapter, book, author):
    entries = await _child_outliving_parent(history, adapter, book, author, change_book=True)
    assert [e.summary for e in entries] == ["child", "parent"]
    assert [(c.model_key, c.changes) for c in entries[0].changes] == [
        ("models.Book", {"title": {"old": "Old", "new": "New"}})
    ]
    assert [c.model_key for c in entries[1].changes] == ["models.Author"]


async def test_a_nested_block_that_outlives_its_parent_and_records_nothing_writes_nothing(
    db, history, adapter, book, author
):
    entries = await _child_outliving_parent(history, adapter, book, author, change_book=False)
    assert [e.summary for e in entries] == ["parent"]


async def test_a_closed_collector_refuses_nested_changes(db, history, book):
    async with history.action(actor=None, summary="parent") as parent:
        pass
    async with history.action(actor=None, summary="child") as child:
        await child.record_create(book)
    with pytest.raises(RuntimeError):
        parent._absorb(child)


async def test_an_unstorable_change_fails_at_block_exit(db, history, adapter):
    info = next(m for m in adapter.list_models() if m.key == "models.Book")
    with pytest.raises(ValueError):
        async with history.action(actor=None, summary="x") as act:
            await act.record_delete(info, "1" * 256, "long", {"id": 1, "title": "t"})
    assert await DevadminAction.all().count() == 0


async def test_an_unstorable_change_rolls_back_the_callers_transaction(db, history, adapter, author):
    info = next(m for m in adapter.list_models() if m.key == "models.Book")
    with pytest.raises(ValueError):
        async with adapter.atomic():
            await Book.create(title="Rolled back", isbn="9", price=1, status="draft", author=author)
            async with history.action(actor=None, summary="x") as act:
                await act.record_delete(info, "1" * 256, "long", {"id": 1, "title": "t"})
    assert await Book.filter(isbn="9").count() == 0
    assert await DevadminAction.all().count() == 0


async def test_old_texts_of_two_keys_to_one_target_cost_one_query(kinds_db, history, adapter, count_queries):
    first, second, third, fourth = [await Gadget.create(code=f"G{number}") for number in range(1, 5)]
    pairing = await Pairing.create(left=first, right=second)
    before = history.snapshot(pairing)
    pairing.left = third
    pairing.right = fourth
    await pairing.save()
    async with history.action(actor=None, summary="given") as act:
        with count_queries() as given:
            await act.record_update(pairing, before=before, fk_reprs_before={"left": "L", "right": "R"})
    async with history.action(actor=None, summary="resolved") as act:
        with count_queries() as resolved:
            await act.record_update(pairing, before=before)
    assert resolved.count == given.count + 1
    entries = await adapter.history.object_history("kinds.Pairing", str(pairing.id), 0, 10)
    assert entries[0].summary == "resolved"
    assert entries[0].changes[0].changes == {
        "left": {
            "old": {"pk": str(first.id), "repr": "G1"},
            "new": {"pk": str(third.id), "repr": "G3"},
        },
        "right": {
            "old": {"pk": "G2", "repr": "G2"},
            "new": {"pk": "G4", "repr": "G4"},
        },
    }


def test_bound_returns_what_is_bound(history):
    assert devadmin.history.bound() is None
    devadmin.history.bind(history)
    assert devadmin.history.bound() is history
    assert devadmin.history._bound is history
    devadmin.history.bind(None)
    assert devadmin.history.bound() is None and devadmin.history._bound is None


async def test_one_action_is_read_with_all_its_changes(db, adapter):
    action = ActionRecord(actor_id=None, actor_repr="system", kind="delete", summary="", source="panel", ip=None, meta={"a": 1})
    changes = [
        ChangeRecord("models.Author", "1", "Leo", "delete", {}, {"name": "Leo"}, {}),
        ChangeRecord("models.Book", "2", "Old", "delete", {}, {"title": "Old"}, {}),
    ]
    action_id = await adapter.history.insert(action, changes)
    other = await adapter.history.insert(action, [ChangeRecord("models.Book", "3", "x", "delete", {}, {}, {})])
    entry = await adapter.history.action(action_id)
    assert isinstance(entry, HistoryEntry) and entry.action_id == action_id and entry.meta == {"a": 1}
    assert [(change.model_key, change.object_pk) for change in entry.changes] == [("models.Author", "1"), ("models.Book", "2")]
    assert (await adapter.history.action(other)).changes[0].object_pk == "3"
    assert await adapter.history.action(other + 1) is None


def _bulk(count: int, op: str = "update", model_key: str = "models.Book", start: int = 1) -> list[ChangeRecord]:
    return [_change(model_key=model_key, object_pk=str(number), op=op) for number in range(start, start + count)]


async def test_recent_with_a_cap_reads_few_rows_of_a_large_action(db, adapter, count_queries):
    big = await adapter.history.insert(_action(summary="big"), _bulk(5000))
    small = await adapter.history.insert(_action(summary="small"), _bulk(3, start=9000))
    with count_queries() as counter:
        entries = await adapter.history.recent(0, 10, per_action=21)
    assert [entry.action_id for entry in entries] == [small, big]
    assert [len(entry.changes) for entry in entries] == [3, 21]
    assert [entry.total for entry in entries] == [3, 5000]
    assert [change.object_pk for change in entries[1].changes] == [str(number) for number in range(1, 22)]
    assert counter.count <= 4 and counter.rows <= 2 + 3 + 21 + 2 + 5


async def test_recent_without_a_cap_reads_every_change(db, adapter):
    await adapter.history.insert(_action(), _bulk(30))
    (entry,) = await adapter.history.recent(0, 10)
    assert len(entry.changes) == 30 and entry.total is None


async def test_a_capped_entry_knows_which_loaded_changes_repeat_beyond_the_cap(db, adapter):
    changes = [*_bulk(3, op="delete"), *_bulk(30, start=100), *_bulk(1, op="delete", start=2)]
    action_id = await adapter.history.insert(_action(kind="delete", source="panel"), changes)
    (entry,) = await adapter.history.recent(0, 10, per_action=5)
    assert entry.action_id == action_id and entry.total == 34
    assert entry.repeated == frozenset({("models.Book", "2", "delete")})
    (whole,) = await adapter.history.recent(0, 10)
    assert whole.repeated == frozenset()


async def test_a_capped_inline_save_also_reads_its_marker(db, adapter):
    meta = {"inline": {"model": "models.Author", "pk": "7"}}
    marker = ChangeRecord("models.Author", "7", "Leo", "update", {}, {}, {})
    action_id = await adapter.history.insert(_action(kind="update", source="panel", meta=meta), [*_bulk(40), marker])
    (entry,) = await adapter.history.recent(0, 10, per_action=5)
    assert entry.action_id == action_id and entry.total == 41
    assert [change.object_pk for change in entry.changes] == ["1", "2", "3", "4", "5", "7"]
    assert entry.changes[-1].model_key == "models.Author"


async def test_actions_reads_capped_entries_without_the_given_object(db, adapter, count_queries):
    meta = {"inline": {"model": "models.Author", "pk": "7"}}
    marker = ChangeRecord("models.Author", "7", "Leo", "update", {}, {}, {})
    ids = [
        await adapter.history.insert(_action(kind="update", source="panel", meta=meta), [*_bulk(size), marker])
        for size in (2, 300, 25)
    ]
    with count_queries() as counter:
        entries = await adapter.history.actions(ids, per_action=21, skip=("models.Author", "7"))
    assert [entry.action_id for entry in entries] == sorted(ids, reverse=True)
    assert [entry.total for entry in entries] == [25, 300, 2]
    assert [len(entry.changes) for entry in entries] == [21, 21, 2]
    assert all(change.model_key == "models.Book" for entry in entries for change in entry.changes)
    assert counter.count <= 4 and counter.rows <= 3 + 3 + 44 + 5
    assert await adapter.history.actions([], per_action=21) == []


async def test_one_action_can_be_read_for_one_object_only(db, adapter):
    action_id = await adapter.history.insert(_action(), [*_bulk(50), _change(object_pk="7", op="delete")])
    entry = await adapter.history.action(action_id, only=("models.Book", "7"))
    assert [(change.object_pk, change.op) for change in entry.changes] == [("7", "update"), ("7", "delete")]
    assert await adapter.history.action(action_id, only=("models.Book", "nope")) is not None
    assert await adapter.history.change_count(action_id) == 51
    assert await adapter.history.change_count(action_id + 1) == 0
