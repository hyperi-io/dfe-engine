#  Project:      dfe-engine
#  File:         src/dfe_engine/query/datasources/storage.py
#  Purpose:      Storage datasource adapters (S3, MinIO)
#  Language:     Python
#
#  License:      BUSL-1.1
#  Copyright:    (c) 2026 HYPERI PTY LIMITED

"""Storage datasource adapters for directory listing.

Returns rows as list[dict] with consistent column schema across backends.
"""

import time
from typing import Any, override

from scalo.logger import logger

from dfe_engine.query.datasources import DatasourceAdapter, register_adapter
from dfe_engine.query.models import ExplainPlan, ExplainStep

LISTING_COLUMNS = [
    "name",
    "path",
    "type",
    "size",
    "modified",
    "etag",
    "storage_class",
    "content_type",
]


# The most keys S3 returns in one page, whatever MaxKeys asks for.
_PAGE_KEYS = 1000


class StorageListingError(Exception):
    """Error during storage listing."""


def _page_rows(response: dict[str, Any], prefix: str) -> list[dict[str, Any]]:
    """One listing page's rows, its directories first, without the entry for *prefix* itself."""
    rows: list[dict[str, Any]] = []
    for prefix_obj in response.get("CommonPrefixes", []):
        prefix_path = prefix_obj["Prefix"]
        rows.append(
            {
                "name": prefix_path.rstrip("/").split("/")[-1],
                "path": prefix_path,
                "type": "directory",
                "size": 0,
                "modified": None,
                "etag": None,
                "storage_class": None,
                "content_type": None,
            }
        )
    for obj in response.get("Contents", []):
        key = obj["Key"]
        if key == prefix:
            continue
        rows.append(
            {
                "name": key.split("/")[-1],
                "path": key,
                "type": "file",
                "size": obj.get("Size", 0),
                "modified": obj.get("LastModified"),
                "etag": obj.get("ETag", "").strip('"'),
                "storage_class": obj.get("StorageClass"),
                "content_type": None,
            }
        )
    return rows


@register_adapter("s3")
class S3Adapter(DatasourceAdapter):
    """S3/MinIO datasource adapter for directory listing.

    It only lists objects, with the engine's own S3 credentials, and never writes.
    """

    def __init__(self, target: str, config: dict[str, Any] | None = None):
        super().__init__(target, config)
        self._client = None

    @property
    def client(self):
        """Lazy-load S3 client."""
        if self._client is None:
            import boto3
            from botocore.config import Config

            endpoint_url = self.config.get("endpoint_url")
            access_key = self.config.get("access_key_id")
            secret_key = self.config.get("secret_access_key")
            region = self.config.get("region", "us-east-1")

            if not endpoint_url:
                from dfe_engine.settings import get_settings

                settings = get_settings()
                endpoint_url = getattr(settings, "s3_endpoint_url", None)
                access_key = access_key or getattr(settings, "s3_access_key_id", None)
                secret_key = secret_key or getattr(settings, "s3_secret_access_key", None)

            client_config = Config(
                retries={"max_attempts": 3, "mode": "adaptive"},
                connect_timeout=5,
                read_timeout=30,
            )

            self._client = boto3.client(
                "s3",
                endpoint_url=endpoint_url,
                aws_access_key_id=access_key,
                aws_secret_access_key=secret_key,
                region_name=region,
                config=client_config,
            )
        return self._client

    def execute(
        self,
        query: str,
        params: dict[str, Any] | None = None,
        timeout_seconds: int = 30,
        max_rows: int | None = None,
    ) -> tuple[list[dict[str, Any]], list[str]]:
        """List a bucket page by page until it holds ``max_rows`` or the bucket ends.

        Returns:
            The rows and their columns.

        Raises:
            StorageListingError: S3 refuses a page, or more pages remain after ``timeout_seconds``.
        """
        params = params or {}

        bucket = params.get("bucket") or self.target
        if bucket == "default":
            bucket = self.config.get("bucket") or params.get("bucket")
            if not bucket:
                raise StorageListingError("No bucket specified")

        prefix = params.get("prefix", query.strip() if query else "")
        delimiter = params.get("delimiter", "/")

        page_keys = _PAGE_KEYS if max_rows is None else min(max_rows, _PAGE_KEYS)
        list_params: dict[str, Any] = {"Bucket": bucket, "MaxKeys": page_keys}
        if prefix:
            list_params["Prefix"] = prefix
        if delimiter:
            list_params["Delimiter"] = delimiter
        if params.get("_cursor"):
            list_params["ContinuationToken"] = params["_cursor"]

        deadline = time.monotonic() + timeout_seconds
        rows: list[dict[str, Any]] = []
        while True:
            try:
                response = self.client.list_objects_v2(**list_params)
            except Exception as e:
                logger.error("S3 listing failed", bucket=bucket, prefix=prefix, error=str(e))
                raise StorageListingError(f"Failed to list S3 bucket: {e}") from e
            rows += _page_rows(response, prefix)
            token = response.get("NextContinuationToken")
            filled = max_rows is not None and len(rows) >= max_rows
            if filled or not response.get("IsTruncated") or not token:
                break
            if time.monotonic() > deadline:
                raise StorageListingError(f"Listing S3 bucket took over {timeout_seconds} s")
            list_params["ContinuationToken"] = token

        return rows[:max_rows], LISTING_COLUMNS

    @override
    def explain(self, query: str, params: dict[str, Any] | None = None) -> ExplainPlan:
        params = params or {}
        bucket = params.get("bucket") or self.target
        prefix = params.get("prefix", query.strip() if query else "")
        return ExplainPlan(
            steps=[
                ExplainStep(
                    description=f"List S3 objects: s3://{bucket}/{prefix}",
                    details={"bucket": bucket, "prefix": prefix},
                )
            ],
            warnings=[],
        )

    @override
    def healthcheck(self) -> bool:
        try:
            bucket = self.config.get("bucket") or self.target
            if bucket and bucket != "default":
                self.client.head_bucket(Bucket=bucket)
            else:
                self.client.list_buckets()
            return True
        except Exception as e:
            logger.warning("S3 healthcheck failed", error=str(e))
            return False


@register_adapter("minio")
class MinIOAdapter(S3Adapter):
    """MinIO datasource adapter (S3-compatible). ``readonly`` does not apply, as for S3."""
