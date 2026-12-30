"""The REAL store of the ``staged_put`` tests.

An S3 store (CI: RustFS). ``STAGED_PUT_TEST_ENDPOINT`` (host:port, plain HTTP) with root credentials in
``STAGED_PUT_TEST_USER`` and ``STAGED_PUT_TEST_PASSWORD``. A missing variable is a
FAILURE, never a skip.
"""

from __future__ import annotations

import hashlib
import os

from minio import Minio

BUCKET = "staged-put-test"


def store_env() -> tuple[str, str, str]:
    """(endpoint, user, password) of the store under test."""
    values = []
    for name in ("ENDPOINT", "USER", "PASSWORD"):
        value = os.environ.get(f"STAGED_PUT_TEST_{name}")
        assert value, (
            f"STAGED_PUT_TEST_{name} is not set: the real-store tests of staged_put "
            "cannot be skipped"
        )
        values.append(value)
    return values[0], values[1], values[2]


def payload_of(size: int) -> bytes:
    return (hashlib.sha256(str(size).encode()).digest() * (size // 32 + 1))[:size]


def open_uploads(root: Minio, key: str) -> int:
    """Incomplete multipart uploads of ``key`` (by the exact key: MinIO lists no other
    way)."""
    return len(list(root._list_multipart_uploads(BUCKET, prefix=key).uploads))
