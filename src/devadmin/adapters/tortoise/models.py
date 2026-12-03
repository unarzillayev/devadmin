import json
from typing import Any

from tortoise import fields
from tortoise.models import Model


class Unreadable:
    pass


UNREADABLE = Unreadable()


def read_json(text: str | bytes) -> Any:
    try:
        return json.loads(text)
    except (ValueError, RecursionError):
        return UNREADABLE


class DevadminAction(Model):
    id = fields.BigIntField(primary_key=True)
    created_at = fields.DatetimeField(auto_now_add=True, db_index=True)
    actor_id = fields.CharField(max_length=64, null=True)
    actor_repr = fields.CharField(max_length=255)
    kind = fields.CharField(max_length=16)
    summary = fields.TextField()
    source = fields.CharField(max_length=8)
    ip = fields.CharField(max_length=45, null=True)
    meta = fields.JSONField(decoder=read_json)

    class Meta:
        table = "devadmin_action"
        indexes = (("actor_id", "created_at"),)


class DevadminChange(Model):
    id = fields.BigIntField(primary_key=True)
    action_id = fields.BigIntField(db_index=True)
    model_key = fields.CharField(max_length=255)
    object_pk = fields.CharField(max_length=255)
    object_repr = fields.CharField(max_length=255)
    op = fields.CharField(max_length=8)
    changes = fields.JSONField(decoder=read_json)
    snapshot = fields.JSONField(decoder=read_json)
    field_labels = fields.JSONField(decoder=read_json)

    class Meta:
        table = "devadmin_change"
        indexes = (("model_key", "object_pk", "id"),)
