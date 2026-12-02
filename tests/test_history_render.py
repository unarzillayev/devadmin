import pytest

from devadmin.adapters.base import FieldInfo, FieldType
from devadmin.history.records import ChangeRecord
from devadmin.history.render import printable_line, printable_text, render_change

PERSIAN = "می‌خواهم"
FAMILY = "\U0001f468‍\U0001f469‍\U0001f467"


def _field(name: str, kind: FieldType) -> FieldInfo:
    return FieldInfo(
        name=name,
        label=name.capitalize(),
        type=kind,
        nullable=True,
        pk=False,
        unique=False,
        editable=True,
        max_length=None,
        choices=None,
        has_default=False,
        relation=None,
        column=name,
    )


FIELDS = [_field("title", FieldType.STR), _field("author", FieldType.FK)]


def _change(changes, field_labels) -> ChangeRecord:
    return ChangeRecord(
        model_key="models.Book",
        object_pk="1",
        object_repr="Old",
        op="update",
        changes=changes,
        snapshot={},
        field_labels=field_labels,
    )


@pytest.mark.parametrize("text", [PERSIAN, FAMILY, f"{PERSIAN} {FAMILY}"])
def test_joiners_in_ordinary_text_come_through_unchanged(text):
    assert printable_line(text) == text
    assert printable_text(text) == text
    change = _change(
        {
            "title": {"old": text, "new": f"x{text}y"},
            "author": {"old": {"pk": 1, "repr": text}, "new": {"pk": 2, "repr": f"by {text}"}},
        },
        {"title": {"label": f"Title {text}", "type": "str"}, "author": {"label": "Author", "type": "fk"}},
    )
    title, author = render_change(change, FIELDS)
    assert (title.label, title.old, title.new) == (f"Title {text}", text, f"x{text}y")
    assert (author.old, author.new) == (f"{text} (#1)", f"by {text} (#2)")


@pytest.mark.parametrize(
    "character",
    [
        "​", "‎", "‏", "؜", "﻿",
        "‪", "‫", "‬", "‭", "‮", "⁦", "⁧", "⁨", "⁩",
        "\x00", "\x1b", "\x7f", "\x85", " ", " ",
    ],
    ids=lambda character: f"U+{ord(character):04X}",
)
def test_invisible_and_direction_characters_are_still_replaced(character):
    assert printable_line(f"a{character}b") == "a�b"
    assert printable_text(f"a{character}b") == "a�b"
    change = _change(
        {"title": {"old": f"x{character}y", "new": "ok"}, "author": {"old": None, "new": {"pk": 1, "repr": f"r{character}s"}}},
        {"title": {"label": "Title", "type": "str"}, "author": {"label": "Author", "type": "fk"}},
    )
    title, author = render_change(change, FIELDS)
    assert title.old == "x�y" and author.new == "r�s (#1)"


def test_values_keep_tab_newline_and_carriage_return_but_lines_do_not():
    assert printable_text("a\tb\nc\rd") == "a\tb\nc\rd"
    assert printable_line("a\tb\nc\rd") == "a�b�c�d"
