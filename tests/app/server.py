import tempfile
from collections.abc import AsyncIterator
from contextlib import asynccontextmanager
from datetime import date, timedelta
from decimal import Decimal
from pathlib import Path

from fastapi import FastAPI
from tortoise import Tortoise, connections

from devadmin import AdminConfig, Inline, ModelAdmin, create_admin
from devadmin.adapters.tortoise import TortoiseAdapter
from tests.app.admin import BookAdmin
from tests.app.models import Account, Author, Book, Publisher, Review, Status, Tag

DATABASE = Path(tempfile.gettempdir()) / "devadmin-dev.sqlite3"
MODULES = {"models": ["tests.app.models", "devadmin.adapters.tortoise.models"]}

admin = create_admin(
    AdminConfig(
        adapter=TortoiseAdapter(),
        user_model="models.Account",
        login_field="email",
        password_field="password_hash",
        verify_password=lambda plain, hashed: hashed == "hash:" + plain,
        secret_key="dev-server-secret-key-0123456789",
        secure_cookies=False,
        read_only_models=["models.Review"],
        title="devadmin · dev server",
        timezone="Asia/Tashkent",
    )
)


class ReviewInline(Inline):
    model = "models.Review"
    fields = ["rating", "body"]
    extra = 0


class DemoBookAdmin(BookAdmin):
    list_filter = ["status", "author"]
    inlines = [ReviewInline]


admin.state.devadmin.site.register("models.Book")(DemoBookAdmin)


class BookInline(Inline):
    model = "models.Book"
    fields = ["title", "isbn", "price", "status", "published_on", "publisher"]
    ordering = ["title"]


class AuthorAdmin(ModelAdmin):
    search_fields = ["=id", "name"]
    inlines = [BookInline]


admin.state.devadmin.site.register("models.Author")(AuthorAdmin)


class PublisherAdmin(ModelAdmin):
    label = "Publishing house"


admin.state.devadmin.site.register("models.Publisher")(PublisherAdmin)


class TagAdmin(ModelAdmin):
    search_fields = ["=id", "name"]


admin.state.devadmin.site.register("models.Tag")(TagAdmin)


async def _seed() -> None:
    await Account.create(email="root@b.uz", password_hash="hash:pw", is_superuser=True)
    await Account.create(email="user@b.uz", password_hash="hash:pw")
    penguin = await Publisher.create(name="Penguin")
    await Publisher.create(name="<b>bold</b> & co")
    tags = [await Tag.create(name=name) for name in ("classic", "russian", "poetry", "drama")]
    authors = [await Author.create(name=f"Author {number:02d}", bio="Writes books.") for number in range(1, 31)]
    authors.append(await Author.create(name="<b>bold</b> & co"))
    for number in range(1, 121):
        book = await Book.create(
            title=f"Book {number:03d}",
            isbn=f"978-{number:05d}",
            price=Decimal(number % 40) + Decimal("0.99"),
            status=Status.published if number % 3 else Status.draft,
            published_on=date(1900, 1, 1) + timedelta(days=number * 97) if number % 4 else None,
            author=authors[number % len(authors)],
            publisher=penguin if number % 2 else None,
        )
        await book.tags.add(tags[number % len(tags)])
        if number % 5 == 0:
            await Review.create(body=f"Review of book {number}", rating=number % 5 + 1, book=book)
    await Book.create(
        title="A very long title " + ("that keeps going " * 20)[:230],
        isbn="978-long",
        price=Decimal("12.00"),
        status=Status.published,
        author=authors[0],
    )
    await Book.create(
        title="<b>bold</b> & co", isbn="978-markup", price=Decimal("5.00"), status=Status.draft, author=authors[-1]
    )
    prolific = await Author.create(name="Prolific Author", bio="Has a long cascade.")
    for number in range(1, 131):
        book = await Book.create(
            title=f"Prolific {number:03d}",
            isbn=f"979-{number:05d}",
            price=Decimal("3.50"),
            status=Status.draft,
            author=prolific,
        )
        if number % 10 == 0:
            await Review.create(body=f"Review of prolific {number}", rating=4, book=book)


def _remove_database() -> None:
    for suffix in ("", "-journal", "-wal", "-shm"):
        DATABASE.with_name(DATABASE.name + suffix).unlink(missing_ok=True)


@asynccontextmanager
async def lifespan(app: FastAPI) -> AsyncIterator[None]:
    _remove_database()
    try:
        await Tortoise.init(db_url=f"sqlite://{DATABASE}", modules=MODULES)
        await Tortoise.generate_schemas()
        await _seed()
        await admin.state.devadmin.ready()
        yield
    finally:
        await connections.close_all()
        _remove_database()


app = FastAPI(lifespan=lifespan)
app.mount("/dev-admin", admin)
