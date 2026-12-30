"""A staged write: bytes go to the store piece by piece and become an object only on commit.

``with provider.staged_put(bucket, key) as staged:`` then ``staged.write(piece)`` any
number of times, ``staged.seal()`` when the last byte is written, and ``staged.commit()``
once. Leaving the block without a call to ``commit`` (an exception, an early return, a
cancelled task) aborts the write: the store keeps no object and no parts.
``staged.abort()`` does the same at once, for a file that is refused while the block goes
on. An abort that the store did not take can be tried again: by another ``abort()``, and
by the block exit.

At most one part (``PART_BYTES``) is held in memory while writing, and NOTHING after
``seal()`` or ``abort()``: a caller that commits many staged writes together (after its
own records are stored) holds no bytes of the sealed ones. The total length need not be
known.

One writer, calls in order. An abort (and so the end of the block) may come from another
thread while a call is still running, as when an asyncio task is cancelled during
``asyncio.to_thread(staged.write, piece)``: it WAITS for that call. A part that reaches
the store after the abort would stay there as an incomplete upload.

Every call here blocks. ``abort()`` and the block exit do store I/O too (and can wait for
a running call), so an asyncio caller runs them in a thread, like ``write`` and
``commit``: after a commit, or after an abort that succeeded, the block exit does none.

A process that is killed aborts nothing: the store needs a lifecycle rule that expires
incomplete multipart uploads.

Backends implement three small steps (send one part, complete, abort); this class owns
the buffering and the life cycle, so both backends behave the same.
"""

from __future__ import annotations

import logging
import threading
from abc import ABC, abstractmethod
from types import TracebackType
from typing import Literal, Self

from audittrace_object_storage.types import ObjectStorageError

logger = logging.getLogger(__name__)

#: The size of every part but the last. 5 MiB is the least S3 and MinIO accept.
PART_BYTES = 5 * 1024 * 1024

#: ``failed``: a part was not stored, or an abort was not taken. Only an abort is left.
_State = Literal["open", "sealed", "failed", "committed", "aborted"]


class StagedWriteStateError(ObjectStorageError):
    """A call that the staged write can no longer take: it is committed, aborted, or a
    part of it could not be stored."""


class StagedObject(ABC):
    """One staged write."""

    def __init__(self, bucket: str, key: str) -> None:
        self.bucket, self.key = bucket, key
        self.bytes_written = 0
        self._buffer = bytearray()
        self._parts: list[tuple[int, str]] = []
        self._state: _State = "open"
        # held for the whole of every call that talks to the store
        self._lock = threading.RLock()

    @abstractmethod
    def _send_part(self, number: int, data: bytes) -> str:
        """Send one part; return its ETag."""

    @abstractmethod
    def _complete(self, parts: list[tuple[int, str]]) -> None:
        """Make the parts one object."""

    @abstractmethod
    def _abort(self) -> None:
        """Drop the upload and every part of it."""

    def _require(self, call: str, *states: _State) -> None:
        if self._state not in states:
            raise StagedWriteStateError(
                f"{call} on a staged object that is {self._state}"
            )

    def write(self, piece: bytes) -> None:
        """Take the next bytes; send every full part."""
        with self._lock:
            self._require("write", "open")
            self._buffer += piece
            self.bytes_written += len(piece)
            while len(self._buffer) >= PART_BYTES:
                self._flush(PART_BYTES)

    def _flush(self, size: int) -> None:
        with memoryview(self._buffer) as whole, whole[:size] as head:
            data = bytes(head)  # ONE copy; a slice of the bytearray would be a second
        del self._buffer[:size]
        number = len(self._parts) + 1
        previous, self._state = self._state, "failed"  # stays so if the send raises
        self._parts.append((number, self._send_part(number, data)))
        self._state = previous

    def seal(self) -> None:
        """The last byte is written: send what is left. No object until ``commit``."""
        with self._lock:
            self._require("seal", "open")
            if self._buffer or not self._parts:
                # the last part may be short, or empty for 0 bytes
                self._flush(len(self._buffer))
            self._state = "sealed"

    def commit(self) -> None:
        """Make the object (sealing first if needed)."""
        with self._lock:
            if self._state == "open":
                self.seal()
            self._require("commit", "sealed")
            self._complete(self._parts)
            self._state = "committed"

    def abort(self) -> None:
        """Drop the write now: the bytes held here and every part at the store.

        A store that refuses the abort raises, and the abort can be called again (the
        block exit does so). After an abort that succeeded, a call does nothing.
        """
        with self._lock:
            if self._state == "aborted":
                return
            self._require("abort", "open", "sealed", "failed")
            self._state = "failed"  # stays so if the store does not take the abort
            # a new buffer: clearing the old one raises while anything still views it
            self._buffer = bytearray()
            self._abort()
            self._state = "aborted"

    def __enter__(self) -> Self:
        return self

    def __exit__(
        self,
        exc_type: type[BaseException] | None,
        exc: BaseException | None,
        tb: TracebackType | None,
    ) -> None:
        with self._lock:
            if self._state == "committed":
                return
            try:
                self.abort()
            except Exception:
                # The parts may still be at the store: say so, with the stack. An
                # exception already on its way out is not replaced by this one.
                logger.exception(
                    "staged write abort failed",
                    extra={"bucket": self.bucket, "key": self.key},
                )
                if exc is None:
                    raise
