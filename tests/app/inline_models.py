import uuid

from tortoise import fields
from tortoise.models import Model


class Basket(Model):
    id = fields.IntField(primary_key=True)
    name = fields.CharField(max_length=50)
    note = fields.CharField(max_length=50, default="")
    ref = fields.CharField(max_length=20, null=True, unique=True)
    marks = fields.ManyToManyField("inl.Mark", related_name="baskets")

    def __str__(self) -> str:
        return self.name


class Mark(Model):
    id = fields.IntField(primary_key=True)
    name = fields.CharField(max_length=50)

    def __str__(self) -> str:
        return self.name


class Item(Model):
    id = fields.UUIDField(primary_key=True, default=uuid.uuid4)
    basket = fields.ForeignKeyField("inl.Basket", related_name="items", on_delete=fields.CASCADE)
    name = fields.CharField(max_length=50)
    qty = fields.IntField(default=1)
    done = fields.BooleanField(default=False)
    secret_code = fields.CharField(max_length=20, null=True)
    comment = fields.TextField(null=True)
    blob = fields.BinaryField(null=True)
    marks = fields.ManyToManyField("inl.Mark", related_name="items")

    def __str__(self) -> str:
        return self.name


class Part(Model):
    id = fields.IntField(primary_key=True)
    item = fields.ForeignKeyField("inl.Item", related_name="parts", on_delete=fields.CASCADE)
    name = fields.CharField(max_length=50)


class Line(Model):
    code = fields.CharField(max_length=20, primary_key=True)
    basket = fields.ForeignKeyField("inl.Basket", related_name="lines", on_delete=fields.CASCADE)
    label = fields.CharField(max_length=50)

    def __str__(self) -> str:
        return self.label


class Transfer(Model):
    id = fields.IntField(primary_key=True)
    source = fields.ForeignKeyField("inl.Basket", related_name="outgoing", on_delete=fields.CASCADE)
    target = fields.ForeignKeyField("inl.Basket", related_name="incoming", on_delete=fields.CASCADE)
    amount = fields.IntField()

    def __str__(self) -> str:
        return f"transfer {self.amount}"


class Category(Model):
    id = fields.IntField(primary_key=True)
    name = fields.CharField(max_length=50)
    parent = fields.ForeignKeyField("inl.Category", related_name="children", null=True, on_delete=fields.CASCADE)

    def __str__(self) -> str:
        return self.name


class Detail(Model):
    id = fields.IntField(primary_key=True)
    basket = fields.OneToOneField("inl.Basket", related_name="detail", on_delete=fields.CASCADE)
    text = fields.CharField(max_length=50)
    item = fields.ForeignKeyField("inl.Item", related_name="details", null=True, on_delete=fields.SET_NULL)


class Slip(Model):
    id = fields.IntField(primary_key=True)
    basket = fields.ForeignKeyField(
        "inl.Basket", related_name="slips", to_field="ref", null=True, on_delete=fields.CASCADE
    )
    text = fields.CharField(max_length=50)


class Flag(Model):
    id = fields.IntField(primary_key=True)
    basket = fields.ForeignKeyField("inl.Basket", related_name="flags", on_delete=fields.CASCADE)
    enabled = fields.BooleanField(default=True)

    class Meta:
        indexes = (("basket", "enabled"),)


class Ticket(Model):
    id = fields.IntField(primary_key=True)
    basket = fields.ForeignKeyField("inl.Basket", related_name="tickets", on_delete=fields.CASCADE)
    code = fields.CharField(max_length=20)
    token = fields.CharField(max_length=40)


class Stamp(Model):
    id = fields.IntField(primary_key=True)
    basket = fields.ForeignKeyField("inl.Basket", related_name="stamps", on_delete=fields.CASCADE, db_index=True)
    code = fields.CharField(max_length=20)
    serial = fields.CharField(max_length=40)

    async def save(self, *args, **kwargs):
        if not self.serial:
            self.serial = f"S-{self.code}"
        await super().save(*args, **kwargs)
