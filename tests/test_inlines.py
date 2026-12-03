import re
from html.parser import HTMLParser

import httpx
import pytest
from fastapi import FastAPI

import devadmin.history
from devadmin import ConfigError, Inline, ModelAdmin, create_admin
from devadmin.core.site import Site
from tests.app.inline_models import Basket, Category, Detail, Item, Line, Mark, Part, Transfer
from tests.conftest import HISTORY_MODELS, PANEL_MOUNT, _account, _database, _set_session_cookie, post_form

BASKET = "/dev-admin/m/inl.Basket"
ITEM = "/dev-admin/m/inl.Item"


@pytest.fixture
async def inline_db():
    async with _database({"models": ["tests.app.models", HISTORY_MODELS], "inl": ["tests.app.inline_models"]}):
        yield


@pytest.fixture
async def make_inline_client(inline_db, make_config):
    user = await _account("root@b.uz", "pw", True)
    clients = []

    def factory(overrides=None, **config_overrides):
        devadmin.history.bind(None)
        admin = create_admin(make_config(**config_overrides))
        panel = admin.state.devadmin
        for key, admin_class in (overrides or {}).items():
            panel.site.register(key)(admin_class)
        host = FastAPI()
        host.mount(PANEL_MOUNT, admin)
        client = httpx.AsyncClient(
            transport=httpx.ASGITransport(app=host), base_url="http://testserver", follow_redirects=False
        )
        client.devadmin = panel
        client.mount = PANEL_MOUNT
        clients.append(client)
        _set_session_cookie(client, user)
        return client

    try:
        yield factory
    finally:
        for client in clients:
            await client.aclose()
        devadmin.history.bind(None)


@pytest.fixture
def make_inline_site(inline_db, make_config):
    def factory(overrides=None, **config_overrides) -> Site:
        built = Site(make_config(**config_overrides), overrides=overrides)
        built.build()
        return built

    return factory


class _PageForm(HTMLParser):
    def __init__(self) -> None:
        super().__init__(convert_charrefs=True)
        self.fields: dict[str, object] = {}
        self.inside = False
        self.template = 0
        self.textarea: str | None = None
        self.select: str | None = None
        self.first: str | None = None

    def handle_starttag(self, tag, attrs):
        values = dict(attrs)
        if tag == "template":
            self.template += 1
            return
        if tag == "form" and values.get("method") == "post" and "logout" not in (values.get("class") or ""):
            self.inside = True
            return
        if not self.inside or self.template:
            return
        name = values.get("name")
        if tag == "input" and name:
            kind = values.get("type", "text")
            if kind == "checkbox":
                if "checked" in values:
                    self._put(name, values.get("value") or "on")
            elif kind not in ("submit", "button"):
                self._put(name, values.get("value") or "")
        elif tag == "textarea" and name:
            self.textarea = name
            self.fields[name] = ""
        elif tag == "select" and name:
            self.select, self.first = name, None
        elif tag == "option" and self.select is not None:
            value = values.get("value") or ""
            if self.first is None:
                self.first = value
                self.fields.setdefault(self.select, value)
            if "selected" in values:
                self.fields[self.select] = value

    def _put(self, name, value):
        if name not in self.fields:
            self.fields[name] = value
        elif isinstance(self.fields[name], list):
            self.fields[name].append(value)
        else:
            self.fields[name] = [self.fields[name], value]

    def handle_endtag(self, tag):
        if tag == "template":
            self.template -= 1
        elif tag == "form":
            self.inside = False
        elif tag == "textarea" and self.textarea is not None:
            text = self.fields[self.textarea]
            self.fields[self.textarea] = text[1:] if text.startswith("\n") else text
            self.textarea = None
        elif tag == "select":
            self.select = None

    def handle_data(self, data):
        if self.textarea is not None and not self.template:
            self.fields[self.textarea] += data


def page_form(page) -> dict:
    reader = _PageForm()
    reader.feed(page.text)
    reader.fields.pop("_csrf", None)
    return reader.fields


def count_inputs(data: dict) -> int:
    return sum(len(value) if isinstance(value, list) else 1 for value in data.values()) + 1


async def history_of(client, key, pk):
    return await client.devadmin.config.adapter.history.object_history(key, str(pk), 0, 10)


async def recent(client):
    return await client.devadmin.config.adapter.history.recent(0, 50)


class ItemInline(Inline):
    model = "inl.Item"
    fields = ["name", "qty", "done", "comment"]
    extra = 2


class LineInline(Inline):
    model = "inl.Line"


class BasketAdmin(ModelAdmin):
    inlines = [ItemInline]


class TwoInlinesBasketAdmin(ModelAdmin):
    inlines = [ItemInline, LineInline]


async def _basket(name="B", items=()):
    basket = await Basket.create(name=name)
    created = [await Item.create(basket=basket, name=item, qty=index + 1) for index, item in enumerate(items)]
    return basket, created


def _row(data: dict, prefix: str, index: int, **values) -> None:
    data[f"{prefix}-{index}-_row"] = "1"
    for name, value in values.items():
        data[f"{prefix}-{index}-{name}"] = value


def _rows_of(data: dict, prefix: str) -> dict[int, dict[str, object]]:
    rows: dict[int, dict[str, object]] = {}
    for name, value in data.items():
        match = re.fullmatch(rf"{prefix}-(\d+)-(.+)", name)
        if match:
            rows.setdefault(int(match[1]), {})[match[2]] = value
    return rows


def _index_of(data: dict, prefix: str, pk) -> int:
    for index, row in _rows_of(data, prefix).items():
        if row.get("_pk") == str(pk):
            return index
    raise AssertionError(f"no row for {pk}")



def _text(page) -> str:
    from html import unescape

    return " ".join(unescape(re.sub(r"<[^>]+>", " ", page.text)).split())


def _inline(**attrs) -> type[Inline]:
    return type("BadInline", (Inline,), {"model": "inl.Item", **attrs})


def _admin_with(*inlines, **attrs) -> type[ModelAdmin]:
    return type("BasketAdmin", (ModelAdmin,), {"inlines": list(inlines), **attrs})


def _config_error(make_inline_site, overrides, **config) -> str:
    with pytest.raises(ConfigError) as caught:
        make_inline_site(overrides, **config)
    return str(caught.value)


@pytest.mark.parametrize(
    ("attrs", "message"),
    [
        ({"model": None}, "BadInline.model: is required: the key of the model whose rows the inline edits"),
        ({"model": 5}, "BadInline.model: must be a model key such as 'models.OrderItem'"),
        ({"model": "inl.Nope"}, "BadInline.model: unknown model 'inl.Nope'"),
        ({"model": "inl.Mark"}, "BadInline.model: inl.Mark has no foreign key to inl.Basket"),
        (
            {"model": "inl.Transfer"},
            "BadInline.fk_name: inl.Transfer has more than one foreign key to inl.Basket ('source', 'target'); name one",
        ),
        ({"fk_name": "nope"}, "BadInline.fk_name: inl.Item has no field 'nope'"),
        ({"fk_name": 3}, "BadInline.fk_name: must be a field name or None"),
        ({"fk_name": "name"}, "BadInline.fk_name: inl.Item.name is a str field, not a foreign key"),
        ({"model": "inl.Part", "fk_name": "item"}, "BadInline.fk_name: inl.Part.item points at inl.Item, not at inl.Basket"),
        ({"fields": ["nope"]}, "BadInline.fields: inl.Item has no field 'nope'"),
        ({"fields": ["secret_code"]}, "BadInline.fields: 'secret_code' is a sensitive field"),
        ({"fields": ["marks"]}, "BadInline.fields: 'marks' is a many-to-many field, which an inline row cannot edit"),
        ({"fields": ["basket"]}, "BadInline.fields: 'basket' is the foreign key to the parent, which the inline sets itself"),
        ({"fields": ["blob"]}, "BadInline.fields: 'blob' is of a type the panel cannot edit"),
        ({"fields": ["name", "name"]}, "BadInline.fields: 'name' is listed twice"),
        ({"fields": "name"}, "BadInline.fields: must be a list, not a string; write a single entry as ['name']"),
        ({"fields": []}, "BadInline.fields: leaves no field to show"),
        ({"exclude": ["nope"]}, "BadInline.exclude: inl.Item has no field 'nope'"),
        ({"fields": ["name"], "readonly_fields": ["qty"]}, "BadInline.readonly_fields: 'qty' is not in the inline's fields"),
        ({"extra": -1}, "BadInline.extra: must be a whole number of at least 0"),
        ({"extra": "1"}, "BadInline.extra: must be a whole number of at least 0"),
        ({"extra": 4, "max_num": 3}, "BadInline.extra: must be at most max_num (3)"),
        ({"max_num": 0}, "BadInline.max_num: must be a whole number from 1 to 500"),
        ({"max_num": True}, "BadInline.max_num: must be a whole number from 1 to 500"),
        ({"max_num": 501}, "BadInline.max_num: must be a whole number from 1 to 500"),
        (
            {"fields": ["name", "qty", "done", "comment"], "max_num": 200},
            "BadInline.max_num: 200 rows of up to 7 inputs each do not fit in one form (989 inputs);"
            " use at most 141 rows or fewer fields",
        ),
        ({"can_delete": "yes"}, "BadInline.can_delete: must be True or False"),
        ({"ordering": ["nope"]}, "BadInline.ordering: 'nope': inl.Item has no field 'nope'"),
        ({"ordering": ["marks"]}, "BadInline.ordering: 'marks' is a m2m field and cannot be sorted"),
        ({"ordering": ["-secret_code"]}, "BadInline.ordering: 'secret_code' is a sensitive field"),
        ({"label": " "}, "BadInline.label: must be a non-empty string"),
        ({"fieldz": ["name"]}, "BadInline.fieldz: not a supported option (did you mean 'fields'?); prefix helper constants with an underscore"),
        ({"inlines": []}, "BadInline.inlines: inlines cannot be nested"),
    ],
)
def test_each_inline_option_is_checked(make_inline_site, attrs, message):
    errors = _config_error(make_inline_site, {"inl.Basket": _admin_with(_inline(**attrs))})
    assert message in errors.splitlines()


def test_an_inline_of_a_model_outside_the_panel_is_refused(make_inline_site):
    errors = _config_error(make_inline_site, {"inl.Basket": _admin_with(_inline())}, exclude_models=["inl.Item"])
    assert "BadInline.model: inl.Item is not in the panel" in errors.splitlines()


@pytest.mark.parametrize(
    ("value", "message"),
    [
        ("ItemInline", "BasketAdmin.inlines: must be a list, not a string; write a single entry as ['ItemInline']"),
        ([ModelAdmin], "BasketAdmin.inlines: must be a list of Inline subclasses"),
        ([ItemInline()], "BasketAdmin.inlines: must be a list of Inline subclasses"),
    ],
)
def test_inlines_must_be_a_list_of_inline_classes(make_inline_site, value, message):
    admin = type("BasketAdmin", (ModelAdmin,), {"inlines": value})
    assert message in _config_error(make_inline_site, {"inl.Basket": admin}).splitlines()


def test_an_inline_of_the_model_itself_needs_a_real_self_foreign_key(make_inline_site):
    mark_inline = type("BadInline", (Inline,), {"model": "inl.Mark"})
    admin = type("MarkAdmin", (ModelAdmin,), {"inlines": [mark_inline]})
    assert "BadInline.model: inl.Mark has no foreign key to inl.Mark" in _config_error(
        make_inline_site, {"inl.Mark": admin}
    ).splitlines()
    category_inline = type("ChildInline", (Inline,), {"model": "inl.Category"})
    site = make_inline_site({"inl.Category": type("CategoryAdmin", (ModelAdmin,), {"inlines": [category_inline]})})
    assert site.get("inl.Category").inlines[0].fk.name == "parent"


