"""SPEC §5.1 and §10: trace samples are kept outside the database and opened by links that expire."""

from __future__ import annotations

import os
import stat
from collections.abc import Awaitable, Callable, Iterator
from concurrent.futures import ThreadPoolExecutor
from dataclasses import dataclass
from datetime import UTC, datetime, timedelta
from pathlib import Path
from urllib.parse import parse_qs, urlsplit

import boto3
import httpx
import pytest
import requests
from fastapi import FastAPI
from moto import mock_aws
from pydantic import ValidationError

from sre_agent.api.errors import install
from sre_agent.api.samples import signed_links
from sre_agent.samples import FolderSamples, S3Samples, SampleStore, open_samples
from sre_agent.settings import Settings

KEY = "0b6c/7a1f/9d2e/1-1.json"
BODY = b'{"traces": 3}'
NOW = datetime(2026, 12, 30, 4, 0, tzinfo=UTC)


@dataclass
class Kept:
    store: SampleStore
    open: Callable[[str], Awaitable[tuple[int, bytes]]]


async def follow(store: FolderSamples, url: str, now: datetime = NOW) -> httpx.Response:
    """Open a link as anybody would who was given it: without a credential."""
    app = FastAPI()
    app.state.clock = lambda: now
    install(app)
    app.include_router(signed_links(store))
    async with httpx.AsyncClient(transport=httpx.ASGITransport(app), base_url="http://api") as client:
        return await client.get(url)


@pytest.fixture
def s3(monkeypatch: pytest.MonkeyPatch) -> Iterator[S3Samples]:
    for name in ("AWS_PROFILE", "AWS_ENDPOINT_URL", "AWS_ENDPOINT_URL_S3", "AWS_REGION"):
        monkeypatch.delenv(name, raising=False)
    for name in ("AWS_CONFIG_FILE", "AWS_SHARED_CREDENTIALS_FILE"):
        monkeypatch.setenv(name, os.devnull)
    monkeypatch.setenv("AWS_DEFAULT_REGION", "eu-west-1")
    with mock_aws():
        boto3.client("s3").create_bucket(
            Bucket="lab-samples", CreateBucketConfiguration={"LocationConstraint": "eu-west-1"}
        )
        store = open_samples("s3://lab-samples/sre")
        assert isinstance(store, S3Samples)
        yield store


@pytest.fixture
def folder(tmp_path: Path) -> FolderSamples:
    store = open_samples((tmp_path / "samples").as_uri())
    assert isinstance(store, FolderSamples)
    return store


@pytest.fixture(params=["folder", "s3"])
def kept(request: pytest.FixtureRequest) -> Kept:
    store = request.getfixturevalue(request.param)

    async def from_folder(url: str) -> tuple[int, bytes]:
        answer = await follow(store, url)
        return answer.status_code, answer.content

    async def from_s3(url: str) -> tuple[int, bytes]:
        answer = requests.get(url, timeout=5)
        return answer.status_code, answer.content

    return Kept(store, from_folder if request.param == "folder" else from_s3)


async def test_a_link_opens_exactly_what_was_kept(kept: Kept) -> None:
    await kept.store.put(KEY, BODY)
    await kept.store.put("another/tenant/0/1-1.json", b"{}")
    assert await kept.open(await kept.store.link(KEY, now=NOW, seconds=60)) == (200, BODY)


async def test_a_link_to_something_that_is_gone_says_so(kept: Kept) -> None:
    status, _ = await kept.open(await kept.store.link(KEY, now=NOW, seconds=60))
    assert status == 404


# --- S3 ----------------------------------------------------------------------


async def test_an_s3_link_is_signed_for_one_object_and_a_few_minutes(s3: S3Samples) -> None:
    url = urlsplit(await s3.link(KEY, now=NOW, seconds=120))
    signed = parse_qs(url.query)
    assert signed["X-Amz-Algorithm"] == ["AWS4-HMAC-SHA256"]
    assert signed["X-Amz-Expires"] == ["120"]
    assert url.scheme == "https"
    assert url.path.endswith(f"/sre/{KEY}")


async def test_another_provider_is_reached_through_its_own_address(
    s3: S3Samples, monkeypatch: pytest.MonkeyPatch
) -> None:
    monkeypatch.setenv("AWS_ENDPOINT_URL_S3", "https://storage.example.net")
    store = open_samples("s3://lab-samples")
    assert store is not None
    url = urlsplit(await store.link(KEY, now=NOW, seconds=60))
    assert (url.netloc, url.path) == ("storage.example.net", f"/lab-samples/{KEY}")


