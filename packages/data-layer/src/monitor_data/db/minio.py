"""
MinIO / S3 / local-folder storage client for MONITOR Data Layer.

LAYER: 1 (data-layer)
IMPORTS FROM: External libraries only (aiobotocore, tenacity)
CALLED BY: ingestion and file retrieval workflows

Supports configurable storage backends:
- ``minio``  : local or remote MinIO using the S3 protocol
- ``s3``     : AWS S3 or any compatible object store with a custom endpoint
- ``folder`` : local filesystem storage for offline/dev fallback

The public API remains the same (`upload`, `download`, `delete`,
`presigned_url`) so the rest of the stack does not need to know which backend
is active.
"""

import logging
import shutil
from collections.abc import AsyncIterator
from contextlib import asynccontextmanager
from pathlib import Path
from typing import Any

import aiobotocore.session
from botocore.exceptions import ClientError  # type: ignore[import-untyped]
from tenacity import retry

from monitor_data.config import settings
from monitor_data.db._utils import DB_RETRY

logger = logging.getLogger(__name__)
_LOCAL_BACKENDS = {"folder", "local", "filesystem"}

# ---------------------------------------------------------------------------
# (Retry policy DB_RETRY imported from ._utils)
# ---------------------------------------------------------------------------


class MinIOClient:
    """
    Configurable object storage client for MONITOR.

    Despite the legacy class name, this client now supports MinIO, AWS S3 /
    S3-compatible backends, and a local folder backend for development or as a
    resilience fallback when remote storage is full or unavailable.
    """

    def __init__(
        self,
        endpoint_url: str | None = None,
        access_key: str | None = None,
        secret_key: str | None = None,
        bucket: str | None = None,
        region: str | None = None,
        secure: bool | None = None,
        backend: str | None = None,
        local_path: str | None = None,
        fallback_to_local: bool | None = None,
    ) -> None:
        self._backend: str = (backend or settings.storage_backend).strip().lower()
        self._bucket: str = bucket or settings.minio_bucket
        self._region: str = region or settings.minio_region
        self._access_key: str = access_key or settings.minio_access_key
        self._secret_key: str = secret_key or settings.minio_secret_key
        self._fallback_to_local: bool = (
            settings.storage_fallback_to_local if fallback_to_local is None else fallback_to_local
        )
        self._local_root = Path(local_path or settings.local_storage_path).expanduser().resolve()
        self._session = aiobotocore.session.get_session()

        scheme = "https" if (secure if secure is not None else settings.minio_secure) else "http"
        configured_endpoint = endpoint_url
        if configured_endpoint is None:
            configured_endpoint = settings.storage_endpoint
            if configured_endpoint is None and self._backend != "s3":
                configured_endpoint = settings.minio_endpoint

        if configured_endpoint and not configured_endpoint.startswith(("http://", "https://")):
            configured_endpoint = f"{scheme}://{configured_endpoint}"
        self._endpoint_url: str | None = configured_endpoint

    def _uses_local_storage(self) -> bool:
        return self._backend in _LOCAL_BACKENDS

    def _local_bucket_root(self, bucket: str | None = None) -> Path:
        target = bucket or self._bucket
        return (self._local_root / target).resolve()

    def _local_object_path(self, key: str, bucket: str | None = None) -> Path:
        root = self._local_bucket_root(bucket)
        candidate = (root / Path(str(key).lstrip("/"))).resolve()
        if candidate != root and root not in candidate.parents:
            raise ValueError(f"Unsafe storage key outside local root: {key}")
        return candidate

    async def _write_local(
        self,
        key: str,
        data: bytes,
        bucket: str | None = None,
    ) -> Path:
        path = self._local_object_path(key, bucket)
        path.parent.mkdir(parents=True, exist_ok=True)
        path.write_bytes(data)
        return path

    # ------------------------------------------------------------------
    # Internal context manager to obtain an S3 client
    # ------------------------------------------------------------------

    @asynccontextmanager
    async def _s3(self) -> AsyncIterator[Any]:
        """Yield an aiobotocore S3 client scoped to a single operation."""
        client_kwargs = {
            "service_name": "s3",
            "aws_access_key_id": self._access_key,
            "aws_secret_access_key": self._secret_key,
            "region_name": self._region,
        }
        if self._endpoint_url:
            client_kwargs["endpoint_url"] = self._endpoint_url

        async with self._session.create_client(**client_kwargs) as client:
            yield client

    # ------------------------------------------------------------------
    # Health check
    # ------------------------------------------------------------------

    @retry(**DB_RETRY)
    async def verify_connectivity(self) -> bool:
        """Verify the configured object store is reachable."""
        if self._uses_local_storage():
            self._local_bucket_root().mkdir(parents=True, exist_ok=True)
            return True

        try:
            async with self._s3() as client:
                await client.list_buckets()
            return True
        except Exception as exc:  # noqa: BLE001  # reason: intentional boundary: documented failure tolerance (in verify_connectivity)
            if self._fallback_to_local:
                self._local_bucket_root().mkdir(parents=True, exist_ok=True)
                logger.warning(
                    "Remote object storage unavailable (%s); local folder fallback remains available at %s",
                    exc,
                    self._local_root,
                )
                return True
            return False

    # ------------------------------------------------------------------
    # Bucket management
    # ------------------------------------------------------------------

    @retry(**DB_RETRY)
    async def ensure_bucket(self, bucket: str | None = None) -> None:
        """Create the bucket if it does not already exist (idempotent)."""
        if self._uses_local_storage():
            self._local_bucket_root(bucket).mkdir(parents=True, exist_ok=True)
            return

        target = bucket or self._bucket
        async with self._s3() as client:
            try:
                await client.head_bucket(Bucket=target)
            except Exception:  # noqa: BLE001  # reason: intentional boundary: documented failure tolerance (in ensure_bucket)
                await client.create_bucket(Bucket=target)

    # ------------------------------------------------------------------
    # Object operations
    # ------------------------------------------------------------------

    @retry(**DB_RETRY)
    async def upload(
        self,
        key: str,
        data: bytes,
        content_type: str = "application/octet-stream",
        bucket: str | None = None,
    ) -> None:
        """Upload bytes to the configured object storage backend."""
        target = bucket or self._bucket

        if self._uses_local_storage():
            await self._write_local(key, data, target)
            return

        try:
            await self.ensure_bucket(target)
            async with self._s3() as client:
                await client.put_object(
                    Bucket=target,
                    Key=key,
                    Body=data,
                    ContentType=content_type,
                )
        except Exception as exc:
            if self._fallback_to_local:
                fallback_path = await self._write_local(key, data, target)
                logger.warning(
                    "Remote object upload failed (%s); stored '%s' in local fallback at %s",
                    exc,
                    key,
                    fallback_path,
                )
                return
            raise

    @retry(**DB_RETRY)
    async def download(self, key: str, bucket: str | None = None) -> bytes:
        """Download an object and return its bytes."""
        target = bucket or self._bucket

        if self._uses_local_storage():
            return self._local_object_path(key, target).read_bytes()

        try:
            async with self._s3() as client:
                response = await client.get_object(Bucket=target, Key=key)
                async with response["Body"] as stream:
                    return bytes(await stream.read())
        except Exception as exc:
            local_path = self._local_object_path(key, target)
            if self._fallback_to_local and local_path.exists():
                logger.warning(
                    "Remote object download failed (%s); serving '%s' from local fallback at %s",
                    exc,
                    key,
                    local_path,
                )
                return local_path.read_bytes()
            raise

    async def list_keys(self, prefix: str = "", bucket: str | None = None) -> list[str]:
        """List object keys under a prefix (both S3 and local-folder backends)."""
        target = bucket or self._bucket
        if self._uses_local_storage():
            root = self._local_bucket_root(target)
            if not root.exists():
                return []
            base = root / prefix if prefix else root
            return [str(p.relative_to(root)) for p in sorted(base.rglob("*")) if p.is_file()] if base.exists() else []
        async with self._s3() as client:
            keys: list[str] = []
            paginator = client.get_paginator("list_objects_v2")
            try:
                async for page in paginator.paginate(Bucket=target, Prefix=prefix):
                    for obj in page.get("Contents", []):
                        keys.append(obj["Key"])
            except ClientError as exc:
                # The bucket is created by the first upload; until then it is empty.
                if exc.response.get("Error", {}).get("Code") != "NoSuchBucket":
                    raise
            return keys

    async def copy_object(self, src_key: str, dst_key: str, bucket: str | None = None) -> None:
        """Copy one object within a bucket (S3 CopyObject / local file copy)."""
        target = bucket or self._bucket
        if self._uses_local_storage():
            src = self._local_object_path(src_key, target)
            dst = self._local_object_path(dst_key, target)
            dst.parent.mkdir(parents=True, exist_ok=True)
            shutil.copyfile(src, dst)
            return
        async with self._s3() as client:
            await client.copy_object(
                Bucket=target,
                Key=dst_key,
                CopySource=f"{target}/{src_key}",
            )

    async def copy_prefix(self, src_prefix: str, dst_prefix: str, bucket: str | None = None) -> dict[str, Any]:
        """Copy every object under src_prefix to dst_prefix — used when forking a world.

        Returns {"src_prefix", "dst_prefix", "copied"}.
        """
        target = bucket or self._bucket
        src_prefix = (src_prefix or "").lstrip("/")
        dst_prefix = (dst_prefix or "").lstrip("/")
        keys = await self.list_keys(prefix=src_prefix, bucket=target)
        for key in keys:
            suffix = key[len(src_prefix) :] if src_prefix else key
            await self.copy_object(key, f"{dst_prefix}{suffix}" if dst_prefix else suffix, bucket=target)
        return {"src_prefix": src_prefix, "dst_prefix": dst_prefix, "copied": len(keys)}

    @retry(**DB_RETRY)
    async def delete(self, key: str, bucket: str | None = None) -> None:
        """Delete an object from remote or local storage."""
        target = bucket or self._bucket

        if self._uses_local_storage():
            path = self._local_object_path(key, target)
            if path.exists():
                path.unlink()
            return

        try:
            async with self._s3() as client:
                await client.delete_object(Bucket=target, Key=key)
        finally:
            if self._fallback_to_local:
                path = self._local_object_path(key, target)
                if path.exists():
                    path.unlink()

    @retry(**DB_RETRY)
    async def presigned_url(
        self,
        key: str,
        expires_in: int = 3600,
        bucket: str | None = None,
    ) -> str:
        """Generate a presigned GET URL or local file URI."""
        target = bucket or self._bucket

        if self._uses_local_storage():
            return self._local_object_path(key, target).as_uri()

        try:
            async with self._s3() as client:
                url: str = await client.generate_presigned_url(
                    "get_object",
                    Params={"Bucket": target, "Key": key},
                    ExpiresIn=expires_in,
                )
            return url
        except Exception as exc:
            local_path = self._local_object_path(key, target)
            if self._fallback_to_local and local_path.exists():
                logger.warning(
                    "Presigned URL generation failed (%s); using local file URI for '%s'",
                    exc,
                    key,
                )
                return local_path.as_uri()
            raise


# =============================================================================
# MODULE-LEVEL SINGLETON
# =============================================================================

_minio_client_instance: MinIOClient | None = None


def get_minio_client() -> MinIOClient:
    """
    Return (and lazily initialise) the module-level MinIOClient singleton.

    Synchronous factory — aiobotocore creates per-operation clients internally
    so there is no persistent connection to establish at startup.
    """
    global _minio_client_instance
    if _minio_client_instance is None:
        _minio_client_instance = MinIOClient()
    return _minio_client_instance


def reset_minio_client() -> None:
    """Discard the singleton.  Used in tests for clean state."""
    global _minio_client_instance
    _minio_client_instance = None
