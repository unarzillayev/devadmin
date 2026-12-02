from devadmin import ModelAdmin, register


@register("models.Book")
class PackageBookAdmin(ModelAdmin):
    list_display = ["id", "title"]