@pytest.mark.parametrize("hook", ["save_model", "delete_model"])
def test_a_child_admin_with_non_transactional_hooks_is_refused(make_inline_site, hook):
    async def method(self, request, *args):
        return None

    child = type("ItemAdmin", (ModelAdmin,), {hook: method})
    errors = _config_error(make_inline_site, {"inl.Basket": _admin_with(_inline()), "inl.Item": child})
    assert (
        f"BadInline.model: ItemAdmin overrides {hook} without transactional = True; an inline writes its rows"
        " in the parent's transaction, so set transactional = True on ItemAdmin"
    ) in errors.splitlines()
    transactional = type("ItemAdmin", (ModelAdmin,), {hook: method, "transactional": True})
    make_inline_site({"inl.Basket": _admin_with(_inline()), "inl.Item": transactional})
    make_inline_site({"inl.Basket": _admin_with(_inline()), "inl.Item": child}, read_only_models=["inl.Item"])


def test_a_parent_with_a_non_transactional_save_model_is_refused(make_inline_site):
    async def save_model(self, request, obj, data, is_new):
        return obj

    errors = _config_error(make_inline_site, {"inl.Basket": _admin_with(_inline(), save_model=save_model)})
    assert (
        "BasketAdmin.inlines: BasketAdmin overrides save_model without transactional = True;"
        " a form with inlines saves the object and its rows in one transaction, so set transactional = True"
    ) in errors.splitlines()
    make_inline_site({"inl.Basket": _admin_with(_inline(), save_model=save_model, transactional=True)})


def test_the_same_child_through_the_same_key_twice_is_refused(make_inline_site):
    other = type("OtherInline", (Inline,), {"model": "inl.Item"})
    errors = _config_error(make_inline_site, {"inl.Basket": _admin_with(_inline(), other)})
    assert (
        "BasketAdmin.inlines: BadInline and OtherInline both edit inl.Item through 'basket'"
    ) in errors.splitlines()


def test_an_inline_class_shared_by_two_admins_names_the_parent_in_its_errors(make_inline_site):
    shared = type("SharedInline", (Inline,), {"model": "inl.Transfer", "fk_name": "nope"})
    errors = _config_error(
        make_inline_site,
        {"inl.Basket": _admin_with(shared), "inl.Mark": type("MarkAdmin", (ModelAdmin,), {"inlines": [shared]})},
    ).splitlines()
    assert "SharedInline.fk_name: [inl.Basket] inl.Transfer has no field 'nope'" in errors
    assert "SharedInline.fk_name: [inl.Mark] inl.Transfer has no field 'nope'" in errors


def test_defaults_and_resolved_options(make_inline_site):
    detail = type("DetailInline", (Inline,), {"model": "inl.Detail"})
    site = make_inline_site({"inl.Basket": _admin_with(_inline(readonly_fields=["qty"]), LineInline, detail)})
    items, lines, details = site.get("inl.Basket").inlines
    assert items.fields == ["id", "name", "qty", "done", "comment"]
    assert items.readonly == {"qty"} and items.label == "Items" and items.extra == 1 and items.max_num == 50
    assert [order.path for order in items.ordering] == ["id"]
    assert lines.fields == ["code", "label"] and lines.prefix == "_inline1"
    assert details.max_num == 1 and details.extra == 1
    labelled = make_inline_site({"inl.Basket": _admin_with(_inline(label=" Goods ", ordering=["-name"]))})
    bound = labelled.get("inl.Basket").inlines[0]
    assert bound.label == "Goods" and [(o.path, o.descending) for o in bound.ordering] == [("name", True), ("id", False)]


def test_the_child_admin_readonly_fields_apply_in_the_inline(make_inline_site):
    child = type("ItemAdmin", (ModelAdmin,), {"readonly_fields": ["done"]})
    site = make_inline_site({"inl.Basket": _admin_with(_inline(fields=["name", "done"])), "inl.Item": child})
    assert site.get("inl.Basket").inlines[0].readonly == {"done"}


P = "_inline0"


async def test_the_change_form_shows_each_row_and_the_extra_blank_rows(make_inline_client):
    client = make_inline_client({"inl.Basket": BasketAdmin})
    basket, (apple, pear) = await _basket("B", ["apple", "pear"])
    other, _ = await _basket("Other", ["plum"])
    page = await client.get(f"{BASKET}/{basket.id}/")
    assert page.status_code == 200
    data = page_form(page)
    rows = _rows_of(data, P)
    assert data[f"{P}-total"] == "4" and len(rows) == 4
    assert rows[_index_of(data, P, apple.id)] == {"_pk": str(apple.id), "_row": "1", "name": "apple", "qty": "1", "comment": ""}
    assert rows[_index_of(data, P, pear.id)]["name"] == "pear"
    assert rows[2] == {"_row": "1", "name": "", "qty": "1", "comment": ""} and rows[3] == rows[2]
    assert "plum" not in page.text and f"{P}-0-basket" not in page.text
    assert f'href="/dev-admin/m/inl.Item/{apple.id}/"' in page.text
    assert f'name="{P}-0-_delete"' in page.text and f'name="{P}-2-_delete"' not in page.text
    assert "<template data-inline-template>" in page.text and f'name="{P}-__index__-name"' in page.text
    assert 'data-inline-add data-room="46" hidden>Add another item</button>' in page.text
    assert "style=" not in page.text and "<script>" not in page.text
    assert 'required' not in re.search(r'name="_inline0-2-qty"[^>]*>', page.text)[0]


async def test_the_add_form_offers_only_blank_rows(make_inline_client):
    client = make_inline_client({"inl.Basket": BasketAdmin})
    page = await client.get(f"{BASKET}/add")
    data = page_form(page)
    assert data[f"{P}-total"] == "2" and set(_rows_of(data, P)) == {0, 1}
    assert f"{P}-0-_pk" not in data


async def test_a_wholly_untouched_form_writes_and_records_nothing(make_inline_client):
    client = make_inline_client({"inl.Basket": BasketAdmin})
    basket, items = await _basket("B", ["apple", "pear"])
    page = await client.get(f"{BASKET}/{basket.id}/")
    response = await post_form(client, f"{BASKET}/{basket.id}/", page_form(page))
    assert response.status_code == 303
    assert await recent(client) == []
    assert sorted(item.name for item in await Item.filter(basket=basket)) == ["apple", "pear"]


async def test_untouched_rows_and_blank_rows_are_left_alone_when_the_parent_changes(make_inline_client):
    client = make_inline_client({"inl.Basket": BasketAdmin})
    basket, items = await _basket("B", ["apple"])
    data = page_form(await client.get(f"{BASKET}/{basket.id}/"))
    data["name"] = "Renamed"
    _row(data, P, 1, qty=" 1 ")
    response = await post_form(client, f"{BASKET}/{basket.id}/", data)
    assert response.status_code == 303
    (entry,) = await recent(client)
    assert [(change.model_key, change.op) for change in entry.changes] == [("inl.Basket", "update")]
    assert "inline" not in entry.meta
    assert await Item.filter(basket=basket).count() == 1


async def test_a_row_change_a_new_row_and_a_delete_save_in_one_action(make_inline_client):
    client = make_inline_client({"inl.Basket": BasketAdmin})
    basket, (apple, pear) = await _basket("B", ["apple", "pear"])
    data = page_form(await client.get(f"{BASKET}/{basket.id}/"))
    _row(data, P, _index_of(data, P, apple.id), name="green apple", done="on")
    _row(data, P, _index_of(data, P, pear.id), _delete="1")
    _row(data, P, 2, name="kiwi", qty="5")
    response = await post_form(client, f"{BASKET}/{basket.id}/", data)
    assert response.status_code == 303
    assert response.headers["location"] == f"{BASKET}/"
    names = {item.name: item for item in await Item.filter(basket=basket)}
    assert set(names) == {"green apple", "kiwi"} and names["green apple"].done and names["kiwi"].qty == 5
    (entry,) = await recent(client)
    assert entry.kind == "update" and entry.source == "panel" and entry.summary == ""
    assert entry.meta == {"inline": {"model": "inl.Basket", "pk": str(basket.id)}}
    ops = sorted((change.object_repr, change.op, bool(change.changes)) for change in entry.changes)
    assert ops == [("B", "update", False), ("green apple", "update", True), ("kiwi", "create", True), ("pear", "delete", False)]
    update = next(change for change in entry.changes if change.op == "update" and change.changes)
    assert update.changes == {"name": {"old": "apple", "new": "green apple"}, "done": {"old": False, "new": True}}
    create = next(change for change in entry.changes if change.op == "create")
    assert create.changes["basket"]["new"]["pk"] == basket.id
    flash = (await client.get(f"{BASKET}/")).text
    assert 'Basket &#34;B&#34;: 1 item added, 1 item changed and 1 item deleted.' in flash


async def test_parent_fields_links_and_rows_save_together(make_inline_client):
    client = make_inline_client({"inl.Basket": BasketAdmin})
    basket, (apple,) = await _basket("B", ["apple"])
    red = await Mark.create(name="red")
    data = page_form(await client.get(f"{BASKET}/{basket.id}/"))
    data["note"] = "noted"
    data["marks"] = ["", str(red.id)]
    _row(data, P, 0, qty="7")
    _row(data, P, 1, name="kiwi")
    response = await post_form(client, f"{BASKET}/{basket.id}/", data)
    assert response.status_code == 303
    assert (await Basket.get(id=basket.id)).note == "noted"
    assert [mark.name for mark in await basket.marks.all()] == ["red"]
    (entry,) = await recent(client)
    by_model = {(change.model_key, change.op): change for change in entry.changes}
    assert set(by_model) == {("inl.Basket", "update"), ("inl.Item", "update"), ("inl.Item", "create")}
    parent = by_model[("inl.Basket", "update")]
    assert parent.changes["note"] == {"old": "", "new": "noted"}
    assert [item["pk"] for item in parent.changes["marks"]["new"]] == [red.id]
    assert entry.changes[0].model_key == "inl.Basket"
    message = (await client.get(f"{BASKET}/")).text
    assert 'Basket &#34;B&#34; was changed: 1 item added and 1 item changed.' in message


async def test_the_add_form_creates_the_parent_and_its_rows_in_one_action(make_inline_client):
    client = make_inline_client({"inl.Basket": BasketAdmin})
    data = page_form(await client.get(f"{BASKET}/add"))
    data["name"] = "New"
    _row(data, P, 0, name="apple")
    _row(data, P, 1, name="pear", qty="3")
    response = await post_form(client, f"{BASKET}/add", data)
    assert response.status_code == 303
    basket = await Basket.get(name="New")
    assert sorted(item.name for item in await Item.filter(basket=basket)) == ["apple", "pear"]
    (entry,) = await recent(client)
    assert entry.kind == "create" and entry.meta == {"inline": {"model": "inl.Basket", "pk": str(basket.id)}}
    assert [change.op for change in entry.changes] == ["create", "create", "create"]
    assert entry.changes[0].model_key == "inl.Basket"


async def test_a_parent_untouched_with_changed_rows_records_only_the_rows(make_inline_client):
    client = make_inline_client({"inl.Basket": BasketAdmin})
    basket, (apple,) = await _basket("B", ["apple"])
    data = page_form(await client.get(f"{BASKET}/{basket.id}/"))
    _row(data, P, 0, comment="ripe")
    assert (await post_form(client, f"{BASKET}/{basket.id}/", data)).status_code == 303
    (entry,) = await recent(client)
    assert [(change.model_key, change.op) for change in entry.changes] == [("inl.Item", "update"), ("inl.Basket", "update")]
    assert entry.changes[1].changes == {} and entry.changes[1].snapshot == {}
    (parent,) = await history_of(client, "inl.Basket", basket.id)
    assert parent.action_id == entry.action_id
    child = await client.get(f"{ITEM}/{apple.id}/history")
    assert "ripe" in child.text and "Revert" in child.text


