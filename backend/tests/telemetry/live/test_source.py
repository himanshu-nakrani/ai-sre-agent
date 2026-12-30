"""How a live source is asked. Anything but a whole answer is a source that failed, and says so."""

from __future__ import annotations

import asyncio
from pathlib import Path
from typing import Any

import httpx
import pytest
from pydantic import ValidationError

from sre_agent.telemetry.backend import SourceUnavailable
from sre_agent.telemetry.live import source as module
from sre_agent.telemetry.live.source import Answer, Refusal, SourceSettings, each
from tests.telemetry.live.sources import Fake, always


class Count(Answer):
    count: int


async def test_a_whole_answer_is_parsed_and_unknown_fields_are_ignored() -> None:
    fake = Fake(always({"count": 3, "took": 12}))

    assert (await fake.source.ask(Count, "GET", "/things", params={"q": "a b"})).count == 3
    assert (fake.requests[0].url.path, fake.asked) == ("/base/things", [{"q": "a b"}])


@pytest.mark.parametrize(("status", "code"), [(401, "source_refused"), (403, "source_refused")])
async def test_a_source_that_does_not_let_us_in_is_not_an_empty_one(status: int, code: str) -> None:
    with pytest.raises(Refusal, match=rf"prometheus refused access \(HTTP {status}\)") as refused:
        await Fake(always(httpx.Response(status)), name="prometheus").source.ask(Count, "GET", "/")
    assert refused.value.code == code


@pytest.mark.parametrize("status", [204, 302, 404, 429, 500, 503])
async def test_any_other_status_is_a_failure(status: int) -> None:
    answer = httpx.Response(status, headers={"location": "http://elsewhere.test/"}, json={"count": 3})
    fake = Fake(always(answer))

    with pytest.raises(Refusal, match=rf"source did not give a result \(HTTP {status}\)") as refused:
        await fake.source.ask(Count, "GET", "/")

    assert refused.value.code == "source_unavailable"
    assert len(fake.requests) == 1  # a redirect is not followed: it could lead anywhere, with the token


@pytest.mark.parametrize(
    ("body", "where"),
    [
        (b"<html>Bad gateway</html>", "not JSON"),
        (b'{"count": 3', "not JSON"),
        (b"{}", "count"),
        (b'{"count": "secret"}', "count"),
    ],
)
async def test_an_answer_in_another_form_is_a_failure_and_is_not_quoted(body: bytes, where: str) -> None:
    with pytest.raises(SourceUnavailable, match=where) as failed:
        await Fake(always(httpx.Response(200, content=body))).source.ask(Count, "GET", "/")
    assert "secret" not in str(failed.value)


@pytest.mark.parametrize(
    ("error", "code", "says"),
    [
        (httpx.ReadTimeout("late"), "source_timeout", "source did not answer in time"),
        (httpx.ConnectTimeout("late"), "source_timeout", "source did not answer in time"),
        (httpx.ConnectError("10.0.0.7 refused"), "source_unavailable", "ConnectError"),
        (httpx.RemoteProtocolError("cut"), "source_unavailable", "did not give a whole answer"),
    ],
)
async def test_the_network_failing_has_a_code_and_a_safe_reason(
    error: Exception, code: str, says: str
) -> None:
    def fail(_: dict[str, str]) -> Any:
        raise error

    with pytest.raises(SourceUnavailable, match=says) as failed:
        await Fake(fail).source.ask(Count, "GET", "/")

    assert failed.value.code == code
    assert "10.0.0.7" not in str(failed.value)


async def test_an_answer_that_never_ends_is_cut_off(monkeypatch: pytest.MonkeyPatch) -> None:
    monkeypatch.setattr(module, "MAX_BODY", 2 * 2**20)
    with pytest.raises(SourceUnavailable, match="more than 2 MB"):
        await Fake(always(httpx.Response(200, content=b" " * (3 * 2**20)))).source.ask(Count, "GET", "/")


