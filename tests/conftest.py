import os
from collections.abc import AsyncIterator, Iterator
from contextlib import asynccontextmanager, contextmanager
from datetime import UTC, date, datetime, timedelta
from decimal import Decimal
from functools import wraps

import pytest
from tortoise import Tortoise, connections
from tortoise.backends.base.client import BaseDBAsyncClient

import devadmin.history
from devadmin import AdminConfig
from devadmin.adapters.tortoise import TortoiseAdapter
from devadmin.adapters.tortoise.models import DevadminAction
from devadmin.history.records import ActionRecord, ChangeRecord
from devadmin.core.site import Site
from devadmin.history.service import History
from tests.app.admin import BookAdmin
from tests.app.models import Author, Book, Publisher, Review, Status, Tag

TEST_DB_URL = os.environ.get("DEVADMIN_TEST_DB_URL", "sqlite://:memory:")
HISTORY_MODELS = "devadmin.adapters.tortoise.models"

_QUERY_METHODS = ("execute_insert", "execute_many", "execute_query", "execute_query_dict", "execute_script")


def pytest_collection_modifyitems(config, items):
    if os.environ.get("DEVADMIN_TEST_DB_URL"):
        return
    skip = pytest.mark.skip(reason="needs PostgreSQL (set DEVADMIN_TEST_DB_URL)")
    for item in items:
        if "postgres" in item.keywords:
            item.add_marker(skip)


def _generated_tables() -> list[str]:
    tables = []
    for models in Tortoise.apps.values():
        for model in models.values():
            tables.append(model._meta.db_table)
            for name in model._meta.m2m_fields:
                tables.append(model._meta.fields_map[name].through)
    return list(dict.fromkeys(tables))


async def _drop_generated_tables() -> None:
    connection = connections.get("default")
    tables = _generated_tables()
    if connection.capabilities.dialect == "sqlite":
        await connection.execute_script("PRAGMA foreign_keys = OFF")
        for table in tables:
            await connection.execute_script(f'DROP TABLE IF EXISTS "{table}"')
        await connection.execute_script("PRAGMA foreign_keys = ON")
    else:
        for table in tables:
            await connection.execute_script(f'DROP TABLE IF EXISTS "{table}" CASCADE')


@asynccontextmanager
async def _database(modules: dict[str, list[str]]) -> AsyncIterator[None]:
    try:
        await Tortoise.init(db_url=TEST_DB_URL, modules=modules)
        await _drop_generated_tables()
        await Tortoise.generate_schemas()
        yield
    finally:
        try:
            await _drop_generated_tables()
        finally:
            await connections.close_all()
            Tortoise.apps.clear()


@pytest.fixture
async def db():
    async with _database({"models": ["tests.app.models", HISTORY_MODELS]}):
        yield


@pytest.fixture
async def kinds_db():
    async with _database({"models": ["tests.app.models", HISTORY_MODELS], "kinds": ["tests.app.kinds"]}):
        yield


@pytest.fixture
def adapter():
    return TortoiseAdapter()


class QueryCounter:
    def __init__(self) -> None:
        self.count = 0
        self.rows = 0
        self.statements: list[str] = []


def _client_classes(base: type) -> list[type]:
    found = [base]
    for subclass in base.__subclasses__():
        found.extend(_client_classes(subclass))
    return list(dict.fromkeys(found))


def _counted(method, counter: QueryCounter):
    @wraps(method)
    async def counting(*args, **kwargs):
        counter.count += 1
        counter.statements.append(str(args[1]) if len(args) > 1 else "")
        result = await method(*args, **kwargs)
        if method.__name__ == "execute_query_dict" and isinstance(result, list):
            counter.rows += len(result)
        elif method.__name__ == "execute_query" and isinstance(result, tuple) and len(result) == 2:
            counter.rows += len(result[1])
        return result

    return counting


@pytest.fixture
def count_queries(monkeypatch):
    @contextmanager
    def counting() -> Iterator[QueryCounter]:
        counter = QueryCounter()
        with monkeypatch.context() as patch:
            for client_class in _client_classes(BaseDBAsyncClient):
                for name in _QUERY_METHODS:
                    if name in vars(client_class):
                        patch.setattr(client_class, name, _counted(vars(client_class)[name], counter))
            yield counter

    return counting


@pytest.fixture
async def author(db):
    return await Author.create(name="Leo Tolstoy", bio="Russian novelist")


def _sensitive_for(model_key: str) -> set[str]:
    return {"password_hash", "api_token"} if model_key == "models.Account" else set()