async def test_an_error_in_one_row_writes_nothing_and_shows_every_row_as_submitted(make_inline_client):
    client = make_inline_client({"inl.Basket": BasketAdmin})
    basket, (apple, pear) = await _basket("B", ["apple", "pear"])
    data = page_form(await client.get(f"{BASKET}/{basket.id}/"))
    data["name"] = "Renamed"
    _row(data, P, _index_of(data, P, apple.id), qty="abc")
    _row(data, P, _index_of(data, P, pear.id), name="yellow pear", _delete="1")
    _row(data, P, 2, name="kiwi")
    _row(data, P, 3, name="", qty="9")
    response = await post_form(client, f"{BASKET}/{basket.id}/", data)
    assert response.status_code == 400
    assert "Please correct the errors below." in response.text and "Enter a whole number." in response.text
    shown = page_form(response)
    assert shown["name"] == "Renamed"
    rows = _rows_of(shown, P)
    first, second = _index_of(shown, P, apple.id), _index_of(shown, P, pear.id)
    assert rows[first]["qty"] == "abc" and rows[second]["_delete"] == "1" and rows[second]["name"] == "yellow pear"
    assert rows[2]["name"] == "kiwi" and rows[3]["qty"] == "9" and shown[f"{P}-total"] == "4"
    assert re.search(rf'<tr class="inline-row has-error">\s*<td><div class="field field-text">\s*<label for="field-_inline0-{first}-name"', response.text)
    assert await recent(client) == []
    assert (await Basket.get(id=basket.id)).name == "B"
    assert sorted(item.name for item in await Item.filter(basket=basket)) == ["apple", "pear"]


async def test_a_required_field_left_empty_in_a_touched_new_row_is_an_error(make_inline_client):
    client = make_inline_client({"inl.Basket": TwoInlinesBasketAdmin})
    basket, _ = await _basket("B")
    data = page_form(await client.get(f"{BASKET}/{basket.id}/"))
    _row(data, "_inline1", 0, label="first")
    response = await post_form(client, f"{BASKET}/{basket.id}/", data)
    assert response.status_code == 400 and "This field is required." in response.text
    assert page_form(response)["_inline1-0-label"] == "first"
    assert await Line.all().count() == 0


def _basket_admin(**attrs) -> type[ModelAdmin]:
    inline = type("ItemInline", (Inline,), {"model": "inl.Item", "fields": ["name", "qty", "done", "comment"], **attrs})
    return type("BasketAdmin", (ModelAdmin,), {"inlines": [inline]})


async def test_extra_and_max_num_bound_the_blank_rows_and_a_forged_post(make_inline_client):
    client = make_inline_client({"inl.Basket": _basket_admin(extra=3, max_num=3)})
    basket, (apple, pear) = await _basket("B", ["apple", "pear"])
    page = await client.get(f"{BASKET}/{basket.id}/")
    data = page_form(page)
    assert data[f"{P}-total"] == "3" and 'data-room="0"' in page.text
    forged = {name: value for name, value in data.items() if not name.startswith(f"{P}-")}
    forged[f"{P}-total"] = "3"
    _row(forged, P, 0, _pk=str(apple.id), name="apple", qty="1")
    _row(forged, P, 1, name="kiwi")
    _row(forged, P, 2, name="plum")
    response = await post_form(client, f"{BASKET}/{basket.id}/", forged)
    assert response.status_code == 400
    assert "At most 3 items can be here; this form adds 2 to 2, so nothing was saved." in _text(response)
    _row(data, P, 2, name="kiwi")
    _row(data, P, 3, name="plum")
    data[f"{P}-total"] = "4"
    response = await post_form(client, f"{BASKET}/{basket.id}/", data)
    assert response.status_code == 400 and "The rows of this section could not be read" in response.text
    assert await Item.filter(basket=basket).count() == 2 and await recent(client) == []
    data[f"{P}-total"] = "3"
    assert (await post_form(client, f"{BASKET}/{basket.id}/", data)).status_code == 303
    assert await Item.filter(basket=basket).count() == 3


async def test_a_parent_with_more_rows_than_max_num_shows_them_read_only(make_inline_client):
    item_admin = type("ItemAdmin", (ModelAdmin,), {"list_filter": ["basket"]})
    client = make_inline_client({"inl.Basket": _basket_admin(max_num=2), "inl.Item": item_admin})
    basket, (apple, pear, plum) = await _basket("B", ["apple", "pear", "plum"])
    page = await client.get(f"{BASKET}/{basket.id}/")
    data = page_form(page)
    assert not _rows_of(data, P) and f"{P}-total" not in data
    text = _text(page)
    assert "There are more than 2 items, so the first 2 are shown and none can be changed here." in text
    assert f'href="/dev-admin/m/inl.Item/?basket={basket.id}"' in page.text
    assert sum(name in text for name in ("apple", "pear", "plum")) == 2
    forged = {**data, f"{P}-total": "1", f"{P}-0-_pk": str(apple.id), f"{P}-0-name": "x", f"{P}-0-_delete": "1"}
    response = await post_form(client, f"{BASKET}/{basket.id}/", forged)
    assert response.status_code == 400 and "These rows can no longer be edited here, so nothing was saved." in response.text
    assert await Item.filter(basket=basket).count() == 3
    plain = make_inline_client({"inl.Basket": _basket_admin(max_num=2)})
    assert 'href="/dev-admin/m/inl.Item/"' in (await plain.get(f"{BASKET}/{basket.id}/")).text


async def test_can_delete_false_offers_no_delete_box_and_ignores_a_forged_one(make_inline_client):
    client = make_inline_client({"inl.Basket": _basket_admin(can_delete=False)})
    basket, (apple,) = await _basket("B", ["apple"])
    page = await client.get(f"{BASKET}/{basket.id}/")
    assert "_delete" not in page.text and 'class="inline-delete"' not in page.text
    data = {**page_form(page), f"{P}-0-_delete": "1"}
    response = await post_form(client, f"{BASKET}/{basket.id}/", data)
    assert response.status_code == 303 and await Item.exists(id=apple.id)
    assert await recent(client) == []


async def test_readonly_exclude_and_sensitive_fields_are_never_written(make_inline_client):
    client = make_inline_client({"inl.Basket": _basket_admin(fields=None, exclude=["comment"], readonly_fields=["qty"])})
    basket, (apple,) = await _basket("B", ["apple"])
    await Item.filter(id=apple.id).update(secret_code="s3", comment="kept")
    page = await client.get(f"{BASKET}/{basket.id}/")
    data = page_form(page)
    row = _rows_of(data, P)[0]
    assert set(row) == {"_pk", "_row", "name"} and f'name="{P}-0-done"' in page.text
    assert f'name="{P}-0-qty"' not in page.text and f'name="{P}-0-id"' not in page.text
    assert "s3" not in page.text and "Secret code" not in page.text and "Comment" not in page.text
    assert "<th scope=\"col\">Qty</th>" in page.text and "<th scope=\"col\">Id</th>" in page.text
    forged = {**data, f"{P}-0-qty": "9", f"{P}-0-secret_code": "x", f"{P}-0-comment": "y", f"{P}-0-name": "apple"}
    _row(forged, P, 1, name="kiwi", qty="5", secret_code="z", comment="c")
    assert (await post_form(client, f"{BASKET}/{basket.id}/", forged)).status_code == 303
    apple = await Item.get(id=apple.id)
    assert (apple.qty, apple.secret_code, apple.comment) == (1, "s3", "kept")
    kiwi = await Item.get(name="kiwi")
    assert (kiwi.qty, kiwi.secret_code, kiwi.comment) == (1, None, None)


async def test_the_parent_foreign_key_is_never_taken_from_the_request(make_inline_client):
    client = make_inline_client({"inl.Basket": BasketAdmin})
    basket, (apple,) = await _basket("B", ["apple"])
    other, _ = await _basket("Other")
    data = page_form(await client.get(f"{BASKET}/{basket.id}/"))
    _row(data, P, 0, name="moved?", basket=str(other.id), basket_id=str(other.id))
    _row(data, P, 1, name="kiwi", basket=str(other.id))
    data["basket"] = str(other.id)
    assert (await post_form(client, f"{BASKET}/{basket.id}/", data)).status_code == 303
    assert sorted(item.name for item in await Item.filter(basket_id=basket.id)) == ["kiwi", "moved?"]
    assert await Item.filter(basket_id=other.id).count() == 0


async def test_a_forged_key_of_another_parents_row_is_refused(make_inline_client):
    client = make_inline_client({"inl.Basket": BasketAdmin})
    basket, (apple,) = await _basket("B", ["apple"])
    other, (plum,) = await _basket("Other", ["plum"])
    data = page_form(await client.get(f"{BASKET}/{basket.id}/"))
    data["name"] = "Renamed"
    _row(data, P, 1, _pk=str(plum.id), name="stolen", _delete="1")
    response = await post_form(client, f"{BASKET}/{basket.id}/", data)
    assert response.status_code == 400
    assert f"The item #{plum.id} no longer belongs here: it was deleted or moved" in response.text
    assert (await Item.get(id=plum.id)).name == "plum" and (await Basket.get(id=basket.id)).name == "B"
    _row(data, P, 1, _pk=str(apple.id))
    response = await post_form(client, f"{BASKET}/{basket.id}/", data)
    assert response.status_code == 400 and "A row was sent twice, so nothing was saved." in response.text


async def test_a_row_deleted_or_moved_meanwhile_is_a_row_error_and_nothing_is_written(make_inline_client):
    client = make_inline_client({"inl.Basket": BasketAdmin})
    basket, (apple, pear) = await _basket("B", ["apple", "pear"])
    other, _ = await _basket("Other")
    data = page_form(await client.get(f"{BASKET}/{basket.id}/"))
    data["name"] = "Renamed"
    _row(data, P, _index_of(data, P, apple.id), name="green")
    await Item.filter(id=pear.id).delete()
    response = await post_form(client, f"{BASKET}/{basket.id}/", data)
    assert response.status_code == 400 and f"The item #{pear.id} no longer belongs here" in response.text
    await Item.create(id=pear.id, basket=other, name="pear")
    response = await post_form(client, f"{BASKET}/{basket.id}/", data)
    assert response.status_code == 400 and f"The item #{pear.id} no longer belongs here" in response.text
    assert (await Item.get(id=apple.id)).name == "apple" and (await Basket.get(id=basket.id)).name == "B"
    assert await recent(client) == []


class HiddenItemAdmin(ModelAdmin):
    def has_view_permission(self, request, obj=None):
        return False


async def test_without_view_permission_on_the_child_the_inline_is_absent_and_ignored(make_inline_client):
    client = make_inline_client({"inl.Basket": BasketAdmin, "inl.Item": HiddenItemAdmin})
    basket, (apple,) = await _basket("B", ["apple"])
    page = await client.get(f"{BASKET}/{basket.id}/")
    assert "apple" not in page.text and "inline-group" not in page.text and "Items" not in _text(page).split("Transfers")[1]
    data = {**page_form(page), f"{P}-total": "2", f"{P}-0-_pk": str(apple.id), f"{P}-0-_delete": "1"}
    _row(data, P, 1, name="kiwi")
    assert (await post_form(client, f"{BASKET}/{basket.id}/", data)).status_code == 303
    assert await Item.exists(id=apple.id) and not await Item.exists(name="kiwi")


class NoAddItemAdmin(ModelAdmin):
    def has_add_permission(self, request):
        return False


async def test_without_add_permission_no_blank_rows_are_offered_or_read(make_inline_client):
    client = make_inline_client({"inl.Basket": BasketAdmin, "inl.Item": NoAddItemAdmin})
    basket, (apple,) = await _basket("B", ["apple"])
    page = await client.get(f"{BASKET}/{basket.id}/")
    data = page_form(page)
    assert set(_rows_of(data, P)) == {0} and "<template" not in page.text and "Add another" not in page.text
    _row(data, P, 1, name="kiwi")
    data[f"{P}-total"] = "2"
    assert (await post_form(client, f"{BASKET}/{basket.id}/", data)).status_code == 303
    assert not await Item.exists(name="kiwi")
    add_page = await client.get(f"{BASKET}/add")
    assert f"{P}-total" not in page_form(add_page)


class RowRulesItemAdmin(ModelAdmin):
    def has_change_permission(self, request, obj=None):
        return obj is None or obj.name != "locked"

    def has_delete_permission(self, request, obj=None):
        return obj is None or obj.name != "kept"