async def test_the_token_is_read_again_for_every_request(tmp_path: Path) -> None:
    token = tmp_path / "token"
    token.write_text("first\n")
    fake = Fake(always({"count": 1}), token_file=str(token))

    await fake.source.ask(Count, "GET", "/")
    token.write_text("second\n")
    await fake.source.ask(Count, "GET", "/")

    assert [r.headers["authorization"] for r in fake.requests] == ["Bearer first", "Bearer second"]


async def test_a_token_can_come_from_a_variable(monkeypatch: pytest.MonkeyPatch) -> None:
    monkeypatch.setenv("SRE_TOKEN_JAEGER", "from-the-environment")
    fake = Fake(always({"count": 1}), token_env="SRE_TOKEN_JAEGER")
    await fake.source.ask(Count, "GET", "/")
    assert fake.requests[0].headers["authorization"] == "Bearer from-the-environment"


async def test_without_its_token_a_source_is_not_asked_at_all(monkeypatch: pytest.MonkeyPatch) -> None:
    monkeypatch.delenv("SRE_TOKEN_JAEGER", raising=False)
    fake = Fake(always({"count": 1}), token_env="SRE_TOKEN_JAEGER")

    with pytest.raises(SourceUnavailable, match="there is none in SRE_TOKEN_JAEGER") as failed:
        await fake.source.ask(Count, "GET", "/")

    assert failed.value.code == "source_refused"
    assert fake.requests == []


@pytest.mark.parametrize(
    ("settings", "says"),
    [
        ({"url": "http://me:hunter2@source.test"}, "token_env"),
        ({"url": "file:///etc/passwd"}, "url"),
        ({"url": "http://source.test", "token": "hunter2"}, "token"),
        ({"url": "http://source.test", "token_env": "SRE_DATABASE_URL"}, "token_env"),
        ({"url": "http://source.test", "token_env": "OPENROUTER_API_KEY"}, "token_env"),
        ({"url": "http://source.test", "token_file": "secrets/token"}, "where the worker runs"),
        ({"url": "http://source.test", "ca_file": "ca.crt"}, "where the worker runs"),
    ],
)
def test_settings_never_hold_a_token_and_name_only_variables_made_for_one(
    settings: dict[str, str], says: str
) -> None:
    with pytest.raises(ValidationError, match=says):
        SourceSettings.model_validate(settings)


@pytest.mark.parametrize(
    ("missing", "code"), [("token_file", "source_refused"), ("ca_file", "source_unavailable")]
)
async def test_a_file_that_is_missing_costs_only_the_source_that_needs_it(missing: str, code: str) -> None:
    fake = Fake(always({"count": 1}), **{missing: "/does/not/exist"})  # on this machine, at least
    async with fake.source:
        with pytest.raises(SourceUnavailable, match="there is none in /does/not/exist") as failed:
            await fake.source.ask(Count, "GET", "/")
    assert failed.value.code == code
    assert fake.requests == []


def test_a_token_has_one_origin(tmp_path: Path) -> None:
    (tmp_path / "token").write_text("t")
    with pytest.raises(ValidationError, match="not both"):
        SourceSettings.model_validate(
            {
                "url": "http://source.test",
                "token_env": "SRE_TOKEN_A",
                "token_file": str(tmp_path / "token"),
            }
        )


async def test_the_first_failure_stops_the_rest_and_arrives_as_it_is() -> None:
    finished: list[str] = []

    async def slow() -> str:
        await asyncio.sleep(5)
        finished.append("slow")
        return "slow"

    async def broken() -> str:
        raise SourceUnavailable("gone")

    with pytest.raises(SourceUnavailable, match="gone"):
        await each([slow(), broken()])
    assert finished == []


async def test_results_keep_the_order_of_the_questions() -> None:
    async def after(seconds: float) -> float:
        await asyncio.sleep(seconds)
        return seconds

    assert await each([after(0.02), after(0)]) == [0.02, 0]