@pytest.fixture
def history(adapter):
    return History(adapter, sensitive_for=_sensitive_for)


@pytest.fixture
def bound_history(history):
    devadmin.history.bind(history)
    try:
        yield history
    finally:
        devadmin.history.bind(None)


@pytest.fixture
async def book(db, author):
    return await Book.create(title="Old", isbn="1", price=1, status="draft", author=author)


@pytest.fixture
async def old_action_id(db, adapter):
    action = ActionRecord(
        actor_id=None, actor_repr="system", kind="custom", summary="old", source="code", ip=None, meta={}
    )
    change = ChangeRecord(
        model_key="models.Book",
        object_pk="1",
        object_repr="Old",
        op="update",
        changes={"title": {"old": "Older", "new": "Old"}},
        snapshot={"title": "Old"},
        field_labels={"title": {"label": "Title", "type": "str"}},
    )
    action_id = await adapter.history.insert(action, [change])
    await DevadminAction.filter(id=action_id).update(created_at=datetime.now(UTC) - timedelta(days=400))
    return action_id


@pytest.fixture
async def books(db, author):
    dostoevsky = await Author.create(name="Fyodor Dostoevsky")
    penguin = await Publisher.create(name="Penguin")
    classic = await Tag.create(name="classic")
    russian = await Tag.create(name="russian")
    rows = [
        ("War and Peace", "978-0001", Decimal("25.00"), Status.published, date(1869, 1, 1), author, penguin),
        ("Anna Karenina", "978-0002", Decimal("20.00"), Status.published, date(1878, 1, 1), author, None),
        ("Crime and Punishment", "978-0003", Decimal("18.50"), Status.published, date(1866, 1, 1), dostoevsky, penguin),
        ("The Idiot", "978-0004", Decimal("15.00"), Status.draft, None, dostoevsky, None),
        ("Hadji Murat", "978-0005", Decimal("9.99"), Status.draft, None, author, penguin),
    ]
    created = []
    for title, isbn, price, status, published_on, writer, publisher in rows:
        created.append(
            await Book.create(
                title=title,
                isbn=isbn,
                price=price,
                status=status,
                published_on=published_on,
                author=writer,
                publisher=publisher,
            )
        )
    await created[0].tags.add(classic, russian)
    await created[2].tags.add(classic)
    return created


@pytest.fixture
async def many_authors(db):
    return [await Author.create(name=f"Author {number:02d}") for number in range(1, 26)]


async def _book(author: Author, number: int, publisher: Publisher | None = None) -> Book:
    return await Book.create(
        title=f"Book {number:02d}",
        isbn=f"isbn-{author.id}-{number:02d}",
        price=Decimal("10.00"),
        status=Status.draft,
        author=author,
        publisher=publisher,
    )


@pytest.fixture
async def author_with_30_books(db):
    writer = await Author.create(name="Prolific")
    for number in range(1, 31):
        await _book(writer, number)
    return writer


@pytest.fixture
async def author_with_books_and_reviews(db):
    writer = await Author.create(name="Reviewed")
    written = [await _book(writer, number) for number in range(1, 4)]
    await Review.create(body="Great", rating=5, book=written[0])
    await Review.create(body="Fine", rating=3, book=written[1])
    return writer


@pytest.fixture
async def publisher_with_book(db):
    house = await Publisher.create(name="Restricting House")
    await _book(await Author.create(name="Published"), 1, publisher=house)
    return house


@pytest.fixture
def make_config(adapter):
    def factory(**overrides) -> AdminConfig:
        values = {
            "adapter": adapter,
            "user_model": "models.Account",
            "login_field": "email",
            "password_field": "password_hash",
            "verify_password": lambda plain, hashed: hashed == "hash:" + plain,
            "secret_key": "test-secret-key-0123456789",
            "secure_cookies": False,
        }
        values.update(overrides)
        return AdminConfig(**values)

    return factory


@pytest.fixture
def config(make_config):
    return make_config()


@pytest.fixture
def make_site(db, make_config):
    def factory(overrides=None, **config_overrides) -> Site:
        built = Site(make_config(**config_overrides), overrides=overrides)
        built.build()
        return built

    return factory


@pytest.fixture
def site(make_site):
    return make_site()


@pytest.fixture
def site_with_overrides(make_site):
    return make_site(overrides={"models.Book": BookAdmin})


async def _account(email: str, password: str | None, is_superuser: bool):
    from tests.app.models import Account

    password_hash = None if password is None else "hash:" + password
    return await Account.create(email=email, password_hash=password_hash, is_superuser=is_superuser)