async def test_row_level_change_and_delete_permissions_of_the_child_apply(make_inline_client):
    client = make_inline_client({"inl.Basket": BasketAdmin, "inl.Item": RowRulesItemAdmin})
    basket, (locked, kept) = await _basket("B", ["locked", "kept"])
    page = await client.get(f"{BASKET}/{basket.id}/")
    data = page_form(page)
    first, second = _index_of(data, P, locked.id), _index_of(data, P, kept.id)
    assert f'name="{P}-{first}-name"' not in page.text and f'name="{P}-{first}-_delete"' in page.text
    assert f'name="{P}-{second}-name"' in page.text and f'name="{P}-{second}-_delete"' not in page.text
    _row(data, P, first, name="changed", qty="9")
    _row(data, P, second, _delete="1", name="renamed")
    assert (await post_form(client, f"{BASKET}/{basket.id}/", data)).status_code == 303
    assert (await Item.get(id=locked.id)).name == "locked"
    assert (await Item.get(id=kept.id)).name == "renamed"
    _row(data, P, first, _delete="1")
    _row(data, P, second, name="renamed")
    data.pop(f"{P}-{second}-_delete")
    assert (await post_form(client, f"{BASKET}/{basket.id}/", data)).status_code == 303
    assert not await Item.exists(id=locked.id)


class NoChangeItemAdmin(ModelAdmin):
    def has_change_permission(self, request, obj=None):
        return False


async def test_without_change_permission_rows_are_read_only_but_may_still_be_deleted(make_inline_client):
    client = make_inline_client({"inl.Basket": BasketAdmin, "inl.Item": NoChangeItemAdmin})
    basket, (apple,) = await _basket("B", ["apple"])
    page = await client.get(f"{BASKET}/{basket.id}/")
    assert f'name="{P}-0-name"' not in page.text and f'name="{P}-0-_delete"' in page.text
    data = {**page_form(page), f"{P}-0-name": "x"}
    assert (await post_form(client, f"{BASKET}/{basket.id}/", data)).status_code == 303
    assert (await Item.get(id=apple.id)).name == "apple"


async def test_a_read_only_child_model_shows_its_rows_without_inputs(make_inline_client):
    client = make_inline_client({"inl.Basket": BasketAdmin}, read_only_models=["inl.Item"])
    basket, (apple,) = await _basket("B", ["apple"])
    page = await client.get(f"{BASKET}/{basket.id}/")
    data = page_form(page)
    assert not _rows_of(data, P) and f"{P}-total" not in data and "apple" in page.text
    assert f'href="/dev-admin/m/inl.Item/{apple.id}/"' in page.text
    forged = {**data, f"{P}-total": "1", f"{P}-0-_pk": str(apple.id), f"{P}-0-_delete": "1"}
    response = await post_form(client, f"{BASKET}/{basket.id}/", forged)
    assert response.status_code == 400 and await Item.exists(id=apple.id)


async def test_a_parent_the_user_may_only_view_shows_the_rows_read_only(make_inline_client):
    viewer = type("BasketAdmin", (BasketAdmin,), {"has_change_permission": lambda self, request, obj=None: False})
    client = make_inline_client({"inl.Basket": viewer})
    basket, (apple,) = await _basket("B", ["apple"])
    page = await client.get(f"{BASKET}/{basket.id}/")
    assert "apple" in page.text and f'name="{P}-' not in page.text and "<template" not in page.text
    assert (await post_form(client, f"{BASKET}/{basket.id}/", {f"{P}-total": "0"})).status_code == 403


class ScopedItemAdmin(ModelAdmin):
    def get_queryset_filters(self, request):
        from devadmin.adapters.base import Filter

        return [Filter("done", "eq", False)]


async def test_the_child_row_scope_hides_rows_and_refuses_their_keys(make_inline_client):
    client = make_inline_client({"inl.Basket": _basket_admin(max_num=2), "inl.Item": ScopedItemAdmin})
    basket, (apple, hidden) = await _basket("B", ["apple", "outside"])
    await Item.filter(id=hidden.id).update(done=True)
    page = await client.get(f"{BASKET}/{basket.id}/")
    data = page_form(page)
    assert "outside" not in page.text and str(hidden.id) not in page.text and set(_rows_of(data, P)) == {0, 1}
    assert "more than" not in page.text
    _row(data, P, 1, _pk=str(hidden.id), name="touched", _delete="1")
    response = await post_form(client, f"{BASKET}/{basket.id}/", data)
    assert response.status_code == 400 and f"#{hidden.id} no longer belongs here" in response.text
    assert (await Item.get(id=hidden.id)).name == "outside"


class ObjectHiddenItemAdmin(ModelAdmin):
    def has_view_permission(self, request, obj=None):
        return obj is None or obj.name != "secret"

    def has_change_permission(self, request, obj=None):
        return obj is None or obj.name != "secret"


async def test_rows_the_user_may_not_open_are_not_shown_and_cannot_be_touched(make_inline_client):
    client = make_inline_client({"inl.Basket": BasketAdmin, "inl.Item": ObjectHiddenItemAdmin})
    basket, (apple, secret) = await _basket("B", ["apple", "secret"])
    page = await client.get(f"{BASKET}/{basket.id}/")
    assert "1 item you may not open is not shown." in _text(page)
    assert str(secret.id) not in page.text
    data = page_form(page)
    _row(data, P, 3, _pk=str(secret.id), _delete="1")
    data[f"{P}-total"] = "4"
    assert (await post_form(client, f"{BASKET}/{basket.id}/", data)).status_code == 400
    assert await Item.exists(id=secret.id)


async def test_deleting_a_row_that_other_rows_depend_on_is_refused_with_a_link(make_inline_client):
    client = make_inline_client({"inl.Basket": BasketAdmin})
    basket, (apple, pear) = await _basket("B", ["apple", "pear"])
    await Part.create(item=apple, name="stem")
    data = page_form(await client.get(f"{BASKET}/{basket.id}/"))
    data["name"] = "Renamed"
    _row(data, P, _index_of(data, P, pear.id), _delete="1")
    _row(data, P, _index_of(data, P, apple.id), _delete="1")
    response = await post_form(client, f"{BASKET}/{basket.id}/", data)
    assert response.status_code == 400
    assert "Deleting this row would also delete, empty or be blocked by other rows" in response.text
    assert "Please correct the errors below." in response.text
    assert f'href="/dev-admin/m/inl.Item/{apple.id}/delete">Open its delete page</a>' in response.text
    assert await Item.filter(basket=basket).count() == 2 and await Part.all().count() == 1
    assert (await Basket.get(id=basket.id)).name == "B" and await recent(client) == []


async def test_an_inline_delete_records_the_links_and_restores_from_the_child_history(make_inline_client):
    client = make_inline_client({"inl.Basket": BasketAdmin})
    basket, (apple, pear) = await _basket("B", ["apple", "pear"])
    red = await Mark.create(name="red")
    await apple.marks.add(red)
    data = page_form(await client.get(f"{BASKET}/{basket.id}/"))
    _row(data, P, _index_of(data, P, apple.id), _delete="1")
    _row(data, P, _index_of(data, P, pear.id), _delete="1")
    assert (await post_form(client, f"{BASKET}/{basket.id}/", data)).status_code == 303
    (entry,) = await recent(client)
    deleted = next(change for change in entry.changes if change.object_pk == str(apple.id))
    assert deleted.op == "delete" and [item["pk"] for item in deleted.snapshot["marks"]] == [red.id]
    history = await client.get(f"{ITEM}/{apple.id}/history")
    restore = f"{ITEM}/{apple.id}/history/{entry.action_id}/restore"
    assert "This object no longer exists." in history.text and f'href="{restore}"' in history.text
    page = await client.get(restore)
    text = _text(page)
    assert "Deleted by the same action, independently of it" in text and "_related" not in page.text
    assert 'name="_others" value="1">' in page.text and "Removed with it" not in text
    response = await post_form(client, restore, {})
    assert response.status_code == 303
    restored = await Item.get(id=apple.id)
    assert restored.basket_id == basket.id and [mark.name for mark in await restored.marks.all()] == ["red"]
    assert not await Item.exists(id=pear.id)
    recent_page = await client.get("/dev-admin/history")
    assert f"/dev-admin/m/inl.Item/{pear.id}/history/{entry.action_id}/restore" in recent_page.text


async def test_restore_never_treats_an_edit_of_the_same_save_as_a_cleared_reference(make_inline_client):
    child_inline = type("ChildInline", (Inline,), {"model": "inl.Category", "fields": ["name"]})
    client = make_inline_client({"inl.Category": type("CategoryAdmin", (ModelAdmin,), {"inlines": [child_inline]})})
    root = await Category.create(name="root")
    leaf = await Category.create(name="leaf", parent=root)
    page = await client.get(f"/dev-admin/m/inl.Category/{root.id}/")
    data = page_form(page)
    assert _rows_of(data, P)[0]["_pk"] == str(leaf.id) and "root" not in str(_rows_of(data, P))
    _row(data, P, 0, _delete="1")
    _row(data, P, 1, name="sprout")
    assert (await post_form(client, f"/dev-admin/m/inl.Category/{root.id}/", data)).status_code == 303
    sprout = await Category.get(name="sprout")
    assert sprout.parent_id == root.id and not await Category.exists(id=leaf.id)
    (entry,) = await recent(client)
    page = await client.get(f"/dev-admin/m/inl.Category/{leaf.id}/history/{entry.action_id}/restore")
    text = _text(page)
    assert "Removed with it" not in text and "put back" not in text
    assert "That action also made 1 other change, which a restore does not touch." in text


async def test_a_child_update_made_through_an_inline_can_be_reverted_from_its_history(make_inline_client):
    client = make_inline_client({"inl.Basket": BasketAdmin})
    basket, (apple, pear) = await _basket("B", ["apple", "pear"])
    data = page_form(await client.get(f"{BASKET}/{basket.id}/"))
    data["name"] = "Renamed"
    _row(data, P, _index_of(data, P, apple.id), name="green")
    _row(data, P, _index_of(data, P, pear.id), name="yellow")
    assert (await post_form(client, f"{BASKET}/{basket.id}/", data)).status_code == 303
    (entry,) = await recent(client)
    revert = f"{ITEM}/{apple.id}/history/{entry.action_id}/revert"
    history = await client.get(f"{ITEM}/{apple.id}/history")
    assert f'href="{revert}"' in history.text and "This object was changed by this action." not in history.text
    assert (await post_form(client, revert, {})).status_code == 303
    assert (await Item.get(id=apple.id)).name == "apple" and (await Item.get(id=pear.id)).name == "yellow"
    assert (await Basket.get(id=basket.id)).name == "Renamed"
    parent_revert = f"{BASKET}/{basket.id}/history/{entry.action_id}/revert"
    assert f'href="{parent_revert}"' in (await client.get(f"{BASKET}/{basket.id}/history")).text


_CALLS: list[tuple] = []


class HookedItemAdmin(ModelAdmin):
    transactional = True

    async def save_model(self, request, obj, data, is_new):
        _CALLS.append(("save", is_new, sorted(data)))
        if is_new:
            return await Item.create(**{("basket_id" if name == "basket" else name): value for name, value in data.items()})
        await Item.filter(id=obj.id).update(**data)
        return obj

    async def delete_model(self, request, obj):
        _CALLS.append(("delete", obj.name))
        await Item.filter(id=obj.id).update(name=f"{obj.name} (deleted)", done=True)


class HookedBasketAdmin(BasketAdmin):
    transactional = True

    async def save_model(self, request, obj, data, is_new):
        _CALLS.append(("basket", is_new, sorted(data)))
        if is_new:
            return await Basket.create(**data)
        await Basket.filter(id=obj.id).update(**data)
        return obj


async def test_the_child_and_parent_hooks_are_called_in_one_transaction(make_inline_client):
    _CALLS.clear()
    client = make_inline_client({"inl.Basket": HookedBasketAdmin, "inl.Item": HookedItemAdmin})
    basket, (apple, pear) = await _basket("B", ["apple", "pear"])
    data = page_form(await client.get(f"{BASKET}/{basket.id}/"))
    data["name"] = "Renamed"
    _row(data, P, _index_of(data, P, apple.id), qty="4")
    _row(data, P, _index_of(data, P, pear.id), _delete="1")
    _row(data, P, 2, name="kiwi")
    assert (await post_form(client, f"{BASKET}/{basket.id}/", data)).status_code == 303
    assert _CALLS == [
        ("basket", False, ["name"]),
        ("delete", "pear"),
        ("save", False, ["qty"]),
        ("save", True, ["basket", "comment", "done", "name", "qty"]),
    ]
    assert (await Item.get(id=pear.id)).name == "pear (deleted)"
    (entry,) = await recent(client)
    ops = sorted((change.model_key, change.object_repr, change.op) for change in entry.changes)
    assert ops == [
        ("inl.Basket", "Renamed", "update"),
        ("inl.Item", "apple", "update"),
        ("inl.Item", "kiwi", "create"),
        ("inl.Item", "pear (deleted)", "update"),
    ]