# --- a folder ----------------------------------------------------------------


async def test_a_folder_link_needs_no_credential_and_is_not_cached(folder: FolderSamples) -> None:
    await folder.put(KEY, BODY)
    answer = await follow(folder, await folder.link(KEY, now=NOW, seconds=60))
    assert answer.headers["content-type"] == "application/json"
    assert answer.headers["cache-control"] == "private, no-store"
    assert answer.headers["x-content-type-options"] == "nosniff"


async def test_a_folder_link_stops_working_when_it_expires(folder: FolderSamples) -> None:
    await folder.put(KEY, BODY)
    url = await folder.link(KEY, now=NOW, seconds=60)
    assert (await follow(folder, url, NOW + timedelta(seconds=59))).status_code == 200
    late = await follow(folder, url, NOW + timedelta(seconds=60))
    assert (late.status_code, late.json()["error"]["code"]) == (403, "link_expired")


@pytest.mark.parametrize(
    ("part", "other"),
    [
        (KEY, "another/tenant/0/1-1.json"),
        ("expires=", "expires=9"),
        ("signature=", "signature=0"),
        (KEY, KEY.replace("0b6c", "0b6c/%2e%2e/0b6c")),
        (KEY, ".signing-key"),
    ],
)
async def test_an_altered_folder_link_is_refused(folder: FolderSamples, part: str, other: str) -> None:
    await folder.put(KEY, BODY)
    await folder.put("another/tenant/0/1-1.json", b"{}")
    url = await folder.link(KEY, now=NOW, seconds=60)
    altered = url.replace(part, other)
    assert altered != url
    answer = await follow(folder, altered)
    assert (answer.status_code, answer.json()["error"]["code"]) == (403, "invalid_link")


@pytest.mark.parametrize("key", ["../outside.json", "/etc/passwd", "a/../../b.json", ".signing-key", ""])
async def test_a_key_cannot_leave_the_folder(folder: FolderSamples, tmp_path: Path, key: str) -> None:
    with pytest.raises(ValueError, match="key"):
        await folder.put(key, BODY)
    with pytest.raises(ValueError, match="key"):
        await folder.link(key, now=NOW, seconds=60)
    assert not (tmp_path / "outside.json").exists()


async def test_the_api_and_the_worker_sign_with_the_same_key(tmp_path: Path) -> None:
    """They are separate processes, and either of them can be the first."""
    with ThreadPoolExecutor(16) as start:
        stores = list(start.map(FolderSamples, [tmp_path / "new"] * 16))
    links = {await store.link(KEY, now=NOW, seconds=60) for store in stores}
    assert len(links) == 1
    [secret] = [path for path in (tmp_path / "new").iterdir() if path.is_file()]
    assert stat.S_IMODE(secret.stat().st_mode) == 0o600
    assert stat.S_IMODE((tmp_path / "new").stat().st_mode) == 0o700


async def test_old_samples_are_deleted_and_nothing_else_is(folder: FolderSamples, tmp_path: Path) -> None:
    for key in (KEY, "0b6c/fresh/9d2e/1-1.json"):
        await folder.put(key, BODY)
    link = await folder.link("0b6c/fresh/9d2e/1-1.json", now=NOW, seconds=60)
    old = datetime.now(UTC) - timedelta(days=8)
    for name in (KEY.replace("/", "_"), ".signing-key"):
        os.utime(tmp_path / "samples" / name, (old.timestamp(), old.timestamp()))
    await folder.clean(before=datetime.now(UTC) - timedelta(days=7))
    assert (await follow(folder, link)).status_code == 200, "the key it was signed with is still there"
    assert (await follow(folder, await folder.link(KEY, now=NOW, seconds=60))).status_code == 404


# --- choosing one ------------------------------------------------------------


def test_nothing_is_kept_unless_a_place_is_named() -> None:
    assert open_samples(Settings(database_url="dbname=x").samples) is None


@pytest.mark.parametrize(
    "place", ["samples", "file://samples", "file:///", "s3://", "https://bucket", "s3://b?x=1", "ftp://x/y"]
)
def test_a_place_that_cannot_work_is_refused_at_the_start(place: str) -> None:
    with pytest.raises(ValidationError, match="file:///folder or s3://bucket/prefix"):
        Settings(database_url="dbname=x", samples=place)


def test_s3_without_its_library_says_what_to_install(monkeypatch: pytest.MonkeyPatch) -> None:
    monkeypatch.setitem(__import__("sys").modules, "boto3", None)
    with pytest.raises(RuntimeError, match=r"sre-agent\[s3\]"):
        open_samples("s3://bucket")
