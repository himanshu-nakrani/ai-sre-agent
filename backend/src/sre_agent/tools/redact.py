"""Takes tokens, emails and payment fields out of telemetry text (SPEC §10).

Anyone who can make a service log something chooses the text these rules run on. So every repetition is
bounded or stops at the next separator, and no line can make the rules take quadratic time.

The patterns stick to what Python's and Rust's regular expressions have in common. Polars finds the few lines
that look suspicious, and only those are rewritten here.
"""

from __future__ import annotations

import re
from collections.abc import Callable, Mapping, Sequence
from typing import Any

import polars as pl

_MARK = "[redacted:"
_TOKEN, _EMAIL, _CARD, _PAYMENT = (f"{_MARK}{kind}]" for kind in ("token", "email", "card", "payment"))

# A telling name such as `password` or `cvv`, a separator, and then a quoted or a bare value.
_NAMED = (
    r"""(?P<name>(?i:%s)(?:\\*["'])?\s*[:=]\s*)"""
    r"""(?P<value>"(?:[^"\\]|\\.)*"?|'(?:[^'\\]|\\.)*'?|\\+"[^"\\]*"""
    r"""|(?i:(?:bearer|basic|digest)\s+)?[^\s"',;&)}\]\\]+)"""
)
_OF_A_TOKEN = _NAMED % (
    r"(?:password|passwd|pwd|secret|token|api[_-]?key|access[_-]?key(?:[_-]?id)?|private[_-]?key"
    r"|authorization|cookie|signature|session[_-]?id)(?:[_-]?(?:value|hash|key|string))?"
)
_OF_A_CARD = _NAMED % (
    r"card[_-]?(?:number|num|no|holder(?:[_-]?name)?)|cvv2?|cvc2?"
    r"|card[_-]?(?:security|verification)[_-]?(?:code|value)"
    r"|card[_-]?expir(?:y|ation|es)?(?:[_-]?(?:date|year|month))?"
    r"|iban|(?:account|routing)[_-]?number"
)
# These follow such a name when a line is about the secret and does not contain it.
_PLAIN = frozenset(
    "absent denied disabled empty expired failed false incorrect invalid missing nil none null required "  # noqa: SIM905
    "revoked true undefined unknown".split()
)


def _named(kind: str) -> Callable[[re.Match[str]], str]:
    def swap(m: re.Match[str]) -> str:
        secret = m["value"].strip("\\\"'")
        if not secret or secret.startswith(_MARK) or secret.lower().rstrip(".!") in _PLAIN:
            return m.group()
        return m["name"] + m["value"].replace(secret, kind, 1)

    return swap


def _bearer(m: re.Match[str]) -> str:
    scheme, token = m.group().split(maxsplit=1)
    return f"{scheme} {_TOKEN}" if any(c.isdigit() for c in token) else m.group()


def _login(m: re.Match[str]) -> str:
    scheme, rest = m.group().split("://", 1)
    return m.group() if rest.startswith(_MARK) else f"{scheme}://{_TOKEN}@"


def _card(m: re.Match[str]) -> str:
    before, after = m.string[: m.start()][-1:], m.string[m.end() : m.end() + 2]
    part_of_more = before in ("-", ".") or after[:1] == "-" or (after[:1] == "." and after[1:].isdigit())
    digits = [int(c) for c in m.group() if c.isdigit()]
    if part_of_more or digits[0] not in range(2, 7) or not _checks_out(digits):
        return m.group()
    return _CARD


def _checks_out(digits: list[int]) -> bool:
    """The check digit every card number ends in (Luhn)."""
    doubled = [sum(divmod(2 * d, 10)) for d in digits[-2::-2]]
    return (sum(digits[-1::-2]) + sum(doubled)) % 10 == 0


_RULES: Sequence[tuple[str, str | Callable[[re.Match[str]], str]]] = (
    (r"-----BEGIN [A-Z ]{0,40}PRIVATE KEY-----(?s:.*?)(?:-----END [A-Z ]{0,40}PRIVATE KEY-----|$)", _TOKEN),
    (r"""[A-Za-z][A-Za-z0-9+.-]{0,20}://[^\s/@:"']{0,256}:[^\s/@"']{1,512}@""", _login),
    (_OF_A_CARD, _named(_PAYMENT)),
    (_OF_A_TOKEN, _named(_TOKEN)),
    (r"\b(?i:bearer)\s+[A-Za-z0-9._~+/=-]{12,}", _bearer),
    (r"\beyJ[A-Za-z0-9_-]{6,1024}\.[A-Za-z0-9_-]{6,8192}(?:\.[A-Za-z0-9_-]{1,2048})?", _TOKEN),
    (
        r"\b(?:sk-[A-Za-z0-9_-]{20,}|[rs]k_(?:live|test)_[A-Za-z0-9]{10,}|gh[pousr]_[A-Za-z0-9]{20,}"
        r"|github_pat_[A-Za-z0-9_]{20,}|glpat-[A-Za-z0-9_-]{16,}|xox[abeoprs]-[A-Za-z0-9-]{10,}"
        r"|npm_[A-Za-z0-9]{30,}|hf_[A-Za-z0-9]{30,}|AIza[A-Za-z0-9_-]{30,}|sre_[0-9a-f]{12}_[A-Za-z0-9_-]{20,}"
        r"|(?:AKIA|ASIA)[0-9A-Z]{16}\b)",
        _TOKEN,
    ),
    (r"[A-Za-z0-9._%+-]{1,64}(?:@|%40)(?:[A-Za-z0-9-]{1,63}\.){1,8}[A-Za-z]{2,24}\b", _EMAIL),
    (
        r"\b(?:[0-9]{13,19}|[0-9]{4}[ -][0-9]{4}[ -][0-9]{4}[ -][0-9]{1,7}"
        r"|[0-9]{4}[ -][0-9]{6}[ -][0-9]{4,5})\b",
        _card,
    ),
)
_COMPILED = tuple((re.compile(pattern), swap) for pattern, swap in _RULES)


def redact(text: str) -> str:
    """Replace every secret with a placeholder that names its kind, such as ``[redacted:email]``."""
    for pattern, swap in _COMPILED:
        text = pattern.sub(swap, text)
    return text


def redact_columns(frame: pl.DataFrame, columns: Sequence[str]) -> pl.DataFrame:
    """``redact`` every text in these columns."""
    changed: list[pl.Expr] = []
    for name in columns:
        text = pl.col(name)
        suspicious = pl.any_horizontal(text.str.contains(pattern) for pattern, _ in _RULES)
        suspects = frame.select(text.unique()).filter(suspicious).to_series()
        swaps = {old: new for old in suspects if (new := redact(old)) != old}
        if swaps:
            changed.append(text.replace(swaps))
    return frame.with_columns(changed) if changed else frame


def is_redacted(value: Any) -> bool:
    """Whether a placeholder occurs anywhere in a text or in nested lists and mappings of texts."""
    if isinstance(value, str):
        return _MARK in value
    if isinstance(value, Mapping):
        return any(is_redacted(item) for item in value.values())
    return isinstance(value, Sequence) and any(is_redacted(item) for item in value)
