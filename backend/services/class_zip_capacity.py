"""Memory admission for large teacher submission ZIPs on a shared host."""
import asyncio
from contextlib import asynccontextmanager, contextmanager

from backend.domain.errors import DomainError
from backend.llm.host_capacity import HostCapacity
from backend.tools.file_processing import LARGE_CLASS_ZIP, SUBMISSION_UPLOAD_MAX_BYTES, class_zip_memory_available


PDF_READER_BYTES = 256 * 1024**2


class ClassZipReaders:
    """Reserve working memory for in-flight PDFs before launching another reader."""

    def __init__(self):
        self.active = 0
        self.changed = asyncio.Condition()

    @asynccontextmanager
    async def slot(self):
        from backend.llm.concurrency import read_memory
        from backend.services.submission_work_budget import wait_for_admission

        async with self.changed:
            while self.active:
                memory = read_memory()
                if memory is not None:
                    available, total = memory
                    if available >= max(512 * 1024**2, total // 4) + (self.active + 1) * PDF_READER_BYTES:
                        break
                try:
                    await wait_for_admission(asyncio.wait_for(self.changed.wait(), timeout=1))
                except TimeoutError:
                    pass
            self.active += 1
        try:
            yield
        finally:
            async with self.changed:
                self.active -= 1
                self.changed.notify_all()


def check_stored_read(size: int, *, new_upload: bool = False) -> None:
    if size > SUBMISSION_UPLOAD_MAX_BYTES and not class_zip_memory_available(2 * size):
        code = "submission_upload_server_busy" if new_upload else "submission_archive_processing_unavailable"
        raise DomainError(code=code, status_code=503)


def read_stored_submission(storage, stored, maximum: int) -> bytes:
    from backend.storage.object import S3Storage
    check_stored_read(stored.size_bytes)
    options = {}
    if isinstance(storage, S3Storage) and stored.size_bytes > SUBMISSION_UPLOAD_MAX_BYTES:
        options["read_limit"] = min(stored.size_bytes, maximum) + 1
    with storage.open(stored.storage_key, **options) as stream:
        return stream.read(maximum + 1)


@contextmanager
def large_zip_slot(*, new_upload: bool = False):
    code = "submission_upload_server_busy" if new_upload else "submission_archive_processing_unavailable"
    try:
        capacity = HostCapacity()
        try:
            permit = capacity.try_acquire_model("smartai:class-zip-upload" if new_upload else "smartai:class-zip-recognition", 1)
        finally:
            capacity.close()
    except (OSError, RuntimeError):
        raise DomainError(code=code, status_code=503) from None
    if permit is None:
        raise DomainError(code=code, status_code=503)
    with permit:
        token = LARGE_CLASS_ZIP.set(not new_upload)
        try:
            yield
        finally:
            LARGE_CLASS_ZIP.reset(token)
