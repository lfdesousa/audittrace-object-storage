"""How a staged write ends: cancellation, refusal, a failed send, a failed step at the store.

The cancellation and error-translation tests need the REAL store of
``tests/_staged_store.py``.
"""

from __future__ import annotations

import asyncio
import threading
import uuid
from collections.abc import Callable
from concurrent.futures import ThreadPoolExecutor
from functools import partial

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

#: Cancellations per backend against the real store.
CANCEL_ROUNDS = 200


class _Fake(StagedObject):
    """Records the calls; can fail a send or an abort, or hold a send open."""

    def __init__(self, *, send_fails: int = 0, abort_fails: bool = False) -> None:
        super().__init__("b", "k")
        self.events: list[str] = []
        self.send_fails = send_fails
        self.abort_fails = abort_fails
        self.entered = threading.Event()
        self.release: threading.Event | None = None

    def _send_part(self, number: int, data: bytes) -> str:
        self.events.append("send-start")
        self.entered.set()
        if self.release is not None:
            assert self.release.wait(timeout=30)
        if self.send_fails:
            self.send_fails -= 1
            raise ObjectStorageError("SlowDown")
        self.events.append("send-end")
        return f"etag-{number}"

    def _complete(self, parts: list[tuple[int, str]]) -> None:
        self.entered.set()
        if self.release is not None:
            assert self.release.wait(timeout=30)
        self.events.append("complete")

    def _abort(self) -> None:
        self.events.append("abort")
        if self.abort_fails:
            raise ObjectStorageError("AccessDenied")


class TestTheAbortAlwaysRuns:
    def test_the_abort_runs_while_the_buffer_is_still_exported(self) -> None:
        """What a writer thread holds while it copies a part: the buffer cannot be
        resized, and leaving the block must abort all the same."""
        with _Fake() as staged:
            staged.write(b"abc")
            view = memoryview(staged._buffer)
        view.release()
        assert staged.events == ["abort"]

    @pytest.mark.parametrize("ending", ["exit", "abort"])
    @pytest.mark.parametrize("call", ["write", "seal", "commit"])
    def test_an_end_waits_for_the_call_that_is_still_at_the_store(
        self, call: str, ending: str
    ) -> None:
        """A part that lands after the abort stays at the store, and an abort beside a
        completing commit has no right answer: the end comes after the call."""
        if call == "commit" and ending == "abort":
            refused: type[Exception] | None = StagedWriteStateError
        else:
            refused = None
        staged = _Fake()
        if call == "commit":
            staged.seal()
        elif call == "seal":
            staged.write(b"abc")
        staged.events.clear()
        staged.entered.clear()
        staged.release = threading.Event()
        calls: dict[str, Callable[[], None]] = {
            "write": partial(staged.write, b"x" * PART_BYTES),
            "seal": staged.seal,
            "commit": staged.commit,
        }
        end: Callable[[], None] = (
            staged.abort
            if ending == "abort"
            else partial(staged.__exit__, None, None, None)
        )
        with ThreadPoolExecutor(2) as threads:
            running = threads.submit(calls[call])
            assert staged.entered.wait(timeout=30)
            ended = threads.submit(end)
            # a correct end cannot finish here, however long this wait is
            with pytest.raises(TimeoutError):
                ended.result(timeout=0.5)
            staged.release.set()
            running.result(timeout=30)
            if refused:
                with pytest.raises(refused):
                    ended.result(timeout=30)
            else:
                ended.result(timeout=30)
        done = "complete" if call == "commit" else "send-end"
        after = [] if call == "commit" else ["abort"]
        assert staged.events[-1 - len(after) :] == [done, *after]


class TestAFailedSendEndsTheWrite:
    @pytest.mark.parametrize("call", ["write", "seal", "commit"])
    def test_nothing_more_is_taken_after_a_part_was_lost(self, call: str) -> None:
        """A part that was not stored is gone from the buffer: a later commit would make
        an object with bytes missing."""
        with _Fake(send_fails=1) as staged:
            with pytest.raises(ObjectStorageError, match="SlowDown"):
                staged.write(b"x" * PART_BYTES)
            calls: dict[str, Callable[[], None]] = {
                "write": lambda: staged.write(b"y"),
                "seal": staged.seal,
                "commit": staged.commit,
            }
            with pytest.raises(StagedWriteStateError):
                calls[call]()
        assert staged.events == ["send-start", "abort"]

    def test_a_failed_last_part_cannot_be_committed(self) -> None:
        with _Fake(send_fails=1) as staged:
            staged.write(b"abc")
            with pytest.raises(ObjectStorageError, match="SlowDown"):
                staged.commit()
            with pytest.raises(StagedWriteStateError):
                staged.commit()
        assert staged.events == ["send-start", "abort"]


