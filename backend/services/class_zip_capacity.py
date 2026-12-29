"""Memory admission for large teacher submission ZIPs on a shared host."""
import asyncio
from contextlib import asynccontextmanager, contextmanager

from backend.domain.errors import DomainError, RecognitionError
from backend.llm.host_capacity import HostCapacity
from backend.tools.class_zip_memory import (
    LARGE_CLASS_ZIP, MEMORY_WAIT, PDF_RENDERED, READER_BYTES, MemoryWait, can_overlap_pdf,
    class_zip_memory_available, single_reader_available,
)
from backend.tools.file_processing import SUBMISSION_UPLOAD_MAX_BYTES


class ClassZipReaders:
    """Wait for headroom before each member. A temporary dip is not a file failure."""

    def __init__(self):
        self.active = 0
        self.preparing = set()
        self.changed = asyncio.Condition()
        self.memory = MEMORY_WAIT.get() or MemoryWait()
        self.paused = False

    @asynccontextmanager
    async def slot(self, *, pdf=False):
        from backend.llm.concurrency import read_memory
        from backend.services.submission_work_budget import current_budget, wait_for_admission

        budget = current_budget()
        async with self.changed:
            while True:
                if budget is not None:
                    budget.check()
                if self.paused:
                    raise RecognitionError("submission_memory_busy")
                if self.active:
                    memory = read_memory()
                    if memory and memory[0] >= max(512 * 1024**2, memory[1] // 4) + (self.active + 1) * READER_BYTES:
                        break
                    if pdf and memory and not self.preparing and can_overlap_pdf(*memory, self.active):
                        break
                else:
                    # Do not charge a slow sibling's OCR/model time to memory.
                    ready = single_reader_available()
                    if self.memory.expired(ready):
                        self.paused = True
                        raise RecognitionError("submission_memory_busy")
                    if ready:
                        break
                try:
                    async with asyncio.timeout(1):
                        await wait_for_admission(self.changed.wait())
                except TimeoutError:
                    pass
            self.active += 1
            ticket = object()
            self.preparing.add(ticket)

        async def rendered():
            # Concurrent pages inherit the same ticket. A late render cannot
            # release another file or resurrect a cancelled reader.
            async with self.changed:
                if ticket in self.preparing:
                    self.preparing.remove(ticket)
                    self.changed.notify_all()

        token = PDF_RENDERED.set(rendered) if pdf else None
        try:
            yield
        finally:
            if token is not None:
                PDF_RENDERED.reset(token)
            async with self.changed:
                self.preparing.discard(ticket)
                self.active -= 1
                self.changed.notify_all()


def check_stored_read(size: int, *, new_upload: bool = False) -> None:
    # Only the reserved recognition job gets the single-reader exception.
    fits = single_reader_available if LARGE_CLASS_ZIP.get() and not new_upload else class_zip_memory_available
    if size > SUBMISSION_UPLOAD_MAX_BYTES and not fits(2 * size):
        if LARGE_CLASS_ZIP.get() and not new_upload:
            raise RecognitionError("submission_memory_busy")
        code = "submission_upload_server_busy" if new_upload else "submission_archive_processing_unavailable"
        raise DomainError(code=code, status_code=503)


def read_stored_submission(storage, stored, maximum: int) -> bytes:
    from backend.storage.object import S3Storage
    check_stored_read(stored.size_bytes)
    options = {}
    if isinstance(storage, S3Storage) and (
            stored.size_bytes > SUBMISSION_UPLOAD_MAX_BYTES or "/class-zips/" in stored.storage_key):
        options["read_limit"] = min(stored.size_bytes, maximum) + 1
    with storage.open(stored.storage_key, **options) as stream:
        return stream.read(maximum + 1)


def try_zip_permit(*, new_upload: bool = False):
    """None means contention. A broken host lock is a real processing error."""
    code = "submission_upload_server_busy" if new_upload else "submission_archive_processing_unavailable"
    try:
        capacity = HostCapacity()
        try:
            return capacity.try_acquire_model("smartai:class-zip-upload" if new_upload else "smartai:class-zip-recognition", 1)
        finally:
            capacity.close()
    except (OSError, RuntimeError):
        raise DomainError(code=code, status_code=503) from None


def recognition_slot_busy() -> bool:
    """Non-blocking probe for the shared grading/recognition queue."""
    try:
        permit = try_zip_permit()
    except DomainError:
        return False  # Let the earlier ZIP publish its real error.
    if permit is None:
        return True
    permit.release()
    return False


@contextmanager
def large_zip_slot(*, new_upload: bool = False):
    permit = try_zip_permit(new_upload=new_upload)
    if permit is None:
        code = "submission_upload_server_busy" if new_upload else "submission_archive_processing_unavailable"
        raise DomainError(code=code, status_code=503)
    with permit:
        token = LARGE_CLASS_ZIP.set(not new_upload)
        try:
            yield
        finally:
            LARGE_CLASS_ZIP.reset(token)


@asynccontextmanager
async def recognition_slot(operation):
    # The normal worker reserves before claiming. A directly claimed operation
    # must still wait cooperatively, with its existing deadline and cancellation.
    reservation = getattr(operation, "zip_reservation", None)
    if reservation is not None:
        operation.zip_reservation = None
        permit = reservation.pop_all()
    else:
        from backend.services.submission_work_budget import wait_for_admission
        permit = try_zip_permit()
        while permit is None:
            await wait_for_admission(asyncio.sleep(0.5))
            permit = try_zip_permit()
    with permit:
        token = LARGE_CLASS_ZIP.set(True)
        wait_token = MEMORY_WAIT.set(MemoryWait())
        try:
            yield
        finally:
            MEMORY_WAIT.reset(wait_token)
            LARGE_CLASS_ZIP.reset(token)