class FailingItemAdmin(HookedItemAdmin):
    async def save_model(self, request, obj, data, is_new):
        if is_new:
            raise RuntimeError("no kiwis today")
        return await super().save_model(request, obj, data, is_new)


async def test_a_failing_child_hook_rolls_back_the_parent_and_every_row(make_inline_client):
    client = make_inline_client({"inl.Basket": BasketAdmin, "inl.Item": FailingItemAdmin})
    basket, (apple,) = await _basket("B", ["apple"])
    data = page_form(await client.get(f"{BASKET}/{basket.id}/"))
    data["name"] = "Renamed"
    _row(data, P, 0, qty="4")
    _row(data, P, 1, name="kiwi")
    response = await post_form(client, f"{BASKET}/{basket.id}/", data)
    assert response.status_code == 400 and "Saving failed: no kiwis today" in response.text
    assert page_form(response)[f"{P}-1-name"] == "kiwi"
    assert (await Basket.get(id=basket.id)).name == "B" and (await Item.get(id=apple.id)).qty == 1
    assert await recent(client) == []


async def test_a_database_rejection_in_a_row_is_shown_on_that_row(make_inline_client):
    client = make_inline_client({"inl.Basket": TwoInlinesBasketAdmin})
    basket, _ = await _basket("B")
    other, _ = await _basket("Other")
    await Line.create(code="L1", basket=other, label="taken")
    data = page_form(await client.get(f"{BASKET}/{basket.id}/"))
    data["name"] = "Renamed"
    _row(data, "_inline1", 0, code="L1", label="mine")
    response = await post_form(client, f"{BASKET}/{basket.id}/", data)
    assert response.status_code == 400 and "The database rejected this change" in response.text
    assert re.search(r'<tr class="inline-row-error"><td colspan="3"><p class="field-error" role="alert">The database rejected', response.text)
    assert (await Basket.get(id=basket.id)).name == "B" and await recent(client) == []


async def test_two_inlines_and_a_string_keyed_child_save_together(make_inline_client):
    client = make_inline_client({"inl.Basket": TwoInlinesBasketAdmin})
    basket, (apple,) = await _basket("B", ["apple"])
    line = await Line.create(code="A 1", basket=basket, label="first")
    page = await client.get(f"{BASKET}/{basket.id}/")
    data = page_form(page)
    assert _rows_of(data, "_inline1")[0]["_pk"] == "A 1" and "Lines" in page.text
    assert f'href="/dev-admin/m/inl.Line/A%201/"' in page.text
    _row(data, P, 0, name="green")
    _row(data, "_inline1", 0, label="changed")
    _row(data, "_inline1", 1, code="B 2", label="second")
    assert (await post_form(client, f"{BASKET}/{basket.id}/", data)).status_code == 303
    assert (await Item.get(id=apple.id)).name == "green"
    assert {(row.code, row.label) for row in await Line.filter(basket=basket)} == {("A 1", "changed"), ("B 2", "second")}
    (entry,) = await recent(client)
    assert sorted((change.model_key, change.op) for change in entry.changes) == [
        ("inl.Basket", "update"), ("inl.Item", "update"), ("inl.Line", "create"), ("inl.Line", "update")
    ]
    data = page_form(await client.get(f"{BASKET}/{basket.id}/"))
    _row(data, "_inline1", _index_of(data, "_inline1", "A 1"), _delete="1")
    assert (await post_form(client, f"{BASKET}/{basket.id}/", data)).status_code == 303
    assert not await Line.exists(code="A 1") and line.code == "A 1"


class OutgoingInline(Inline):
    model = "inl.Transfer"
    fk_name = "source"
    fields = ["target", "amount"]
    label = "Outgoing transfers"


class IncomingInline(Inline):
    model = "inl.Transfer"
    fk_name = "target"
    fields = ["source", "amount"]
    label = "Incoming transfers"


async def test_two_inlines_of_one_child_model_through_different_foreign_keys(make_inline_client):
    admin = type("BasketAdmin", (ModelAdmin,), {"inlines": [OutgoingInline, IncomingInline]})
    client = make_inline_client({"inl.Basket": admin})
    basket, _ = await _basket("B")
    other, _ = await _basket("Other")
    out = await Transfer.create(source=basket, target=other, amount=5)
    incoming = await Transfer.create(source=other, target=basket, amount=7)
    page = await client.get(f"{BASKET}/{basket.id}/")
    data = page_form(page)
    assert _rows_of(data, "_inline0")[0]["_pk"] == str(out.id) and _rows_of(data, "_inline1")[0]["_pk"] == str(incoming.id)
    assert "Outgoing transfers" in page.text and "Incoming transfers" in page.text
    _row(data, "_inline0", 0, amount="6")
    _row(data, "_inline0", 1, target=str(other.id), amount="1")
    _row(data, "_inline1", 1, source=str(other.id), amount="2")
    assert (await post_form(client, f"{BASKET}/{basket.id}/", data)).status_code == 303
    assert {(row.source_id, row.target_id, row.amount) for row in await Transfer.all()} == {
        (basket.id, other.id, 6), (other.id, basket.id, 7), (basket.id, other.id, 1), (other.id, basket.id, 2)
    }


async def test_a_one_to_one_child_is_an_inline_of_at_most_one_row(make_inline_client):
    detail_inline = type("DetailInline", (Inline,), {"model": "inl.Detail", "fields": ["text"]})
    client = make_inline_client({"inl.Basket": type("BasketAdmin", (ModelAdmin,), {"inlines": [detail_inline]})})
    basket, _ = await _basket("B")
    data = page_form(await client.get(f"{BASKET}/{basket.id}/"))
    assert data[f"{P}-total"] == "1"
    _row(data, P, 0, text="hello")
    assert (await post_form(client, f"{BASKET}/{basket.id}/", data)).status_code == 303
    page = await client.get(f"{BASKET}/{basket.id}/")
    assert page_form(page)[f"{P}-total"] == "1" and "<template" not in page.text
    assert (await Detail.get(basket=basket)).text == "hello"


async def test_recent_actions_redact_rows_of_a_child_model_the_viewer_may_not_view(make_inline_client):
    writer = make_inline_client({"inl.Basket": BasketAdmin})
    basket, (apple,) = await _basket("B", ["apple"])
    data = page_form(await writer.get(f"{BASKET}/{basket.id}/"))
    data["name"] = "Renamed"
    _row(data, P, 0, name="green apple")
    assert (await post_form(writer, f"{BASKET}/{basket.id}/", data)).status_code == 303
    shown = _text(await writer.get("/dev-admin/history"))
    assert "Renamed" in shown and "green apple" in shown
    reader = make_inline_client({"inl.Basket": BasketAdmin, "inl.Item": HiddenItemAdmin})
    hidden = _text(await reader.get("/dev-admin/history"))
    assert "Renamed" in hidden and "green apple" not in hidden and f"inl.Item #{apple.id}" in hidden
    assert (await reader.get(f"{ITEM}/{apple.id}/history")).status_code == 404


async def test_a_child_row_error_on_the_add_form_creates_nothing(make_inline_client):
    client = make_inline_client({"inl.Basket": BasketAdmin})
    data = page_form(await client.get(f"{BASKET}/add"))
    data["name"] = "New"
    _row(data, P, 0, name="apple", qty="x")
    response = await post_form(client, f"{BASKET}/add", data)
    assert response.status_code == 400 and "Enter a whole number." in response.text
    assert page_form(response)["name"] == "New" and page_form(response)[f"{P}-0-name"] == "apple"
    assert await Basket.all().count() == 0 and await Item.all().count() == 0


async def test_the_form_budget_covers_link_fields_and_several_inlines_at_their_limits(make_inline_client):
    from devadmin.core.links import FORM_FIELDS

    items = type("ItemInline", (Inline,), {"model": "inl.Item", "fields": ["name", "qty"], "max_num": 190})
    lines = type("LineInline", (Inline,), {"model": "inl.Line", "max_num": 190})
    client = make_inline_client({"inl.Basket": type("BasketAdmin", (ModelAdmin,), {"inlines": [items, lines]})})
    basket = await Basket.create(name="B")
    await Item.bulk_create([Item(basket=basket, name=f"i{number:03d}") for number in range(180)])
    await Line.bulk_create([Line(code=f"l{number:03d}", basket=basket, label="x") for number in range(190)])
    await Mark.bulk_create([Mark(name=f"m{number}") for number in range(100)])
    marks = [str(mark.id) for mark in await Mark.all()]
    page = await client.get(f"{BASKET}/{basket.id}/")
    text = _text(page)
    assert "Too many inputs in this form to edit these rows here; edit them on their own pages." in text
    data = page_form(page)
    assert "_inline1-total" not in data and not _rows_of(data, "_inline1")
    link_room = int(re.search(r'data-name="marks" data-list="[^"]+" data-room="(\d+)"', page.text)[1])
    row_room = int(re.search(r'data-inline-add data-room="(\d+)"', page.text)[1])
    assert link_room > 20 and row_room > 0
    total = int(data["_inline0-total"])
    for index in range(total, total + row_room):
        _row(data, P, index, name=f"new{index}", qty="2")
    data["_inline0-total"] = str(total + row_room)
    data["marks"] = ["", *marks[:link_room]]
    assert count_inputs(data) <= FORM_FIELDS
    response = await post_form(client, f"{BASKET}/{basket.id}/", data)
    assert response.status_code == 303, _text(response)[:300]
    assert await Item.filter(basket=basket, name__startswith="new").count() == row_room
    assert len(await basket.marks.all()) == link_room
    again = await client.get(f"{BASKET}/{basket.id}/")
    rooms = int(re.search(r'data-name="marks" data-list="[^"]+" data-room="(\d+)"', again.text)[1])
    assert count_inputs(page_form(again)) + rooms <= FORM_FIELDS


async def test_blank_rows_with_a_select_and_defaults_are_untouched_and_references_block_a_delete(make_inline_client):
    from tests.app.models import Author, Book, Review

    book_inline = type("BookInline", (Inline,), {"model": "models.Book", "fields": ["title", "isbn", "price", "status", "publisher"]})
    client = make_inline_client({"models.Author": type("AuthorAdmin", (ModelAdmin,), {"inlines": [book_inline]})})
    author = await Author.create(name="Leo")
    book = await Book.create(title="War", isbn="1", price=1, status="draft", author=author)
    await Review.create(body="good", rating=5, book=book)
    page = await client.get(f"/dev-admin/m/models.Author/{author.id}/")
    data = page_form(page)
    assert _rows_of(data, P)[1]["status"] == "draft"
    assert 'data-url="/dev-admin/m/models.Book/autocomplete?field=publisher"' in page.text
    response = await post_form(client, f"/dev-admin/m/models.Author/{author.id}/", data)
    assert response.status_code == 303 and await recent(client) == []
    _row(data, P, 0, _delete="1")
    response = await post_form(client, f"/dev-admin/m/models.Author/{author.id}/", data)
    assert response.status_code == 400 and "would also delete, empty or be blocked by other rows" in response.text
    assert await Book.exists(id=book.id)


def _script() -> str:
    from pathlib import Path

    import devadmin

    return (Path(devadmin.__file__).parent / "web" / "static" / "devadmin.js").read_text()


def test_the_add_row_button_is_revealed_for_content_htmx_swaps_in():
    script = _script()
    assert 'document.addEventListener("htmx:load", function (event) {\n    revealAddButtons(event.detail && event.detail.elt);\n  });' in script
    reveal = script.split("function revealAddButtons(root) {", 1)[1].split("\n  }\n", 1)[0]
    assert 'scope.matches && scope.matches("button[data-inline-add]")' in reveal
    assert script.count('document.addEventListener("click"') == 1
    add = script.split("function addRow(button) {", 1)[1].split("\n  }\n", 1)[0]
    assert 'parseInt(total.value || "0", 10)' in add and 'button.getAttribute("data-room")' in add
    assert "innerHTML" not in script and "style." not in script