class TestARefusedFileIsAbortedAtOnce:
    """The caller's refusal of a file (too large, wrong type): ``abort()`` inside the
    block, long before the block ends."""

    @pytest.mark.parametrize("sealed", [False, True])
    def test_abort_drops_the_bytes_and_the_upload_at_once(self, sealed: bool) -> None:
        with _Fake() as staged:
            staged.write(b"x" * (PART_BYTES - 1))
            if sealed:
                staged.seal()
            staged.abort()
            assert (len(staged._buffer), staged.events[-1]) == (0, "abort")
            staged.abort()  # a second refusal of the same file does nothing
            calls: tuple[Callable[[], None], ...] = (
                partial(staged.write, b"y"),
                staged.seal,
                staged.commit,
            )
            for call in calls:
                with pytest.raises(StagedWriteStateError):
                    call()
        assert staged.events.count("abort") == 1 and "complete" not in staged.events

    def test_a_committed_object_cannot_be_aborted(self) -> None:
        with _Fake() as staged:
            staged.commit()
            with pytest.raises(StagedWriteStateError):
                staged.abort()
        assert "abort" not in staged.events

    def test_a_failed_abort_is_told_to_the_caller(self) -> None:
        with _Fake(abort_fails=True) as staged:
            with pytest.raises(ObjectStorageError, match="AccessDenied"):
                staged.abort()
        assert staged.events == ["abort"]


# --- a real store -------------------------------------------------------------------


@pytest.mark.parametrize("cancel_in", ["the copy", "the send"])
def test_a_task_cancelled_mid_write_leaves_no_incomplete_upload(
    provider: S3ObjectStorageProvider, root: Minio, cancel_in: str
) -> None:
    """The task is cancelled while a worker thread still writes, ``CANCEL_ROUNDS`` times
    in all per backend: no object and no incomplete upload is left, listed after the
    worker thread has ended."""
    payload = payload_of(PART_BYTES + 1)
    mid_write = 0

    async def one(key: str, pool: ThreadPoolExecutor, delay: float) -> None:
        nonlocal mid_write
        sending = threading.Event()
        with provider.staged_put(BUCKET, key) as staged:
            send = staged._send_part

            def marked(number: int, data: bytes) -> str:
                sending.set()
                return send(number, data)

            staged._send_part = marked  # type: ignore[method-assign]
            writing = asyncio.get_running_loop().run_in_executor(
                pool, staged.write, payload
            )
            if cancel_in == "the send":
                assert await asyncio.to_thread(sending.wait, 30)
            await asyncio.sleep(delay)
            mid_write += not writing.done()
            current = asyncio.current_task()
            assert current is not None
            current.cancel()
            await writing

    async def run() -> list[str]:
        keys = []
        for number in range(CANCEL_ROUNDS // 2):
            keys.append(key := f"cancel/{uuid.uuid4()}")
            # leaving this block waits for the worker thread
            with ThreadPoolExecutor(1) as pool:
                task = asyncio.create_task(one(key, pool, (number % 10) * 0.001))
                with pytest.raises(asyncio.CancelledError):
                    await task
        return keys

    keys = asyncio.run(run())
    left = [key for key in keys if open_uploads(root, key)]
    assert left == []
    for key in keys:
        with pytest.raises(ObjectNotFoundError):
            provider.stat_object(BUCKET, key)
    assert mid_write >= CANCEL_ROUNDS // 4, "control: the cancel came during the write"


@pytest.mark.parametrize("step", ["send", "complete", "abort"])
def test_a_refusal_of_the_store_is_an_object_storage_error(
    provider: S3ObjectStorageProvider, root: Minio, step: str
) -> None:
    """The upload is removed under the writer (the bucket name, for the abort: the store
    accepts an abort of an upload it no longer has): the store refuses the step, and the
    refusal comes out as the library's error."""
    key = f"gone/{uuid.uuid4()}"
    with provider.staged_put(BUCKET, key) as staged:
        if step == "complete":
            staged.write(b"abc")
            staged.seal()
        real_bucket = staged.bucket
        if step == "abort":
            staged.bucket = f"no-such-bucket-{uuid.uuid4().hex[:8]}"
        else:
            staged._abort()
        with pytest.raises(ObjectStorageError):
            if step == "send":
                staged.write(b"x" * PART_BYTES)
            elif step == "complete":
                staged.commit()
            else:
                staged.abort()
        if step == "abort":
            staged.bucket = real_bucket
            staged._abort()
    assert open_uploads(root, key) == 0


def test_a_staged_write_to_a_missing_bucket_is_an_object_storage_error(
    provider: S3ObjectStorageProvider,
) -> None:
    with pytest.raises(ObjectStorageError):
        provider.staged_put(f"no-such-bucket-{uuid.uuid4().hex[:8]}", "k")
