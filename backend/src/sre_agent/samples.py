"""Keeps trace samples outside the database, where they expire (SPEC §5.1, §6). No report ever needs one."""

from __future__ import annotations

import asyncio
import hashlib
import hmac
import os
import re
import secrets
from datetime import datetime
from pathlib import Path
from typing import Protocol
from urllib.parse import unquote, urlsplit

_KEY = re.compile(r"(?:[0-9a-z-]+/)+[0-9a-z-]+\.json")


class SampleStore(Protocol):
    async def put(self, key: str, body: bytes) -> None: ...

    async def link(self, key: str, *, now: datetime, seconds: int) -> str:
        """An address that opens this one sample for a while, whoever has it."""

    async def clean(self, *, before: datetime) -> None:
        """Delete what was put here before this time."""


def open_samples(place: str | None) -> SampleStore | None:
    """``place`` is ``file:///folder`` or ``s3://bucket/prefix``, as the settings have checked."""
    if place is None:
        return None
    url = urlsplit(place)
    if url.scheme == "s3":
        return S3Samples(url.netloc, url.path.strip("/"))
    return FolderSamples(Path(unquote(url.path)))


class S3Samples:
    """S3 or a service that speaks its protocol, found and authorised as the AWS libraries always do it."""

    def __init__(self, bucket: str, prefix: str) -> None:
        try:
            import boto3
            from botocore.config import Config
        except ImportError:
            raise RuntimeError("keeping samples in S3 needs boto3: install sre-agent[s3]") from None
        self._bucket = bucket
        self._prefix = f"{prefix}/" if prefix else ""
        self._client = boto3.client(
            "s3",
            config=Config(
                signature_version="s3v4",
                connect_timeout=3,
                read_timeout=5,
                retries={"total_max_attempts": 2, "mode": "standard"},
            ),
        )

    async def put(self, key: str, body: bytes) -> None:
        await asyncio.to_thread(
            self._client.put_object,
            **self._object(key),
            Body=body,
            ContentType="application/json",
            CacheControl="private, no-store",
        )

    async def link(self, key: str, *, now: datetime, seconds: int) -> str:
        # In a thread because the first signature may have to fetch credentials.
        url: str = await asyncio.to_thread(
            self._client.generate_presigned_url, "get_object", Params=self._object(key), ExpiresIn=seconds
        )
        return url

    async def clean(self, *, before: datetime) -> None:
        """Left to a lifecycle rule on the bucket, which needs no worker to be running."""

    def _object(self, key: str) -> dict[str, str]:
        return {"Bucket": self._bucket, "Key": self._prefix + _checked(key)}


class FolderSamples:
    """A folder that the API and the worker share. Its links are paths of the API and signed by us."""

    def __init__(self, folder: Path) -> None:
        folder.mkdir(mode=0o700, parents=True, exist_ok=True)
        self._folder = folder
        self._secret = _shared_secret(folder / ".signing-key")

    async def put(self, key: str, body: bytes) -> None:
        await asyncio.to_thread(self._path(key).write_bytes, body)

    async def link(self, key: str, *, now: datetime, seconds: int) -> str:
        expires = int(now.timestamp()) + seconds
        return f"/samples/{_checked(key)}?expires={expires}&signature={self._sign(key, expires)}"

    def signed(self, key: str, expires: int, signature: str) -> bool:
        """Whether this is a link of ours, expired or not."""
        return hmac.compare_digest(self._sign(key, expires).encode(), signature.encode())

    async def read(self, key: str) -> bytes | None:
        try:
            return await asyncio.to_thread(self._path(key).read_bytes)
        except FileNotFoundError:
            return None

    async def clean(self, *, before: datetime) -> None:
        def clean() -> None:
            for path in self._folder.glob("*.json"):
                if path.stat().st_mtime < before.timestamp():
                    path.unlink(missing_ok=True)

        await asyncio.to_thread(clean)

    def _path(self, key: str) -> Path:
        return self._folder / _checked(key).replace("/", "_")

    def _sign(self, key: str, expires: int) -> str:
        return hmac.new(self._secret, f"{expires}\n{key}".encode(), hashlib.sha256).hexdigest()


def _checked(key: str) -> str:
    if not _KEY.fullmatch(key):
        raise ValueError(f"not the key of a sample: {key!r}")
    return key


def _shared_secret(path: Path) -> bytes:
    """The same for every process that uses the folder, whichever of them comes first."""
    if not path.exists():
        draft = path.with_name(f"{path.name}.{secrets.token_hex(8)}")
        with open(os.open(draft, os.O_WRONLY | os.O_CREAT | os.O_EXCL, 0o600), "wb") as file:
            file.write(secrets.token_bytes(32))
        try:
            os.link(draft, path)  # unlike a rename, this never replaces one that is there
        except FileExistsError:
            pass
        finally:
            draft.unlink()
    return path.read_bytes()
