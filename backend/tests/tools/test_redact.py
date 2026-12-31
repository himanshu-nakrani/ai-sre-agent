"""SPEC §10: tokens, emails and payment fields are gone before anything is stored or shown to a model."""

from __future__ import annotations

import time

import polars as pl
import pytest
from hypothesis import given, settings
from hypothesis import strategies as st

from sre_agent.tools.redact import is_redacted, redact, redact_columns

JWT = "eyJhbGciOiJIUzI1NiJ9.eyJzdWIiOiIxMjM0NTY3ODkwIn0.dozjgNryP4J3jVmNHl0w5N_XgL0n3I9PlFUP0THsR8U"
CARD = "4432-8015-6152-0454"  # the demo shop's test card

CHANGED = [
    (
        "A request to send order confirmation email to someone@example.com has been received.",
        "A request to send order confirmation email to [redacted:email] has been received.",
    ),
    ("GET /users/first.last%40example.co.uk/cart", "GET /users/[redacted:email]/cart"),
    (f"charging {CARD} for 12 USD", "charging [redacted:card] for 12 USD"),
    ("card 4432 8015 6152 0454 declined", "card [redacted:card] declined"),
    ("pan=4432801561520454;", "pan=[redacted:card];"),
    ("amex 3782 822463 10005", "amex [redacted:card]"),
    # The demo shop's own line. The amount is evidence and stays.
    (
        'PaymentService#Charge invoked with request {"amount":{"currency_code":"EUR","units":"746"},'
        f'"credit_card":{{"credit_card_number":"{CARD}","credit_card_cvv":672,'
        '"credit_card_expiration_year":2039,"credit_card_expiration_month":1}}',
        'PaymentService#Charge invoked with request {"amount":{"currency_code":"EUR","units":"746"},'
        '"credit_card":{"credit_card_number":"[redacted:payment]","credit_card_cvv":[redacted:payment],'
        '"credit_card_expiration_year":[redacted:payment],"credit_card_expiration_month":[redacted:payment]}}',
    ),
    (
        'credit_card:{credit_card_number:"4432" credit_card_cvv:672}',
        'credit_card:{credit_card_number:"[redacted:payment]" credit_card_cvv:[redacted:payment]}',
    ),
    ("creditCardNumber: '4432', creditCardCvv: 672", None),
    (f"Authorization: Bearer {JWT}", "Authorization: [redacted:token]"),
    ("authorization=Basic dXNlcjpwYXNz rest", "authorization=[redacted:token] rest"),
    (f"sent Bearer {JWT} upstream", "sent Bearer [redacted:token] upstream"),
    (f"cookie jar had {JWT}", "cookie jar had [redacted:token]"),
    ("password=hunter2 user=bob", "password=[redacted:token] user=bob"),
    (
        '{"db_password": "two words, one \\" quote", "user": "bob"}',
        '{"db_password": "[redacted:token]", "user": "bob"}',
    ),
    (r"{\"api_key\":\"abc123\",\"user\":\"bob\"}", r"{\"api_key\":\"[redacted:token]\",\"user\":\"bob\"}"),
    ("AWS_SECRET_ACCESS_KEY=wJalrXUtnFEMI/K7MDENG", "AWS_SECRET_ACCESS_KEY=[redacted:token]"),
    ("X-Api-Key: 9f8e7d", "X-Api-Key: [redacted:token]"),
    ("GET /cb?access_token=abc123&page=2", "GET /cb?access_token=[redacted:token]&page=2"),
    (
        "GET /o?X-Amz-Signature=deadbeef&X-Amz-Date=20260101",
        "GET /o?X-Amz-Signature=[redacted:token]&X-Amz-Date=20260101",
    ),
    ("dial postgres://app:s3cr3t@db:5432/shop", "dial postgres://[redacted:token]@db:5432/shop"),
    ("redis://:s3cr3t@valkey:6379", "redis://[redacted:token]@valkey:6379"),
    ("using AKIAIOSFODNN7EXAMPLE now", "using [redacted:token] now"),
    ("key ghp_abcdefghijklmnopqrstuvwxyz0123456789", "key [redacted:token]"),
    ("key sk-proj-abcdefghijklmnopqrstuvwx", "key [redacted:token]"),
    ("key sre_0123456789ab_abcdefghijklmnopqrstuvwxyz0123456789ABCDEFG", "key [redacted:token]"),
    (
        "-----BEGIN RSA PRIVATE KEY-----\nMIIEow\nIBAAK\n-----END RSA PRIVATE KEY-----\nafter",
        "[redacted:token]\nafter",
    ),
    ("-----BEGIN PRIVATE KEY-----\nMIIEow cut off", "[redacted:token]"),
]

