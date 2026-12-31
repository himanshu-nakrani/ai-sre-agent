"""Text and names that somebody else chose (SPEC §10: evidence is quoted and bounded)."""

from __future__ import annotations

import pytest

from sre_agent.evidence.words import MAX_EXAMPLE, named, quoted


@pytest.mark.parametrize(
    ("text", "shown"),
    [
        ("Invalid token", '"Invalid token"'),
        ('a" said the "log', "\"a' said the 'log\""),
        ("one\n\ttwo   three", '"one two three"'),
        ("nul\x00 bell\x07", '"nul bell"'),
        ("left \u202etfel\u202c zero\u200bwidth", '"left tfel zero width"'),
        ("café 決済 失敗", '"café 決済 失敗"'),
        (None, '""'),
    ],
)
def test_foreign_text_stays_inside_its_quotes(text: str | None, shown: str) -> None:
    assert quoted(text) == shown


def test_foreign_text_is_cut_to_a_readable_length() -> None:
    assert quoted("x" * MAX_EXAMPLE) == f'"{"x" * MAX_EXAMPLE}"'
    cut = quoted("x" * (MAX_EXAMPLE + 1))
    assert cut == f'"{"x" * (MAX_EXAMPLE - 1)}…"'


@pytest.mark.parametrize(
    "name", ["payment:50051", "POST /checkout", "/oteldemo.CartService/AddItem", "2.0.1-rc1", "14"]
)
def test_a_name_is_shown_as_it_is(name: str) -> None:
    assert named(name) == name


@pytest.mark.parametrize(
    "name",
    [
        "cart is to blame",
        "Restart payment",
        'v2"',
        "v2\n",
        "a\u202eb",
        "GET /cart now",
        "",
        "x" * 101,
    ],
)
def test_what_could_be_read_as_a_sentence_is_quoted(name: str) -> None:
    assert named(name) == quoted(name)