@pytest.fixture
async def superuser(db):
    return await _account("root@b.uz", "pw", True)


@pytest.fixture
async def plain_user(db):
    return await _account("user@b.uz", "pw", False)


@pytest.fixture
async def google_only_superuser(db):
    return await _account("google@b.uz", None, True)


PANEL_MOUNT = "/dev-admin"


@pytest.fixture(autouse=True)
def unbound_history_proxy():
    devadmin.history.bind(None)
    yield
    devadmin.history.bind(None)


def _set_session_cookie(client, user) -> None:
    from devadmin.auth import SESSION_COOKIE, SessionSigner, new_session, password_fingerprint

    config = client.devadmin.config
    signer = SessionSigner(config.secret_key, max_age=config.session_seconds)
    session = new_session(user.pk, password_fingerprint(config.secret_key, getattr(user, config.password_field)))
    client.cookies.set(SESSION_COOKIE, signer.dumps(session), domain="testserver.local", path=client.mount)


@pytest.fixture
async def make_client(db, make_config):
    import httpx
    from fastapi import FastAPI

    from devadmin import create_admin

    clients = []

    def factory(overrides=None, mount=PANEL_MOUNT, **config_overrides):
        devadmin.history.bind(None)
        admin = create_admin(make_config(**config_overrides))
        panel = admin.state.devadmin
        for key, admin_class in ({"models.Book": BookAdmin} if overrides is None else overrides).items():
            panel.site.register(key)(admin_class)
        host = FastAPI()
        host.mount(mount, admin)
        client = httpx.AsyncClient(
            transport=httpx.ASGITransport(app=host), base_url="http://testserver", follow_redirects=False
        )
        client.devadmin = panel
        client.mount = mount
        client.asgi_app = host
        clients.append(client)
        return client

    try:
        yield factory
    finally:
        for client in clients:
            await client.aclose()
        devadmin.history.bind(None)


@pytest.fixture
def client(make_client):
    return make_client()


@pytest.fixture
def make_logged_in(make_client, superuser):
    def factory(**overrides):
        client = make_client(**overrides)
        _set_session_cookie(client, superuser)
        return client

    return factory


@pytest.fixture
def logged_in(make_logged_in):
    return make_logged_in()


def csrf_of(client) -> str:
    from devadmin.auth import SESSION_COOKIE, SessionSigner

    config = client.devadmin.config
    session = SessionSigner(config.secret_key, max_age=config.session_seconds).loads(
        client.cookies.get(SESSION_COOKIE)
    )
    assert session is not None, "the client has no valid session cookie"
    return session.csrf


async def post_form(client, url, data):
    return await client.post(url, data={**data, "_csrf": csrf_of(client)})


async def login(client, email, password, next=None):
    import re

    query = {} if next is None else {"next": next}
    form = await client.get(f"{client.mount}/login", params=query)
    token = re.search(r'name="_csrf" value="([^"]+)"', form.text)[1]
    data = {"login": email, "password": password, "_csrf": token}
    if next is not None:
        data["next"] = next
    return await client.post(f"{client.mount}/login", data=data)


@pytest.fixture
async def other_book(db, author):
    return await Book.create(title="Other", isbn="2", price=2, status="draft", author=author)


@pytest.fixture
async def review(db, book):
    return await Review.create(body="Nice", rating=4, book=book)


_SENSITIVE_PATTERNS = ("password", "secret", "token", "hash")


def form_of(obj) -> dict[str, str]:
    from devadmin.core.forms import FormField, initial_values

    adapter = TortoiseAdapter()
    fields = [
        FormField(info=info, widget="", readonly=False)
        for info in adapter.describe(type(obj))
        if info.editable and not info.pk and not any(pattern in info.name.lower() for pattern in _SENSITIVE_PATTERNS)
    ]
    return initial_values(fields, adapter.to_dict(obj))


@pytest.fixture
async def make_kinds_logged_in(kinds_db, make_config):
    import httpx
    from fastapi import FastAPI

    from devadmin import create_admin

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
        client.asgi_app = host
        clients.append(client)
        _set_session_cookie(client, user)
        return client

    try:
        yield factory
    finally:
        for client in clients:
            await client.aclose()
        devadmin.history.bind(None)


@pytest.fixture(autouse=True)
def _forget_hidden_names():
    from devadmin.adapters.tortoise import introspect

    introspect._unnamed.clear()
    yield
    introspect._unnamed.clear()
