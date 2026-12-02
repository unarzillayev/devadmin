from devadmin import ModelAdmin, register


@register("models.Author")
class AuthorAdmin(ModelAdmin):
    list_display = ["id", "name"]
