"""IR-1 ADDENDUM-6 (Q-B, S1): ``staged_put`` on both backends.

Part one runs anywhere: the life cycle on a fake backend. Part two needs the REAL store of
``tests/_staged_store.py``: the MinIO backend, and the S3 backend through the same
server's S3 API. A missing store is a FAILURE, not a skip.
"""

from __future__ import annotations

import hashlib
import logging
import uuid

import pytest
from _staged_store import BUCKET, open_uploads, payload_of
from minio import Minio

from audittrace_object_storage.provider import S3ObjectStorageProvider
from audittrace_object_storage.staged import (
    PART_BYTES,
    StagedObject,
    StagedWriteStateError,
)
from audittrace_object_storage.types import ObjectNotFoundError, ObjectStorageError


class _Fake(StagedObject):
    def __init__(self, *, abort_fails: bool = False) -> None:
        super().__init__("b", "k")
        self.sent: list[bytes] = []
        self.completed: list[tuple[int, str]] | None = None
        self.aborts = 0
        self.abort_fails = abort_fails
        self.most_buffered = 0

    def write(self, piece: bytes) -> None:
        super().write(piece)
        self.most_buffered = max(self.most_buffered, len(self._buffer))

    def _send_part(self, number: int, data: bytes) -> str:
        self.sent.append(data)
        return f"etag-{number}"

    def _complete(self, parts: list[tuple[int, str]]) -> None:
        self.completed = list(parts)

    def _abort(self) -> None:
        self.aborts += 1
        if self.abort_fails:
            raise ObjectStorageError("AccessDenied")