KEPT = [
    # The two messages that tell the worked pair apart (SPEC §3.2).
    "Payment request failed. Invalid token. demo.user_context.loyalty_level=gold",
    "failed to charge card: could not charge the card: rpc error: code = Unavailable desc = dial tcp: "
    "lookup badAddress: no such host",
    "Transaction processed: visa ending 0454 Amount: EUR746.209641764",
    "order b9e23f88-42c4-04b3-96ff-d2becff15de4 placed",
    "trace 4bf92f3577b34da6a3ce929d0e0e4736 span 00f067aa0ba902b7",
    "id 44328015-6152-0454-4432-801561520454",  # a UUID made of digits
    "at 1700000040123456 ns 1700000040123456789",
    "card 4432-8015-6152-0455 has a wrong check digit",
    "4432801561520454.25 is an amount",
    "dial tcp 10.0.12.7:50051: connect: connection refused",
    "http://payment:50051/oteldemo.PaymentService/Charge",
    "token expired; token: expired; password: incorrect; authorization: denied",
    "prompt_tokens: 512, token_count=42",
    "Bearer authentication is required",
    "node_modules/express@4.18.2/lib/router.js",
    "com.shop.Cart@1a2b3c4d",
    "user_id=6f1e currency=USD",
    "",
]


@pytest.mark.parametrize(("line", "expected"), CHANGED)
def test_secrets_are_replaced_and_the_rest_is_kept(line: str, expected: str | None) -> None:
    done = redact(line)
    if expected is None:
        assert "4432" not in done
        assert "672" not in done
    else:
        assert done == expected
    assert is_redacted(done)


@pytest.mark.parametrize("line", KEPT)
def test_evidence_is_not_mistaken_for_a_secret(line: str) -> None:
    assert redact(line) == line
    assert not is_redacted(line)


@pytest.mark.parametrize("line", [line for line, _ in CHANGED])
def test_doing_it_twice_changes_nothing_more(line: str) -> None:
    assert redact(redact(line)) == redact(line)


def test_columns_are_redacted_row_by_row_and_nulls_stay_null() -> None:
    lines = [line for line, _ in CHANGED] + KEPT + [None]
    frame = pl.DataFrame({"message": lines, "service": ["web"] * len(lines), "n": range(len(lines))})
    done = redact_columns(frame, ["message", "service"])
    assert done["message"].to_list() == [None if line is None else redact(line) for line in lines]
    assert done.drop("message").equals(frame.drop("message"))


def test_a_frame_without_secrets_is_returned_as_it_is() -> None:
    frame = pl.DataFrame({"message": KEPT})
    assert redact_columns(frame, ["message"]) is frame
    empty = pl.DataFrame({"message": []}, schema={"message": pl.String})
    assert redact_columns(empty, ["message"]) is empty


PIECES = st.sampled_from(
    [line for line, _ in CHANGED]
    + KEPT
    + [
        "password",
        "token",
        "=",
        ":",
        '"',
        "'",
        "\\",
        " ",
        "\n",
        "@",
        ".com",
        "4432",
        "-",
        "8015",
        "eyJ",
        "é",
        "٣",
    ]
)


@settings(max_examples=300, deadline=None)
@given(st.lists(PIECES, max_size=8).map("".join))
def test_the_quick_filter_never_skips_a_line_the_rules_would_change(line: str) -> None:
    """Polars picks the lines, Python rewrites them. The two engines must agree on what is suspicious."""
    frame = pl.DataFrame({"message": [line]})
    assert redact_columns(frame, ["message"])["message"][0] == redact(line)


@pytest.mark.parametrize(
    "piece",
    [
        "a",
        "a.",
        "9",
        "4432-",
        "-eyJ-",
        "eyJ",
        "password ",
        "password=",
        'password="',
        "@a.",
        "a@",
        "://",
        "a:b",
        "\\",
        " ",
        "Bearer ",
        "sk-",
        "-----BEGIN ",
    ],
)
def test_no_line_can_stall_the_rules(piece: str) -> None:
    """Whoever can write a log line chooses its shape, so the time must not grow with its square."""
    line = piece * (200_000 // len(piece))
    began = time.thread_time()  # on a busy machine the clock on the wall would say more about the others
    redact(line)
    assert time.thread_time() - began < 2.0


def test_a_placeholder_is_found_wherever_it_is() -> None:
    assert is_redacted({"failures": [{"message": "to [redacted:email]"}]})
    assert is_redacted(("summary", {"example": redact("to a@b.io")}))
    assert not is_redacted({"failures": [{"message": None, "count": 3}], "redacted": "no"})
