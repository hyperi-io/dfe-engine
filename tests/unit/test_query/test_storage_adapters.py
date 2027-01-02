"""Unit tests for storage datasource adapters."""

from datetime import datetime
from unittest.mock import patch

import pytest

from dfe_engine.query.datasources import get_adapter, list_adapters
from dfe_engine.query.datasources.storage import (
    LISTING_COLUMNS,
    MinIOAdapter,
    S3Adapter,
    StorageListingError,
)


class TestStorageAdaptersRegistration:
    def test_s3_adapter_registered(self):
        assert "s3" in list_adapters()

    def test_minio_adapter_registered(self):
        assert "minio" in list_adapters()

    def test_get_s3_adapter(self):
        adapter = get_adapter("s3:my-bucket")
        assert isinstance(adapter, S3Adapter)
        assert adapter.target == "my-bucket"

    def test_get_minio_adapter(self):
        adapter = get_adapter("minio:my-bucket")
        assert isinstance(adapter, MinIOAdapter)


class TestListingColumns:
    def test_column_names(self):
        expected = {
            "name",
            "path",
            "type",
            "size",
            "modified",
            "etag",
            "storage_class",
            "content_type",
        }
        assert set(LISTING_COLUMNS) == expected


class TestS3Adapter:
    @pytest.fixture
    def mock_s3_response(self):
        return {
            "Contents": [
                {
                    "Key": "path/to/file1.txt",
                    "Size": 1024,
                    "LastModified": datetime(2024, 1, 15, 12, 0, 0),
                    "ETag": '"abc123"',
                    "StorageClass": "STANDARD",
                },
                {
                    "Key": "path/to/file2.json",
                    "Size": 2048,
                    "LastModified": datetime(2024, 1, 16, 12, 0, 0),
                    "ETag": '"def456"',
                    "StorageClass": "STANDARD",
                },
            ],
            "CommonPrefixes": [{"Prefix": "path/to/subdir/"}],
            "IsTruncated": False,
        }

    def test_execute_returns_rows_and_columns(self, mock_s3_response):
        adapter = S3Adapter("test-bucket")
        with patch.object(adapter, "_client") as mock_client:
            mock_client.list_objects_v2.return_value = mock_s3_response
            adapter._client = mock_client
            rows, columns = adapter.execute("path/to/", params={"bucket": "test-bucket"})

        assert isinstance(rows, list)
        assert columns == LISTING_COLUMNS

    def test_execute_includes_directories(self, mock_s3_response):
        adapter = S3Adapter("test-bucket")
        with patch.object(adapter, "_client") as mock_client:
            mock_client.list_objects_v2.return_value = mock_s3_response
            adapter._client = mock_client
            rows, _ = adapter.execute("path/to/", params={"bucket": "test-bucket"})

        types = [r["type"] for r in rows]
        assert "directory" in types
        names = [r["name"] for r in rows]
        assert "subdir" in names

    def test_execute_includes_files(self, mock_s3_response):
        adapter = S3Adapter("test-bucket")
        with patch.object(adapter, "_client") as mock_client:
            mock_client.list_objects_v2.return_value = mock_s3_response
            adapter._client = mock_client
            rows, _ = adapter.execute("path/to/", params={"bucket": "test-bucket"})

        types = [r["type"] for r in rows]
        assert types.count("file") == 2
        names = [r["name"] for r in rows]
        assert "file1.txt" in names
        assert "file2.json" in names

    def test_execute_uses_cursor_for_pagination(self, mock_s3_response):
        adapter = S3Adapter("test-bucket")
        with patch.object(adapter, "_client") as mock_client:
            mock_client.list_objects_v2.return_value = mock_s3_response
            adapter._client = mock_client
            adapter.execute("path/", params={"bucket": "test-bucket", "_cursor": "next-token-123"})

        call_args = mock_client.list_objects_v2.call_args
        assert call_args[1]["ContinuationToken"] == "next-token-123"

    def test_explain_returns_plan(self):
        adapter = S3Adapter("test-bucket")
        plan = adapter.explain("path/to/", params={"bucket": "test-bucket"})
        assert len(plan.steps) == 1
        assert "s3://" in plan.steps[0].description

    def test_execute_raises_on_error(self):
        adapter = S3Adapter("test-bucket")
        with patch.object(adapter, "_client") as mock_client:
            mock_client.list_objects_v2.side_effect = Exception("Access denied")
            adapter._client = mock_client
            with pytest.raises(StorageListingError, match="Failed to list S3"):
                adapter.execute("path/", params={"bucket": "test-bucket"})


class TestMinIOAdapter:
    def test_minio_is_s3_compatible(self):
        assert issubclass(MinIOAdapter, S3Adapter)

    def test_minio_can_be_instantiated(self):
        adapter = MinIOAdapter("my-bucket")
        assert adapter.target == "my-bucket"
