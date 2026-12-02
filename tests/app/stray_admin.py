from devadmin import ModelAdmin, register


@register("models.Tag")
class StrayTagAdmin(ModelAdmin):
    list_display = ["name"]


@register("models.Nope")
class StrayNopeAdmin(ModelAdmin):
    pass
