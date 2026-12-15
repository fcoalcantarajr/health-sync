"""JSON object storage: an S3-compatible bucket in production, memory in tests."""

from __future__ import annotations

import asyncio
import json
from typing import Any, Protocol

import boto3
from botocore.config import Config
from botocore.exceptions import ClientError

# How many bucket calls the service runs at once (and the S3 connection pool size).
IO_CONCURRENCY = 16


class Store(Protocol):
    async def get_json(self, key: str) -> Any | None: ...
    async def put_json(self, key: str, value: Any) -> None: ...
    async def list_keys(self, prefix: str) -> list[str]: ...
    async def delete(self, key: str) -> None: ...


class MemoryStore:
    def __init__(self) -> None:
        self.objects: dict[str, str] = {}

    async def get_json(self, key: str) -> Any | None:
        raw = self.objects.get(key)
        return None if raw is None else json.loads(raw)

    async def put_json(self, key: str, value: Any) -> None:
        self.objects[key] = json.dumps(value)

    async def list_keys(self, prefix: str) -> list[str]:
        return sorted(k for k in self.objects if k.startswith(prefix))

    async def delete(self, key: str) -> None:
        self.objects.pop(key, None)


class S3Store:
    """Thin async wrapper over boto3; calls run in a worker thread."""

    def __init__(
        self,
        *,
        bucket: str,
        endpoint: str,
        access_key_id: str,
        secret_access_key: str,
        region: str = "auto",
    ) -> None:
        self._bucket = bucket
        self._client = boto3.client(
            "s3",
            endpoint_url=endpoint,
            aws_access_key_id=access_key_id,
            aws_secret_access_key=secret_access_key,
            region_name=region,
            config=Config(
                s3={"addressing_style": "virtual"},
                retries={"max_attempts": 3},
                max_pool_connections=IO_CONCURRENCY,
            ),
        )

    async def get_json(self, key: str) -> Any | None:
        def _get() -> Any | None:
            try:
                obj = self._client.get_object(Bucket=self._bucket, Key=key)
            except ClientError as exc:
                if exc.response.get("Error", {}).get("Code") in {"NoSuchKey", "404"}:
                    return None
                raise
            return json.loads(obj["Body"].read())

        return await asyncio.to_thread(_get)

    async def put_json(self, key: str, value: Any) -> None:
        body = json.dumps(value).encode()
        await asyncio.to_thread(
            self._client.put_object,
            Bucket=self._bucket,
            Key=key,
            Body=body,
            ContentType="application/json",
        )

    async def list_keys(self, prefix: str) -> list[str]:
        def _list() -> list[str]:
            keys: list[str] = []
            paginator = self._client.get_paginator("list_objects_v2")
            for page in paginator.paginate(Bucket=self._bucket, Prefix=prefix):
                keys.extend(item["Key"] for item in page.get("Contents", []))
            return sorted(keys)

        return await asyncio.to_thread(_list)

    async def delete(self, key: str) -> None:
        await asyncio.to_thread(self._client.delete_object, Bucket=self._bucket, Key=key)
