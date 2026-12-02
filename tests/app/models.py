from enum import Enum

from tortoise import fields
from tortoise.models import Model


class Status(str, Enum):
    draft = "draft"
    published = "published"


class Account(Model):
    id = fields.IntField(primary_key=True)
    email = fields.CharField(max_length=255, unique=True)
    password_hash = fields.CharField(max_length=255, null=True)
    is_superuser = fields.BooleanField(default=False)
    is_active = fields.BooleanField(default=True)
    api_token = fields.CharField(max_length=64, null=True)

    def __str__(self) -> str:
        return self.email


class Publisher(Model):
    id = fields.IntField(primary_key=True)
    name = fields.CharField(max_length=255)

    def __str__(self) -> str:
        return self.name


class Author(Model):
    id = fields.IntField(primary_key=True)
    name = fields.CharField(max_length=255)
    bio = fields.TextField(null=True)

    def __str__(self) -> str:
        return self.name


class Book(Model):
    id = fields.IntField(primary_key=True)
    title = fields.CharField(max_length=255)
    isbn = fields.CharField(max_length=20, unique=True)
    price = fields.DecimalField(max_digits=10, decimal_places=2)
    status = fields.CharEnumField(Status)
    published_on = fields.DateField(null=True)
    meta = fields.JSONField(null=True)
    author = fields.ForeignKeyField("models.Author", related_name="books", on_delete=fields.CASCADE)
    publisher = fields.ForeignKeyField(
        "models.Publisher", related_name="books", on_delete=fields.RESTRICT, null=True
    )
    tags = fields.ManyToManyField("models.Tag", related_name="books")

    def __str__(self) -> str:
        return self.title


class Review(Model):
    id = fields.IntField(primary_key=True)
    body = fields.TextField()
    rating = fields.IntField()
    book = fields.ForeignKeyField("models.Book", related_name="reviews", on_delete=fields.SET_NULL, null=True)


class Tag(Model):
    id = fields.IntField(primary_key=True)
    name = fields.CharField(max_length=255)

    def __str__(self) -> str:
        return self.name