async def test_management_inputs_are_not_restored_by_the_browser(make_inline_client):
    client = make_inline_client({"inl.Basket": BasketAdmin})
    basket, _ = await _basket("B", ["apple"])
    page = await client.get(f"{BASKET}/{basket.id}/")
    assert re.search(r'<input type="hidden" name="_inline0-total" value="3" autocomplete="off"', page.text)
    assert re.search(r'<input type="hidden" name="_inline0-0-_pk" value="[^"]+" autocomplete="off">', page.text)


async def test_a_row_index_with_no_posted_input_is_skipped(make_inline_client):
    client = make_inline_client({"inl.Basket": BasketAdmin})
    basket, (apple,) = await _basket("B", ["apple"])
    data = page_form(await client.get(f"{BASKET}/{basket.id}/"))
    data[f"{P}-total"] = "4"
    response = await post_form(client, f"{BASKET}/{basket.id}/", data)
    assert response.status_code == 303 and await Item.filter(basket=basket).count() == 1
    assert await recent(client) == []
    sparse = {name: value for name, value in data.items() if not name.startswith(f"{P}-") or name.startswith(f"{P}-0-")}
    sparse[f"{P}-total"] = "6"
    _row(sparse, P, 5, name="kiwi", qty="2")
    response = await post_form(client, f"{BASKET}/{basket.id}/", sparse)
    assert response.status_code == 303
    assert sorted(item.name for item in await Item.filter(basket=basket)) == ["apple", "kiwi"]


async def test_the_demo_host_edits_books_on_the_author_and_shows_reviews_read_only(superuser):
    from tests.app import server
    from tests.app.models import Author, Book, Review

    host = FastAPI()
    host.mount(PANEL_MOUNT, server.admin)
    async with httpx.AsyncClient(transport=httpx.ASGITransport(app=host), base_url="http://testserver") as client:
        client.devadmin = server.admin.state.devadmin
        client.mount = PANEL_MOUNT
        _set_session_cookie(client, superuser)
        author = await Author.create(name="Leo")
        book = await Book.create(title="War", isbn="1", price=1, status="draft", author=author)
        await Review.create(body="Fine", rating=4, book=book)
        page = await client.get(f"/dev-admin/m/models.Author/{author.id}/")
        data = page_form(page)
        assert _rows_of(data, P)[0]["title"] == "War" and "Books" in page.text
        _row(data, P, 1, title="Peace", isbn="2", price="3.50")
        assert (await post_form(client, f"/dev-admin/m/models.Author/{author.id}/", data)).status_code == 303
        assert await Book.filter(author=author).count() == 2
        book_page = await client.get(f"/dev-admin/m/models.Book/{book.id}/")
        assert "Reviews" in book_page.text and "Fine" in book_page.text
        assert "_inline0-total" not in page_form(book_page)


class NoDeleteItemAdmin(ModelAdmin):
    def has_delete_permission(self, request, obj=None):
        return False


async def test_without_delete_permission_no_row_can_be_deleted(make_inline_client):
    client = make_inline_client({"inl.Basket": BasketAdmin, "inl.Item": NoDeleteItemAdmin})
    basket, (apple,) = await _basket("B", ["apple"])
    page = await client.get(f"{BASKET}/{basket.id}/")
    assert "_delete" not in page.text and f'name="{P}-0-name"' in page.text
    data = {**page_form(page), f"{P}-0-_delete": "1"}
    assert (await post_form(client, f"{BASKET}/{basket.id}/", data)).status_code == 303
    assert await Item.exists(id=apple.id)


async def test_a_row_that_vanishes_inside_the_save_is_a_row_error(make_inline_client, monkeypatch):
    import devadmin.web.views_form

    client = make_inline_client({"inl.Basket": BasketAdmin})
    basket, (apple,) = await _basket("B", ["apple"])
    data = page_form(await client.get(f"{BASKET}/{basket.id}/"))
    data["name"] = "Renamed"
    _row(data, P, 0, name="green")

    async def nothing(request, state, pks):
        return {}

    monkeypatch.setattr(devadmin.web.views_form, "current_children", nothing)
    response = await post_form(client, f"{BASKET}/{basket.id}/", data)
    assert response.status_code == 400
    assert "This row was deleted or moved since the page was loaded, so nothing was saved." in response.text
    assert (await Basket.get(id=basket.id)).name == "B" and (await Item.get(id=apple.id)).name == "apple"
    assert await recent(client) == []



def test_an_inline_field_must_be_on_the_child_admins_own_form(make_inline_site):
    child = type("ItemAdmin", (ModelAdmin,), {"exclude": ["comment"]})
    errors = _config_error(make_inline_site, {"inl.Basket": _admin_with(_inline(fields=["name", "comment"])), "inl.Item": child})
    assert "BadInline.fields: 'comment' is not on the form of ItemAdmin" in errors.splitlines()
    listed = type("ItemAdmin", (ModelAdmin,), {"fields": ["name", "basket"]})
    errors = _config_error(make_inline_site, {"inl.Basket": _admin_with(_inline(fields=["qty"])), "inl.Item": listed})
    assert "BadInline.fields: 'qty' is not on the form of ItemAdmin" in errors.splitlines()
    site = make_inline_site({"inl.Basket": _admin_with(_inline()), "inl.Item": child})
    assert "comment" not in site.get("inl.Basket").inlines[0].fields


def test_hooks_that_never_run_inside_an_inline_save_are_not_refused(make_inline_site):
    async def method(self, request, *args):
        return None

    deleting = type("ItemAdmin", (ModelAdmin,), {"delete_model": method})
    make_inline_site({"inl.Basket": _admin_with(_inline(can_delete=False)), "inl.Item": deleting})
    saving = type("ItemAdmin", (ModelAdmin,), {"save_model": method})
    parent = _admin_with(_inline(), save_model=method)
    make_inline_site({"inl.Basket": parent, "inl.Item": saving}, read_only_models=["inl.Basket"])


class NoObjectItemAdmin(ModelAdmin):
    transactional = True

    async def save_model(self, request, obj, data, is_new):
        await Item.create(**{("basket_id" if name == "basket" else name): value for name, value in data.items()})
        return None


async def test_a_row_whose_save_model_returns_nothing_says_nothing_was_saved(make_inline_client):
    client = make_inline_client({"inl.Basket": BasketAdmin, "inl.Item": NoObjectItemAdmin})
    basket, _ = await _basket("B")
    data = page_form(await client.get(f"{BASKET}/{basket.id}/"))
    data["name"] = "Renamed"
    _row(data, P, 0, name="kiwi")
    response = await post_form(client, f"{BASKET}/{basket.id}/", data)
    assert response.status_code == 400
    text = _text(response)
    assert "Nothing was saved: save_model of this item returned no object." in text and "was saved," not in text
    assert await Item.all().count() == 0 and (await Basket.get(id=basket.id)).name == "B"


async def test_a_parent_whose_referenced_value_is_empty_has_no_rows_here(make_inline_client):
    from tests.app.inline_models import Slip

    slip_inline = type("SlipInline", (Inline,), {"model": "inl.Slip", "fields": ["text"]})
    client = make_inline_client({"inl.Basket": type("BasketAdmin", (ModelAdmin,), {"inlines": [slip_inline]})})
    basket, _ = await _basket("B")
    await Slip.create(text="orphan")
    page = await client.get(f"{BASKET}/{basket.id}/")
    assert "orphan" not in page.text and f"{P}-total" not in page_form(page)
    assert "Ref of this basket is empty, so it has no slips here." in _text(page)
    forged = {**page_form(page), f"{P}-total": "1", f"{P}-0-text": "new"}
    assert (await post_form(client, f"{BASKET}/{basket.id}/", forged)).status_code == 400
    data = page_form(await client.get(f"{BASKET}/add"))
    data["name"] = "N"
    _row(data, P, 0, text="new")
    response = await post_form(client, f"{BASKET}/add", data)
    assert response.status_code == 400 and "Ref of this basket is empty, so its slips cannot be saved." in _text(response)
    assert await Slip.all().count() == 1 and not await Basket.exists(name="N")
    await Basket.filter(id=basket.id).update(ref="R1")
    data = page_form(await client.get(f"{BASKET}/{basket.id}/"))
    _row(data, P, 0, text="mine")
    assert (await post_form(client, f"{BASKET}/{basket.id}/", data)).status_code == 303
    assert (await Slip.get(text="mine")).basket_id == "R1"


async def test_after_a_refused_post_the_section_keeps_its_blank_rows(make_inline_client):
    client = make_inline_client({"inl.Basket": BasketAdmin})
    basket, (apple,) = await _basket("B", ["apple"])
    data = page_form(await client.get(f"{BASKET}/{basket.id}/"))
    _row(data, P, 0, name="green")
    _row(data, P, 1, _pk=str(apple.id))
    _row(data, P, 2, name="kiwi")
    response = await post_form(client, f"{BASKET}/{basket.id}/", data)
    assert response.status_code == 400 and "A row was sent twice" in response.text
    shown = _rows_of(page_form(response), P)
    assert shown[0]["name"] == "green" and shown[1]["name"] == "kiwi" and shown[2]["name"] == ""
    response = await post_form(client, f"{BASKET}/{basket.id}/", {**data, f"{P}-total": "x"})
    assert response.status_code == 400 and "could not be read" in response.text
    shown = _rows_of(page_form(response), P)
    assert len(shown) == 3 and shown[1] == shown[2] == {"_row": "1", "name": "", "qty": "1", "comment": ""}


async def test_the_rows_foreign_key_names_load_in_one_query_per_inline(make_inline_client, count_queries):
    admin = type("BasketAdmin", (ModelAdmin,), {"inlines": [OutgoingInline]})
    client = make_inline_client({"inl.Basket": admin})
    few, _ = await _basket("Few")
    many, _ = await _basket("Many")
    other, _ = await _basket("Other")
    for _ in range(3):
        await Transfer.create(source=few, target=other, amount=1)
    for _ in range(40):
        await Transfer.create(source=many, target=other, amount=1)
    await client.get(f"{BASKET}/{few.id}/")
    with count_queries() as small:
        page = await client.get(f"{BASKET}/{few.id}/")
    with count_queries() as large:
        page = await client.get(f"{BASKET}/{many.id}/")
    assert large.count == small.count and page.text.count("Other") >= 40


async def test_a_soft_delete_by_the_child_routine_is_reported_as_what_was_recorded(make_inline_client):
    _CALLS.clear()
    client = make_inline_client({"inl.Basket": BasketAdmin, "inl.Item": HookedItemAdmin})
    basket, (apple, pear) = await _basket("B", ["apple", "pear"])
    data = page_form(await client.get(f"{BASKET}/{basket.id}/"))
    _row(data, P, _index_of(data, P, pear.id), _delete="1")
    assert (await post_form(client, f"{BASKET}/{basket.id}/", data)).status_code == 303
    message = _text(await client.get(f"{BASKET}/"))
    assert 'Basket "B": 1 item changed by its delete routine.' in message



async def test_a_new_row_whose_only_input_is_an_unchecked_box_is_still_read(make_inline_client):
    from tests.app.inline_models import Flag

    flag_inline = type("FlagInline", (Inline,), {"model": "inl.Flag", "fields": ["enabled"]})
    client = make_inline_client({"inl.Basket": type("BasketAdmin", (ModelAdmin,), {"inlines": [flag_inline]})})
    basket, _ = await _basket("B")
    page = await client.get(f"{BASKET}/{basket.id}/")
    assert f'name="{P}-0-_row" value="1" autocomplete="off"' in page.text
    assert f'name="{P}-__index__-_row" value="1" autocomplete="off"' in page.text
    data = page_form(page)
    assert data[f"{P}-0-enabled"] == "on"
    assert (await post_form(client, f"{BASKET}/{basket.id}/", data)).status_code == 303
    assert await Flag.all().count() == 0
    data.pop(f"{P}-0-enabled")
    assert (await post_form(client, f"{BASKET}/{basket.id}/", data)).status_code == 303
    assert [flag.enabled for flag in await Flag.filter(basket=basket)] == [False]


