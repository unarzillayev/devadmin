from devadmin import ModelAdmin, register


@register("models.Publisher")
class PublisherAdmin(ModelAdmin):
    list_display = ["id", "name"]
