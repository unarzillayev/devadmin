from enum import Enum, IntEnum

from tortoise import fields
from tortoise.models import Model


class Level(IntEnum):
    low = 1
    high = 2


class Document(Model):
    id = fields.IntField(primary_key=True)
    title = fields.CharField(max_length=50, unique=True)
    meta = fields.JSONField(null=True)
    extra = fields.JSONField(null=True)
    settings = fields.JSONField(default="{}")


class Gadget(Model):
    id = fields.UUIDField(primary_key=True)
    code = fields.CharField(max_length=10, unique=True)
    count = fields.IntField(default=0)
    big = fields.BigIntField(null=True)
    small = fields.SmallIntField(null=True)
    ratio = fields.FloatField(null=True)
    happened_at = fields.DatetimeField(null=True)
    at_time = fields.TimeField(null=True)
    created_at = fields.DatetimeField(auto_now_add=True)
    updated_at = fields.DatetimeField(auto_now=True)
    level = fields.IntEnumField(Level, null=True)
    duration = fields.TimeDeltaField(null=True)
    blob = fields.BinaryField(null=True)
    owner = fields.OneToOneField(
        "kinds.CharKey", related_name="gadget", null=True, on_delete=fields.SET_NULL, source_field="owner_ref"
    )


class CharKey(Model):
    code = fields.CharField(max_length=10, primary_key=True)


class Sticker(Model):
    id = fields.IntField(primary_key=True)
    gadget = fields.ForeignKeyField(
        "kinds.Gadget", related_name="stickers", to_field="code", on_delete=fields.CASCADE
    )


class Pairing(Model):
    id = fields.IntField(primary_key=True)
    left = fields.ForeignKeyField("kinds.Gadget", related_name="left_pairings", on_delete=fields.CASCADE)
    right = fields.ForeignKeyField(
        "kinds.Gadget", related_name="right_pairings", to_field="code", on_delete=fields.CASCADE
    )


class Profile(Model):
    gadget = fields.OneToOneField(
        "kinds.Gadget", related_name="profile", primary_key=True, on_delete=fields.CASCADE
    )
    note = fields.CharField(max_length=50, null=True)


class SmallKey(Model):
    id = fields.SmallIntField(primary_key=True)


class BigKey(Model):
    id = fields.BigIntField(primary_key=True)


class Node(Model):
    id = fields.IntField(primary_key=True)
    name = fields.CharField(max_length=50)
    parent = fields.ForeignKeyField("kinds.Node", related_name="children", null=True, on_delete=fields.CASCADE)
    guard = fields.ForeignKeyField("kinds.Node", related_name="guarded_nodes", null=True, on_delete=fields.RESTRICT)
    hold = fields.ForeignKeyField("kinds.Node", related_name="held_nodes", null=True, on_delete=fields.NO_ACTION)


class Link(Model):
    id = fields.IntField(primary_key=True)
    source = fields.ForeignKeyField("kinds.Node", related_name="outgoing", null=True, on_delete=fields.CASCADE)
    target = fields.ForeignKeyField("kinds.Node", related_name="incoming", null=True, on_delete=fields.SET_NULL)
    reset = fields.ForeignKeyField("kinds.Node", related_name="reset_links", null=True, on_delete=fields.SET_DEFAULT)
    guard = fields.ForeignKeyField("kinds.Node", related_name="guarded_links", null=True, on_delete=fields.RESTRICT)
    hold = fields.ForeignKeyField("kinds.Node", related_name="held_links", null=True, on_delete=fields.NO_ACTION)
    loose = fields.ForeignKeyField(
        "kinds.Node", related_name="loose_links", null=True, on_delete=fields.CASCADE, db_constraint=False
    )


class Chain(Model):
    id = fields.BigIntField(primary_key=True)
    name = fields.CharField(max_length=50)
    parent = fields.ForeignKeyField("kinds.Chain", related_name="children", null=True, on_delete=fields.CASCADE)


class Preset(Model):
    id = fields.IntField(primary_key=True)
    state = fields.CharField(max_length=20, default="pending")
    level = fields.IntEnumField(Level, default=Level.high)
    enabled = fields.BooleanField(default=True)
    serial = fields.IntField(default=int)
    note = fields.CharField(max_length=20)


class Pointer(Model):
    id = fields.IntField(primary_key=True)
    prof = fields.ForeignKeyField("kinds.Profile", related_name="pointers", null=True, on_delete=fields.CASCADE)


class Wide(Model):
    id = fields.IntField(primary_key=True)
    whole = fields.DecimalField(max_digits=30, decimal_places=0, null=True)
    fine = fields.DecimalField(max_digits=40, decimal_places=2, null=True)


class Slot(Model):
    id = fields.IntField(primary_key=True)
    code = fields.CharField(max_length=20)
    full_code = fields.CharField(max_length=40, default="")
    meta = fields.JSONField(null=True)
    extra = fields.JSONField(null=True)

    async def save(self, *args, **kwargs):
        self.full_code = f"SLOT-{self.code}"
        await super().save(*args, **kwargs)


class LabelledBase(Model):
    async def save(self, *args, **kwargs):
        self.label = self.name.upper()
        await super().save(*args, **kwargs)

    class Meta:
        abstract = True


class Badge(LabelledBase):
    id = fields.IntField(primary_key=True)
    name = fields.CharField(max_length=20)
    label = fields.CharField(max_length=20, default="")


class Mirror(Model):
    id = fields.IntField(primary_key=True)
    note = fields.CharField(max_length=20, default="")
    profile = fields.OneToOneField("kinds.Profile", related_name="mirror", null=True, on_delete=fields.CASCADE)


class Graft(Model):
    gadget = fields.OneToOneField("kinds.Gadget", related_name="graft", primary_key=True, on_delete=fields.CASCADE)
    parent = fields.ForeignKeyField("kinds.Graft", related_name="children", null=True, on_delete=fields.CASCADE)


class Shelf(Model):
    id = fields.IntField(primary_key=True)
    name = fields.CharField(max_length=20, default="")
    gadgets = fields.ManyToManyField("kinds.Gadget", related_name="shelves")
    keys = fields.ManyToManyField("kinds.CharKey", related_name="shelves")


class Crate(Model):
    id = fields.IntField(primary_key=True)
    name = fields.CharField(max_length=20, default="")
    kept = fields.ManyToManyField("kinds.CharKey", related_name="kept_crates", through="crate_kept")
    held = fields.ManyToManyField(
        "kinds.CharKey", related_name="held_crates", through="crate_held", on_delete=fields.RESTRICT
    )
    loose = fields.ManyToManyField(
        "kinds.CharKey", related_name="loose_crates", through="crate_loose", db_constraint=False
    )


class Peer(Model):
    id = fields.IntField(primary_key=True)
    name = fields.CharField(max_length=20, default="")
    friends = fields.ManyToManyField(
        "kinds.Peer",
        related_name="friend_of",
        through="peer_friendship",
        forward_key="friend_ref",
        backward_key="peer_ref",
    )

    def __str__(self) -> str:
        return self.name or f"peer {self.id}"


class Shade(str, Enum):
    red = "red"


class Headline(Model):
    id = fields.IntField(primary_key=True)
    name = fields.CharField(max_length=20, null=True)
    title = fields.CharField(max_length=20, default="")
    code = fields.CharEnumField(Shade, null=True)
    label = fields.CharField(max_length=20, default="")


class Signed(Model):
    id = fields.IntField(primary_key=True)
    name = fields.CharField(max_length=20, default="")

    def __str__(self) -> str:
        return f"signed {self.id}"