class TestLifeCycle:
    def test_every_part_but_the_last_is_exactly_one_part_size_and_the_bytes_are_in_order(
        self,
    ) -> None:
        payload = bytes(range(256)) * ((2 * PART_BYTES + 777) // 256)
        with _Fake() as staged:
            for start in range(0, len(payload), 65_521):
                staged.write(payload[start : start + 65_521])
            staged.commit()
        assert [len(p) for p in staged.sent[:-1]] == [PART_BYTES] * (
            len(staged.sent) - 1
        )
        assert b"".join(staged.sent) == payload and staged.bytes_written == len(payload)
        assert staged.completed == [
            (n + 1, f"etag-{n + 1}") for n in range(len(staged.sent))
        ]

    def test_never_more_than_one_part_is_held(self) -> None:
        with _Fake() as staged:
            for _ in range(400):
                staged.write(b"x" * 65_536)
        assert staged.most_buffered < PART_BYTES

    def test_leaving_without_a_commit_aborts_once_and_completes_nothing(self) -> None:
        with _Fake() as staged:
            staged.write(b"abc")
        assert (staged.aborts, staged.completed, staged.sent) == (1, None, [])

    def test_an_exception_in_the_block_aborts_and_goes_on_unchanged(self) -> None:
        boom = RuntimeError("boom")
        with pytest.raises(RuntimeError) as raised, _Fake() as staged:
            staged.write(b"x" * (PART_BYTES + 1))
            raise boom
        assert raised.value is boom and staged.aborts == 1 and staged.completed is None

    def test_a_commit_is_not_aborted_at_the_exit(self) -> None:
        with _Fake() as staged:
            staged.write(b"abc")
            staged.commit()
        assert staged.aborts == 0 and staged.completed == [(1, "etag-1")]

    def test_an_empty_object_is_one_empty_part(self) -> None:
        with _Fake() as staged:
            staged.commit()
        assert staged.sent == [b""] and staged.completed == [(1, "etag-1")]

    @pytest.mark.parametrize("call", ["write", "seal", "commit"])
    @pytest.mark.parametrize("ended", ["committed", "aborted"])
    def test_nothing_is_written_after_the_end(self, call: str, ended: str) -> None:
        with _Fake() as staged:
            if ended == "committed":
                staged.commit()
        with pytest.raises(StagedWriteStateError):
            {
                "write": lambda: staged.write(b"x"),
                "seal": staged.seal,
                "commit": staged.commit,
            }[call]()
        assert staged.aborts == (0 if ended == "committed" else 1)

    def test_a_sealed_write_holds_no_byte_and_is_still_no_object(self) -> None:
        """Breaks if the tail of a file waits in memory for the commit: 20 sealed files of one
        request would hold up to 20 short parts until the rows are stored."""
        with _Fake() as staged:
            staged.write(b"x" * (PART_BYTES + 3))
            staged.seal()
            assert (
                len(staged._buffer),
                [len(p) for p in staged.sent],
                staged.completed,
            ) == (0, [PART_BYTES, 3], None)
            with pytest.raises(StagedWriteStateError):
                staged.write(b"y")
            with pytest.raises(StagedWriteStateError):
                staged.seal()
            staged.commit()
        assert (
            [len(p) for p in staged.sent] == [PART_BYTES, 3]
            and staged.completed == [(1, "etag-1"), (2, "etag-2")]
            and staged.aborts == 0
        )

    def test_a_sealed_write_that_is_not_committed_is_aborted(self) -> None:
        with _Fake() as staged:
            staged.write(b"abc")
            staged.seal()
        assert (staged.aborts, staged.completed, staged.sent) == (1, None, [b"abc"])

    def test_an_empty_sealed_object_is_one_empty_part(self) -> None:
        with _Fake() as staged:
            staged.seal()
            staged.commit()
        assert staged.sent == [b""] and staged.completed == [(1, "etag-1")]

    def test_a_failed_abort_is_raised_when_nothing_else_is_on_its_way(
        self, caplog: pytest.LogCaptureFixture
    ) -> None:
        with (
            caplog.at_level(logging.ERROR),
            pytest.raises(ObjectStorageError),
            _Fake(abort_fails=True) as staged,
        ):
            staged.write(b"abc")
        (record,) = [
            r for r in caplog.records if r.getMessage() == "staged write abort failed"
        ]
        assert record.exc_info and staged.aborts == 1

    def test_a_failed_abort_never_replaces_the_exception_on_its_way(
        self, caplog: pytest.LogCaptureFixture
    ) -> None:
        boom = RuntimeError("boom")
        with (
            caplog.at_level(logging.ERROR),
            pytest.raises(RuntimeError) as raised,
            _Fake(abort_fails=True),
        ):
            raise boom
        assert raised.value is boom
        assert [r.getMessage() for r in caplog.records] == ["staged write abort failed"]


# --- a real store -----------------------------------------------------------------------------------


@pytest.mark.parametrize(
    "size", [0, 1, PART_BYTES - 1, PART_BYTES, PART_BYTES + 1, 2 * PART_BYTES + 123]
)
def test_the_stored_bytes_are_the_written_bytes(
    provider: S3ObjectStorageProvider, root: Minio, size: int
) -> None:
    key, payload = f"eq/{uuid.uuid4()}", payload_of(size)
    with provider.staged_put(BUCKET, key, "image/png") as staged:
        for start in range(0, size, 1_000_003):
            staged.write(payload[start : start + 1_000_003])
        with pytest.raises(ObjectNotFoundError):
            provider.stat_object(BUCKET, key)  # nothing is an object before the commit
        staged.commit()
    with provider.get_object(BUCKET, key) as reader:
        stored = reader.read()
    assert (
        hashlib.sha256(stored).hexdigest() == hashlib.sha256(payload).hexdigest()
        and len(stored) == size
    )
    assert root.stat_object(BUCKET, key).content_type == "image/png"
    assert open_uploads(root, key) == 0


@pytest.mark.parametrize("size", [1, PART_BYTES + 1])
def test_leaving_without_a_commit_leaves_no_object_and_no_parts(
    provider: S3ObjectStorageProvider, root: Minio, size: int
) -> None:
    key = f"abort/{uuid.uuid4()}"
    with provider.staged_put(BUCKET, key) as staged:
        staged.write(payload_of(size))
        assert open_uploads(root, key) == 1, (
            "control: the upload is open while the block runs"
        )
    with pytest.raises(ObjectNotFoundError):
        provider.stat_object(BUCKET, key)
    assert open_uploads(root, key) == 0


def test_an_exception_leaves_no_object_and_no_parts(
    provider: S3ObjectStorageProvider, root: Minio
) -> None:
    key = f"raise/{uuid.uuid4()}"
    with pytest.raises(KeyError), provider.staged_put(BUCKET, key) as staged:
        staged.write(payload_of(PART_BYTES + 1))
        raise KeyError("the rows could not be reserved")
    with pytest.raises(ObjectNotFoundError):
        provider.stat_object(BUCKET, key)
    assert open_uploads(root, key) == 0
