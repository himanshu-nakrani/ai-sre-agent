"""How a live source is asked: read-only, bounded, and only a whole answer counts (SPEC §9).

Whatever else comes back is a source that failed. An error page or half a result that is taken for an answer
would look like a healthy service.
"""

from __future__ import annotations

import asyncio
import os
import ssl
from collections.abc import AsyncIterator, Coroutine, Iterable
from contextlib import asynccontextmanager
from pathlib import Path
from typing import Annotated, Any, Self

import httpx
from pydantic import (
    AfterValidator,
    BaseModel,
    ConfigDict,
    Field,
    FilePath,
    HttpUrl,
    ValidationError,
    model_validator,
)

from sre_agent.telemetry.backend import SourceUnavailable

CONNECT_TIMEOUT_S = 3.0
READ_TIMEOUT_S = 8.0  # below the tool's own limit, so that the record names the source that was slow
MAX_BODY = 64 * 2**20
AT_ONCE = 4
SETTLE_S = 30  # what is newer may not have arrived in full, and half a minute looks like a drop


def _without_credentials(url: HttpUrl) -> HttpUrl:
    if url.username or url.password:
        raise ValueError(
            "name the variable that holds the token in token_env instead of putting it in the URL"
        )
    return url


class SourceSettings(BaseModel):
    """Where one source is, and what holds its token. This is stored in the database, so never the token."""

    model_config = ConfigDict(extra="forbid", frozen=True)

    url: Annotated[HttpUrl, AfterValidator(_without_credentials)]
    # Only variables that are meant for this can be sent to a source.
    token_env: str | None = Field(default=None, pattern=r"^SRE_TOKEN_[A-Z0-9_]+$")
    token_file: Annotated[FilePath, AfterValidator(Path.resolve)] | None = None
    ca_file: Annotated[FilePath, AfterValidator(Path.resolve)] | None = None

    @model_validator(mode="after")
    def _one_token(self) -> Self:
        if self.token_env and self.token_file:
            raise ValueError("give token_env or token_file, not both")
        return self

    def token(self) -> str | None:
        """Read again for every request, because Kubernetes replaces its tokens while we run."""
        if self.token_file:
            return self.token_file.read_text().strip()
        return os.environ[self.token_env].strip() if self.token_env else None


class Answer(BaseModel):
    """Base of what a source may answer. Fields we do not use are ignored, missing ones are an error."""

    model_config = ConfigDict(extra="ignore", frozen=True, hide_input_in_errors=True)


class Refusal(SourceUnavailable):
    """The source answered with a status instead of a result."""

    def __init__(self, source: str, status: int, body: bytes) -> None:
        denied = status in (401, 403)
        super().__init__(
            f"{source} {'refused access' if denied else 'did not give a result'} (HTTP {status})",
            code="source_refused" if denied else "source_unavailable",
        )
        self.status = status
        self.body = body


class Source:
    """One source of one environment. Use it as a context manager, so that its connections are closed."""

    def __init__(
        self, name: str, settings: SourceSettings, transport: httpx.AsyncBaseTransport | None = None
    ) -> None:
        self.name = name
        self._settings = settings
        self._client = httpx.AsyncClient(
            base_url=str(settings.url),
            verify=_trust(settings.ca_file) if settings.ca_file else True,
            timeout=httpx.Timeout(READ_TIMEOUT_S, connect=CONNECT_TIMEOUT_S, pool=None),
            limits=httpx.Limits(max_connections=AT_ONCE),
            trust_env=False,  # a proxy from the environment would be handed the token
            transport=transport,
        )

    async def __aenter__(self) -> Self:
        return self

    async def __aexit__(self, *_: object) -> None:
        await self._client.aclose()

    async def ask[A: Answer](self, answer: type[A], method: str, path: str, **request: Any) -> A:
        """The source's answer, or ``SourceUnavailable`` with a reason that is safe to show."""
        status, body = await self._fetch(method, path, **request)
        if status != httpx.codes.OK:
            raise Refusal(self.name, status, body)
        try:
            return await asyncio.to_thread(answer.model_validate_json, body)
        except ValidationError as e:
            where = ".".join(str(part) for part in e.errors(include_input=False)[0]["loc"])
            raise self.failed(f"answered in a form that is not known here ({where or 'not JSON'})") from None

    def failed(self, what: str) -> SourceUnavailable:
        return SourceUnavailable(f"{self.name} {what}")

    async def _fetch(self, method: str, path: str, **request: Any) -> tuple[int, bytes]:
        body = bytearray()
        try:
            async with self._client.stream(method, path, headers=self._headers(), **request) as response:
                async for chunk in response.aiter_bytes():
                    body += chunk
                    if len(body) > MAX_BODY:
                        raise self.failed(f"answered with more than {MAX_BODY >> 20} MB")
                return response.status_code, bytes(body)
        except httpx.TimeoutException as e:
            raise SourceUnavailable(f"{self.name} did not answer in time", code="source_timeout") from e
        except httpx.HTTPError as e:
            raise self.failed(f"did not give a whole answer ({type(e).__name__})") from e

    def _headers(self) -> dict[str, str]:
        try:
            token = self._settings.token()
        except (KeyError, OSError):
            where = self._settings.token_env or self._settings.token_file
            raise SourceUnavailable(
                f"{self.name} needs a token, and there is none in {where}", code="source_refused"
            ) from None
        return {"accept": "application/json"} | ({"authorization": f"Bearer {token}"} if token else {})


def _trust(ca_file: Path) -> ssl.SSLContext:
    context = ssl.create_default_context(cafile=ca_file)
    # Python 3.13 made this the default, and the authorities of many clusters do not pass it. The chain and
    # the host name are still checked.
    context.verify_flags &= ~ssl.VERIFY_X509_STRICT
    return context


@asynccontextmanager
async def together() -> AsyncIterator[asyncio.TaskGroup]:
    """Waits for the tasks started in it. The first failure stops the rest and is raised as it is."""
    try:
        async with asyncio.TaskGroup() as group:
            yield group
    except ExceptionGroup as e:
        raise e.exceptions[0] from None


async def each[T](work: Iterable[Coroutine[Any, Any, T]]) -> list[T]:
    async with together() as group:
        tasks = [group.create_task(w) for w in work]
    return [task.result() for task in tasks]
