"""Memory admission for large class archives. Only short, exclusive work may borrow headroom."""
from __future__ import annotations

import asyncio
import io
import sys
import tempfile
import weakref
import zipfile
from contextvars import ContextVar

from backend.domain.errors import RecognitionError
from backend.llm import concurrency

MIB = 1024**2
LARGE_CLASS_ZIP = ContextVar("large_class_zip", default=False)
PDF_RENDERED = ContextVar("class_zip_pdf_rendered", default=None)
READER_BYTES = 256 * MIB  # 192 MiB worker growth + startup and transport.
IMAGE_BYTES = 384 * MIB  # 320 MiB worker growth + startup and transport.
SINGLE_READER_FLOOR = 550 * MIB
MEMORY_WAIT_SECONDS = 120.0


class MemoryWait:
    """Bound one continuous memory shortage, not time spent doing useful work."""

    def __init__(self):
        self.since = None

    def expired(self, ready: bool) -> bool:
        if ready:
            self.since = None
            return False
        now = asyncio.get_running_loop().time()
        if self.since is None:
            self.since = now
        return now - self.since >= MEMORY_WAIT_SECONDS


# Share only within this recognition attempt. A page, file or concurrent
# waiter cannot restart the timer while the host remains under pressure.
MEMORY_WAIT: ContextVar[MemoryWait | None] = ContextVar("class_zip_memory_wait", default=None)


def deferred_reader(data: bytes) -> zipfile.ZipFile:
    """Keep one seekable archive for all callbacks, without pinning up to 150 MiB.

    In the small Linux worker, use an unlinked file on the data disk. /tmp
    may be tmpfs. ZipFile synchronizes seek/read across its member streams.
    A failed spool can still use the same validated, memory-gated input.
    """
    sample = concurrency.read_memory() if LARGE_CLASS_ZIP.get() else None
    if sys.platform.startswith("linux") and sample and sample[1] <= 2048 * MIB:
        try:
            stream = tempfile.TemporaryFile(dir="/var/tmp")
            try:
                if stream.write(data) != len(data):
                    raise OSError("Short class ZIP write")
                stream.flush()
                reader = zipfile.ZipFile(stream)
            except BaseException:
                stream.close()
                raise
            # ZipFile does not close a caller-owned stream. The final loader
            # releases it even on cancellation or a failed member read.
            weakref.finalize(reader, stream.close)
            return reader
        except OSError:
            pass
    return zipfile.ZipFile(io.BytesIO(data))


def class_zip_memory_available(working_bytes: int) -> bool:
    sample = concurrency.read_memory()
    if sample is None:
        return True
    available, total = sample
    return available >= max(512 * MIB, total // 4) + working_bytes


def _exclusive_fits(available: int, total: int, working_bytes: int) -> bool:
    # At the floor a single peak leaves a budget of 294 MiB for PDFs,
    # 250 MiB for a two-copy ZIP read, or 166 MiB for an isolated image.
    # Do not extend the exception to work larger than the measured envelope.
    return (1536 * MIB <= total <= 2048 * MIB
            and available >= SINGLE_READER_FLOOR and working_bytes <= IMAGE_BYTES
            and concurrency.memory_pressure_clear())


def single_reader_available(working_bytes: int = READER_BYTES) -> bool:
    """Admit just one reader on a quiet small host, keeping the full peak allowance."""
    sample = concurrency.read_memory()
    if sample is None:
        return True
    available, total = sample
    if available >= max(512 * MIB, total // 4) + working_bytes:
        return True
    return _exclusive_fits(available, total, working_bytes)


def can_overlap_pdf(available: int, total: int, rendered: int) -> bool:
    # After the first render, native peaks are separately gated in acquire_worker.
    # Reserve 64 MiB per PDF for the original, transport and page buffers.
    # Include the incoming file above the floor: it is loaded before the
    # worker checks memory again. Its buffers already count in READER_BYTES.
    buffers = 64 * MIB
    return _exclusive_fits(available - (rendered + 1) * buffers, total, READER_BYTES + rendered * buffers)


def worker_plan(*, image: bool, office: bool = False) -> tuple[int, tuple[str, ...]] | None:
    """Return native slots and limits, or wait without taking any slot.

    A full-size transparent image can have decoded, RGB and alpha planes
    alive together. Allow that peak only with exclusive access to both slots.
    Ordinary rendering retains the existing 192 MiB child address-space cap.
    """
    if not LARGE_CLASS_ZIP.get():
        return 1, ()
    sample = concurrency.read_memory()
    if sample is None:
        return 1, () if office else ("--class-zip",)
    available, total = sample
    reserve = max(512 * MIB, total // 4)
    # 320 MiB extra address space plus 64 MiB for startup and IPC. This
    # exception lasts only until the child has been reaped, never model I/O.
    normal = available >= reserve + READER_BYTES
    if not normal and not _exclusive_fits(available, total, IMAGE_BYTES if image or office else READER_BYTES):
        return None
    if office:
        # Keep the normal Office limit unless borrowing the small host's reserve.
        return (1, ()) if normal else (2, ("--class-zip",))
    if image:
        # One image uses less than the two concurrent 256 MiB workers
        # normally admitted here. Never fall back to an undersized decoder.
        return 2, ("--image-workspace", "--class-zip")
    return (1 if normal else 2), ("--class-zip",)


async def acquire_worker(
    slots, *, wait: bool, timeout: float | None = None, image: bool = False, office: bool = False,
) -> tuple[int, tuple[str, ...]] | None:
    """Take all required permits without an await in between. Never hold one while queued."""
    from backend.services.submission_work_budget import current_budget, wait_for_admission

    budget = current_budget()
    loop = asyncio.get_running_loop()
    deadline = loop.time() + timeout if timeout is not None else None
    memory = (MEMORY_WAIT.get() or MemoryWait()) if LARGE_CLASS_ZIP.get() and wait else None
    while True:
        if budget is not None:
            budget.check()
        plan = worker_plan(image=image, office=office)
        if memory is not None and memory.expired(plan is not None):
            raise RecognitionError("submission_memory_busy")
        if plan is not None and slots.acquire(blocking=False):
            count, args = plan
            if count == 1 or slots.acquire(blocking=False):
                return count, args
            slots.release()
        if not wait or (deadline is not None and loop.time() >= deadline):
            return None
        await wait_for_admission(asyncio.sleep(0.2 if plan is None else 0.02))
