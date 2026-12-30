"""Shared pytest fixtures."""

from __future__ import annotations

import io

import pytest
from _staged_store import BUCKET, store_env
from minio import Minio

from audittrace_object_storage.aws_backend import AWSObjectStorageProvider
from audittrace_object_storage.minio_backend import MinIOObjectStorageProvider
from audittrace_object_storage.provider import S3ObjectStorageProvider


@pytest.fixture
def small_body() -> bytes:
    """Tiny payload for round-trip tests."""
    return b"hello-audittrace"


@pytest.fixture
def small_stream(small_body: bytes) -> io.BytesIO:
    return io.BytesIO(small_body)


@pytest.fixture(scope="module")
def root() -> Minio:
    """The store's administrator, with the test bucket."""
    endpoint, user, password = store_env()
    client = Minio(endpoint, user, password, secure=False)
    if not client.bucket_exists(BUCKET):
        client.make_bucket(BUCKET)
    return client


@pytest.fixture(params=["minio", "s3"])
def provider(request: pytest.FixtureRequest, root: Minio) -> S3ObjectStorageProvider:
    """Each backend against the same real store (``s3`` through its S3 API)."""
    endpoint, user, password = store_env()
    if request.param == "minio":
        return MinIOObjectStorageProvider(endpoint, user, password, secure=False)
    return AWSObjectStorageProvider(
        "us-east-1",
        use_irsa=False,
        endpoint_url=f"http://{endpoint}",
        access_key_id=user,
        secret_access_key=password,
    )