def test_the_set_meta_method_refuses_the_panels_own_names():
    from devadmin.history.service import ActionCollector, RESERVED_META

    assert {"inline", "selected", "links_unrecorded", "revert", "restore"} <= RESERVED_META
    collector = ActionCollector(None)
    for name in sorted(RESERVED_META):
        with pytest.raises(ValueError, match=f"{name!r} is a meta name the panel keeps for its own actions"):
            collector.set_meta(name, 1)
    collector.set_meta("ticket", 7)
    assert collector.meta == {"ticket": 7}


async def test_set_meta_wins_over_meta_and_a_nested_blocks_meta_is_dropped(inline_db, history):
    async with history.action(actor=None, summary="", meta={"ticket": 1, "kept": True}) as act:
        act.set_meta("ticket", 2)
        async with history.action(actor=None, summary="", meta={"nested": 1}) as inner:
            inner.set_meta("from_inner", 3)
            await inner.record_create(await Mark.create(name="m"))
    async with history.action(actor=None, summary="", meta={"empty": 1}) as act:
        act.set_meta("nothing", 1)
    (entry,) = await history.adapter.history.recent(0, 10)
    assert entry.meta == {"ticket": 2, "kept": True, "from_inner": 3}


def test_room_texts_say_what_makes_room():
    script = _script().replace("\n", " ")
    from pathlib import Path

    import devadmin

    links = (Path(devadmin.__file__).parent / "web" / "static" / "autocomplete.js").read_text()
    pending = links.split("function showPending() {", 1)[1].split("\n    }\n", 1)[0]
    assert "room <= 0" in pending and "full.hidden = false" in pending
    assert "makes room." not in links and "save it first" not in script


async def test_the_inline_says_when_this_form_cannot_hold_more_rows(make_inline_client):
    client = make_inline_client({"inl.Basket": BasketAdmin})
    basket, _ = await _basket("B")
    page = await client.get(f"{BASKET}/{basket.id}/")
    assert "This form cannot hold more rows." in page.text and "save it first" not in page.text


async def test_the_parent_history_lists_inline_saves_that_changed_only_its_rows(make_inline_client):
    client = make_inline_client({"inl.Basket": BasketAdmin})
    basket, (apple, pear) = await _basket("B", ["apple", "pear"])
    data = page_form(await client.get(f"{BASKET}/{basket.id}/"))
    data["note"] = "first"
    assert (await post_form(client, f"{BASKET}/{basket.id}/", data)).status_code == 303
    data = page_form(await client.get(f"{BASKET}/{basket.id}/"))
    _row(data, P, _index_of(data, P, apple.id), name="green")
    _row(data, P, _index_of(data, P, pear.id), _delete="1")
    assert (await post_form(client, f"{BASKET}/{basket.id}/", data)).status_code == 303
    first, inline = sorted(await recent(client), key=lambda entry: entry.action_id)
    marker = next(change for change in inline.changes if change.model_key == "inl.Basket")
    assert (marker.op, marker.changes, marker.snapshot) == ("update", {}, {})
    page = await client.get(f"{BASKET}/{basket.id}/history")
    text = _text(page)
    assert "No history recorded." not in text and "Changes to related rows" in text
    assert page.text.index(f'id="action-{inline.action_id}"') < page.text.index(f'id="action-{first.action_id}"')
    article = page.text.split(f'id="action-{inline.action_id}"', 1)[1].split("</article>", 1)[0]
    assert f'href="/dev-admin/m/inl.Item/{apple.id}/history"' in article and "green" in article
    assert f'href="/dev-admin/m/inl.Item/{pear.id}/history"' in article
    assert "Revert" not in article and "Restore" not in article and "This object was changed" not in article
    revert = f"{BASKET}/{basket.id}/history/{inline.action_id}/revert"
    assert (await client.get(revert)).status_code == 404
    lines = _text(await client.get("/dev-admin/history"))
    assert lines.count("Basket B") == 1
    reader = make_inline_client({"inl.Basket": BasketAdmin, "inl.Item": HiddenItemAdmin})
    hidden = (await reader.get(f"{BASKET}/{basket.id}/history")).text
    article = hidden.split(f'id="action-{inline.action_id}"', 1)[1].split("</article>", 1)[0]
    assert "green" not in article and f"inl.Item" in article and f"#{apple.id}" in article
    assert f"/dev-admin/m/inl.Item/{apple.id}/history" not in article


async def test_an_inline_save_with_a_parent_change_appears_once_with_both(make_inline_client):
    client = make_inline_client({"inl.Basket": BasketAdmin})
    basket, (apple,) = await _basket("B", ["apple"])
    data = page_form(await client.get(f"{BASKET}/{basket.id}/"))
    data["note"] = "changed"
    _row(data, P, 0, name="green")
    assert (await post_form(client, f"{BASKET}/{basket.id}/", data)).status_code == 303
    (entry,) = await recent(client)
    assert [change.model_key for change in entry.changes].count("inl.Basket") == 1
    page = await client.get(f"{BASKET}/{basket.id}/history")
    assert page.text.count('class="entry"') == 1
    article = page.text.split(f'id="action-{entry.action_id}"', 1)[1].split("</article>", 1)[0]
    assert "changed" in article and "Changes to related rows" in article and "green" in article
    assert f'href="{BASKET}/{basket.id}/history/{entry.action_id}/revert"' in article


class TotallingItemAdmin(ModelAdmin):
    transactional = True

    async def save_model(self, request, obj, data, is_new):
        if is_new:
            return await Item.create(**{("basket_id" if name == "basket" else name): value for name, value in data.items()})
        await Item.filter(id=obj.id).update(**data)
        basket = await Basket.get(id=obj.basket_id)
        async with devadmin.history.action(actor=None, summary="") as act:
            before = devadmin.history.snapshot(basket)
            basket.note = "total changed"
            await basket.save()
            await act.record_update(basket, before=before)
        return obj


async def test_a_parent_change_recorded_by_a_child_hook_keeps_its_revert_and_gets_no_marker(make_inline_client):
    client = make_inline_client({"inl.Basket": BasketAdmin, "inl.Item": TotallingItemAdmin})
    basket, (apple,) = await _basket("B", ["apple"])
    data = page_form(await client.get(f"{BASKET}/{basket.id}/"))
    _row(data, P, 0, qty="5")
    assert (await post_form(client, f"{BASKET}/{basket.id}/", data)).status_code == 303
    (entry,) = await recent(client)
    parents = [change for change in entry.changes if change.model_key == "inl.Basket"]
    assert len(parents) == 1 and parents[0].changes["note"]["new"] == "total changed"
    revert = f"{BASKET}/{basket.id}/history/{entry.action_id}/revert"
    assert f'href="{revert}"' in (await client.get(f"{BASKET}/{basket.id}/history")).text
    assert (await client.get(revert)).status_code == 200


class IgnoringBasketAdmin(BasketAdmin):
    transactional = True

    async def save_model(self, request, obj, data, is_new):
        return obj


async def test_a_parent_save_that_recorded_nothing_still_gets_the_marker(make_inline_client):
    client = make_inline_client({"inl.Basket": IgnoringBasketAdmin})
    basket, (apple,) = await _basket("B", ["apple"])
    data = page_form(await client.get(f"{BASKET}/{basket.id}/"))
    data["note"] = "ignored"
    _row(data, P, 0, name="green")
    assert (await post_form(client, f"{BASKET}/{basket.id}/", data)).status_code == 303
    (entry,) = await recent(client)
    parents = [change for change in entry.changes if change.model_key == "inl.Basket"]
    assert [(change.op, change.changes) for change in parents] == [("update", {})]
    page = await client.get(f"{BASKET}/{basket.id}/history")
    assert "Changes to related rows" in page.text and "green" in page.text


def test_the_collector_has_no_public_has_changes():
    from devadmin.history.service import ActionCollector

    assert not hasattr(ActionCollector, "has_changes")


async def test_restore_reads_the_panels_meta_names_only_from_panel_actions(make_inline_client):
    from devadmin.adapters.tortoise.introspect import model_key

    client = make_inline_client()
    root = await Category.create(name="root")
    leaf = await Category.create(name="leaf", parent=root)
    history = client.devadmin.history
    adapter = client.devadmin.config.adapter
    info = next(info for info in adapter.list_models() if info.key == model_key(Category))
    befores = [(obj, history.snapshot(obj)) for obj in (root, leaf)]
    meta = {
        "inline": {"model": "inl.Category", "pk": str(root.id)},
        "selected": {"model": "inl.Category", "pks": [str(root.id), str(leaf.id)]},
        "links_unrecorded": [["inl.Category", str(root.id)]],
    }
    async with history.action(actor=None, summary="host", kind="delete", source="code", meta=meta) as act:
        for obj, before in befores:
            await act.record_delete(info, obj.id, obj.name, before)
    await Category.filter(id=leaf.id).delete()
    await Category.filter(id=root.id).delete()
    (entry,) = await recent(client)
    page = await client.get(f"/dev-admin/m/inl.Category/{root.id}/history/{entry.action_id}/restore")
    text = _text(page)
    assert page.status_code == 200 and "Removed with it" in text
    assert "reached its limit" not in text


async def test_one_inline_save_shares_one_link_recording_budget(make_inline_client, monkeypatch):
    import devadmin.web.links

    monkeypatch.setattr(devadmin.web.links, "MAX_RECORDED_LINKS", 3)
    client = make_inline_client({"inl.Basket": BasketAdmin})
    basket, (apple, pear) = await _basket("B", ["apple", "pear"])
    marks = [await Mark.create(name=f"m{number}") for number in range(4)]
    await apple.marks.add(*marks[:2])
    await pear.marks.add(*marks[2:])
    data = page_form(await client.get(f"{BASKET}/{basket.id}/"))
    _row(data, P, _index_of(data, P, apple.id), _delete="1")
    _row(data, P, _index_of(data, P, pear.id), _delete="1")
    assert (await post_form(client, f"{BASKET}/{basket.id}/", data)).status_code == 303
    (entry,) = await recent(client)
    (unrecorded,) = entry.meta["links_unrecorded"]
    assert entry.meta["inline"]["pk"] == str(basket.id) and unrecorded[0] == "inl.Item"
    recorded = [change for change in entry.changes if change.op == "delete" and change.object_pk != unrecorded[1]]
    assert len(recorded) == 1 and len(recorded[0].snapshot["marks"]) == 2
    page = await client.get(f"{ITEM}/{unrecorded[1]}/history/{entry.action_id}/restore")
    assert "the delete reached its limit of" in _text(page)



def test_inline_ordering_refuses_a_sensitive_field_of_a_model_outside_the_panel(make_inline_site):
    detail = type("DetailInline", (Inline,), {"model": "inl.Detail", "fields": ["text"], "ordering": ["item__secret_code"]})
    errors = _config_error(make_inline_site, {"inl.Basket": _admin_with(detail)}, exclude_models=["inl.Item"])
    assert "DetailInline.ordering: 'item__secret_code' is a sensitive field" in errors.splitlines()


_VIEW_CALLS: list[object] = []


class CountingBasketAdmin(ModelAdmin):
    inlines = [OutgoingInline]

    def has_view_permission(self, request, obj=None):
        _VIEW_CALLS.append(obj)
        return True


async def test_the_view_permission_of_a_foreign_key_target_is_asked_once_per_page(make_inline_client):
    client = make_inline_client({"inl.Basket": CountingBasketAdmin})
    few, _ = await _basket("Few")
    many, _ = await _basket("Many")
    other, _ = await _basket("Other")
    for _ in range(3):
        await Transfer.create(source=few, target=other, amount=1)
    for _ in range(40):
        await Transfer.create(source=many, target=other, amount=1)
    _VIEW_CALLS.clear()
    await client.get(f"{BASKET}/{few.id}/")
    small = len(_VIEW_CALLS)
    _VIEW_CALLS.clear()
    page = await client.get(f"{BASKET}/{many.id}/")
    assert page.status_code == 200 and len(_VIEW_CALLS) == small


class NoObjectBasketAdmin(BasketAdmin):
    transactional = True

    async def save_model(self, request, obj, data, is_new):
        await Basket.create(**data)
        return None


