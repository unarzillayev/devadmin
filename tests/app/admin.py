from tortoise.transactions import in_transaction

from devadmin import ModelAdmin, action, display
from tests.app.models import Book, Status


class BookAdmin(ModelAdmin):
    list_display = ["id", "title", "author__name", "is_cheap"]
    search_fields = ["=id", "^isbn", "title"]
    list_filter = ["status"]

    @display(label="Cheap", boolean=True)
    def is_cheap(self, obj):
        return obj.price < 10


class BookAdminWithPublish(BookAdmin):
    actions = ["publish"]

    @action(description="Publish selected books")
    async def publish(self, request, objects):
        async with in_transaction():
            for obj in objects:
                await Book.filter(id=obj.id).update(status=Status.published)


class BookAdminWithFailingAction(BookAdmin):
    actions = ["explode"]

    @action(description="Explode")
    async def explode(self, request, objects):
        raise RuntimeError("boom")