async def test_a_parent_save_model_returning_nothing_refuses_the_inline_save(make_inline_client):
    client = make_inline_client({"inl.Basket": NoObjectBasketAdmin})
    data = page_form(await client.get(f"{BASKET}/add"))
    data["name"] = "New"
    _row(data, P, 0, name="apple")
    response = await post_form(client, f"{BASKET}/add", data)
    assert response.status_code == 400
    assert "Basket was not saved: its save_model returned no object, so the rows below could not be saved." in _text(response)
    assert await Basket.all().count() == 0 and await Item.all().count() == 0 and await recent(client) == []


async def test_rows_that_cannot_be_loaded_are_said_so_and_offer_no_inputs(make_inline_client, monkeypatch):
    from devadmin.adapters.base import RejectedValue

    client = make_inline_client({"inl.Basket": BasketAdmin})
    basket, _ = await _basket("B", ["apple"])
    adapter = client.devadmin.config.adapter
    original = adapter.query

    async def refusing(model, query, offset, limit):
        if model is Item:
            raise RejectedValue("a filter or search value is not acceptable for its field")
        return await original(model, query, offset, limit)

    monkeypatch.setattr(adapter, "query", refusing)
    page = await client.get(f"{BASKET}/{basket.id}/")
    assert "These rows could not be loaded." in _text(page) and f"{P}-total" not in page_form(page)


async def test_the_list_link_of_an_inline_over_its_bound_names_the_list(make_inline_client):
    client = make_inline_client({"inl.Basket": _basket_admin(max_num=1)})
    basket, _ = await _basket("B", ["apple", "pear"])
    page = await client.get(f"{BASKET}/{basket.id}/")
    assert '<a href="/dev-admin/m/inl.Item/">Open the list of items</a>' in page.text


class IdleItemAdmin(ModelAdmin):
    transactional = True

    async def delete_model(self, request, obj):
        return None


async def test_a_delete_routine_that_changes_nothing_is_reported_and_records_nothing(make_inline_client):
    client = make_inline_client({"inl.Basket": BasketAdmin, "inl.Item": IdleItemAdmin})
    basket, (apple,) = await _basket("B", ["apple"])
    data = page_form(await client.get(f"{BASKET}/{basket.id}/"))
    _row(data, P, 0, _delete="1")
    assert (await post_form(client, f"{BASKET}/{basket.id}/", data)).status_code == 303
    assert await Item.exists(id=apple.id) and await recent(client) == []
    assert 'Basket "B": 1 item left unchanged by its delete routine.' in _text(await client.get(f"{BASKET}/"))


async def _deleted_through_the_panel(client, path):
    from devadmin.adapters.tortoise.models import DevadminChange

    assert (await post_form(client, f"{path}/delete", {})).status_code == 303
    (entry,) = (await recent(client))[:1]
    return entry.action_id, await DevadminChange.get(action_id=entry.action_id, op="delete")


async def test_the_restore_page_explains_each_kind_of_unrestorable_links(make_inline_client):
    client = make_inline_client()
    basket, (apple,) = await _basket("B", ["apple"])
    await apple.marks.add(await Mark.create(name="red"))
    action_id, stored = await _deleted_through_the_panel(client, f"{ITEM}/{apple.id}")
    restore = f"{ITEM}/{apple.id}/history/{action_id}/restore"
    stored.snapshot = {**stored.snapshot, "marks": {"count": 600}}
    await stored.save()
    assert "Too many links to record, so only their number was stored; they are not restored." in _text(await client.get(restore))
    stored.field_labels = {**stored.field_labels, "marks": {"label": "Marks", "type": "m2m", "sensitive": True}}
    await stored.save()
    assert "Sensitive, so its links were not stored." in _text(await client.get(restore))
    stored.snapshot = {**stored.snapshot, "old_marks": []}
    stored.field_labels = {**stored.field_labels, "old_marks": {"label": "Old marks", "type": "m2m"}}
    await stored.save()
    assert "This field no longer exists; its links are not restored." in _text(await client.get(restore))


async def test_the_restore_page_says_why_links_from_other_rows_are_left_out(make_inline_client):
    from devadmin.core.links import MAX_LINKS

    basket, (apple,) = await _basket("B", ["apple"])
    crowded = await Basket.create(name="crowded")
    await Mark.bulk_create([Mark(name=f"m{number}") for number in range(MAX_LINKS)])
    await crowded.marks.add(*await Mark.all())
    red = await Mark.create(name="red")
    client = make_inline_client()
    action_id, stored = await _deleted_through_the_panel(client, f"/dev-admin/m/inl.Mark/{red.id}")
    stored.changes = {
        "linked_from": [
            {"model": "inl.Item", "field": "marks", "rows": [{"pk": "not-a-uuid", "repr": None}, {"pk": str(apple.id), "repr": None}]},
            {"model": "inl.Basket", "field": "marks", "rows": [{"pk": str(crowded.id), "repr": None}]},
        ]
    }
    await stored.save()
    restore = f"/dev-admin/m/inl.Mark/{red.id}/history/{action_id}/restore"
    text = _text(await client.get(restore))
    assert "Left out: its key cannot be read." in text
    assert f"Left out: that row would have more than {MAX_LINKS} links here." in text
    locked = make_inline_client(
        {
            "inl.Item": type("ItemAdmin", (ModelAdmin,), {"readonly_fields": ["marks"]}),
            "inl.Basket": HiddenBasketAdmin,
        }
    )
    text = _text(await locked.get(restore))
    assert "Left out: the form of those rows does not let you edit this field." in text
    assert "Left out: you cannot change those rows here." in text


class HiddenBasketAdmin(ModelAdmin):
    def has_view_permission(self, request, obj=None):
        return False


async def test_restoring_an_old_delete_says_the_links_of_rows_removed_with_it_were_not_recorded(make_inline_client):
    from devadmin.adapters.tortoise.models import DevadminChange
    from tests.app.models import Author, Book, Tag

    client = make_inline_client()
    author = await Author.create(name="Leo")
    book = await Book.create(title="War", isbn="1", price=1, status="draft", author=author)
    await book.tags.add(await Tag.create(name="classic"))
    assert (await post_form(client, f"/dev-admin/m/models.Author/{author.id}/delete", {})).status_code == 303
    (entry,) = await recent(client)
    restore = f"/dev-admin/m/models.Author/{author.id}/history/{entry.action_id}/restore"
    note = "Links were not recorded for this entry"
    assert note not in _text(await client.get(restore))
    for stored in await DevadminChange.filter(action_id=entry.action_id):
        stored.snapshot = {name: value for name, value in stored.snapshot.items() if name != "tags"}
        stored.field_labels = {name: value for name, value in stored.field_labels.items() if name != "tags"}
        stored.changes = {}
        await stored.save()
    text = _text(await client.get(restore))
    assert "Links were not recorded for this entry, so any many-to-many links of the rows to restore are not put back." in text


def _required_warnings(caplog) -> list[str]:
    return [record.getMessage() for record in caplog.records if record.name == "devadmin" and "a new row needs" in record.getMessage()]


def test_an_inline_that_leaves_out_a_required_field_starts_with_a_warning(make_inline_site, caplog):
    import logging

    caplog.set_level(logging.WARNING, logger="devadmin")
    inline = type("TransferInline", (Inline,), {"model": "inl.Transfer", "fk_name": "source", "fields": ["amount"]})
    make_inline_site({"inl.Basket": _admin_with(inline)})
    assert _required_warnings(caplog) == [
        "TransferInline [inl.Basket]: a new row needs 'target', which the inline does not let the user set;"
        " adding a row fails until you add it to the inline's fields (and not to readonly_fields), set it in"
        " the child admin's save_model or the model's save(), give it a default or allow it to be empty"
    ]
    caplog.clear()
    excluded = type("TransferAdmin", (ModelAdmin,), {"exclude": ["target"]})
    make_inline_site({"inl.Basket": _admin_with(inline), "inl.Transfer": excluded})
    (message,) = _required_warnings(caplog)
    assert "add it to the inline's fields" not in message and "set it in the child admin's save_model" in message
    caplog.clear()
    line = type("LineInline", (Inline,), {"model": "inl.Line", "readonly_fields": ["code"]})
    make_inline_site({"inl.Basket": _admin_with(line)})
    assert "a new row needs 'code'" in _required_warnings(caplog)[0]
    caplog.clear()
    make_inline_site({"inl.Basket": _admin_with(inline)}, read_only_models=["inl.Transfer"])
    make_inline_site({"inl.Basket": _admin_with(inline)}, read_only_models=["inl.Basket"])
    assert _required_warnings(caplog) == []


def test_no_required_field_warning_where_the_field_can_be_filled_elsewhere(make_inline_site, caplog):
    import logging

    caplog.set_level(logging.WARNING, logger="devadmin")
    inline = type("TransferInline", (Inline,), {"model": "inl.Transfer", "fk_name": "source", "fields": ["amount"]})

    def refuse(self, request):
        return False

    async def save_model(self, request, obj, data, is_new):
        return obj

    edit_only = type("TransferAdmin", (ModelAdmin,), {"has_add_permission": refuse})
    make_inline_site({"inl.Basket": _admin_with(inline), "inl.Transfer": edit_only})
    saving = type("TransferAdmin", (ModelAdmin,), {"save_model": save_model, "transactional": True})
    make_inline_site({"inl.Basket": _admin_with(inline), "inl.Transfer": saving})
    tickets = type("TicketInline", (Inline,), {"model": "inl.Ticket"})
    stamps = type("StampInline", (Inline,), {"model": "inl.Stamp", "fields": ["code"]})
    make_inline_site({"inl.Basket": _admin_with(tickets, stamps)})
    assert _required_warnings(caplog) == []


def test_an_inline_class_given_without_brackets_is_refused(make_inline_site):
    admin = type("BasketAdmin", (ModelAdmin,), {"inlines": ItemInline})
    errors = _config_error(make_inline_site, {"inl.Basket": admin})
    assert "BasketAdmin.inlines: must be a list of Inline subclasses" in errors.splitlines()


@pytest.mark.parametrize(
    ("option", "message"),
    [
        ("label", "BasketAdmin.label: must be a non-empty string"),
        ("label_plural", "BasketAdmin.label_plural: must be a non-empty string"),
        ("export", "BasketAdmin.export: must be True or False"),
    ],
)
def test_a_class_is_not_a_method_for_method_named_options(make_inline_site, option, message):
    admin = type("BasketAdmin", (ModelAdmin,), {option: ItemInline})
    assert message in _config_error(make_inline_site, {"inl.Basket": admin}).splitlines()


def _index_warnings(caplog) -> list[str]:
    return [record.getMessage() for record in caplog.records if record.name == "devadmin" and "has no index" in record.getMessage()]


def test_an_inline_whose_foreign_key_has_no_index_starts_with_a_warning(make_inline_site, caplog):
    import logging

    caplog.set_level(logging.WARNING, logger="devadmin")
    tickets = type("TicketInline", (Inline,), {"model": "inl.Ticket"})
    make_inline_site({"inl.Basket": _admin_with(tickets)})
    assert _index_warnings(caplog) == [
        "TicketInline [inl.Basket]: inl.Ticket.basket (column basket_id) has no index, so loading the rows of"
        " one inl.Basket scans the whole table of inl.Ticket; add db_index=True to the field or an index that"
        " starts with basket_id"
    ]


def test_no_index_warning_for_an_inline_whose_foreign_key_is_indexed(make_inline_site, caplog):
    import logging

    caplog.set_level(logging.WARNING, logger="devadmin")
    stamps = type("StampInline", (Inline,), {"model": "inl.Stamp", "fields": ["code"]})
    flags = type("FlagInline", (Inline,), {"model": "inl.Flag", "fields": ["enabled"]})
    make_inline_site({"inl.Basket": _admin_with(stamps, flags)})
    assert _index_warnings(caplog) == []


def test_the_adapter_tells_which_fields_are_indexed(inline_db, adapter):
    from tests.app.inline_models import Basket, Flag, Stamp, Ticket

    assert adapter.indexed(Stamp, "basket") and adapter.indexed(Flag, "basket")
    assert not adapter.indexed(Ticket, "basket") and not adapter.indexed(Flag, "enabled")
    assert adapter.indexed(Basket, "id")
