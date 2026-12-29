"""Keep image preparation ahead of sends without rendering an entire class.

One window belongs to one recognition operation. It never owns model slots,
changes request tickets, or holds a PDF worker while waiting.
"""
import asyncio
import time
from contextlib import asynccontextmanager

from backend.llm.concurrency import HARD_LIMIT, MEMORY_PER_CALL, read_memory
from backend.services.submission_work_budget import current_budget, local_slot
from backend.tools.class_zip_memory import PDF_RENDERED

_READER_BYTES = 256 * 1024**2  # One PDF reader's working allowance.


class SubmissionPageWindow:
    def __init__(self):
        self.active = 0
        self.waiting = {}
        self.sample_at = -float("inf")
        self.headroom = None
        self.first_render = asyncio.Lock()
        self.rendered = False

    def limit(self):
        now = time.monotonic()
        if now - self.sample_at >= 1:
            sample = read_memory()
            self.headroom = None if sample is None else max(0, sample[0] - max(512 * 1024**2, sample[1] // 4))
            self.sample_at = now
        if self.headroom is None or self.headroom >= HARD_LIMIT * MEMORY_PER_CALL:
            return None
        scheduler = getattr(asyncio.get_running_loop(), "_smartai_model_scheduler", None)
        sending = scheduler.active if scheduler else 0
        queued = scheduler.queue if scheduler else ()
        # Keep the renderers ahead of a healthy five-call pipeline. Where
        # even those calls don't fit, prepare only one extra wave.
        lanes = max(sending, min(5, self.headroom // MEMORY_PER_CALL))
        if sending and len(queued) >= sending:
            lanes = sending
        if self.headroom < 5 * MEMORY_PER_CALL and lanes <= 5:
            ahead = max(2, lanes)
        else:
            ahead = max(8, 3 * lanes)
        # request_memory includes a fixed response allowance. Only count
        # the payload component here, not that future allocation again.
        queued_bytes = sum(max(0, w.memory - MEMORY_PER_CALL) for w in queued)
        if queued_bytes > max(MEMORY_PER_CALL // 2, self.headroom // 4):
            ahead = 2  # Keep both render workers supplied as send slots turn over.
        return max(2, lanes) + ahead

    def _fill(self):
        if not self.waiting:
            return
        limit = self.limit()
        while self.waiting and (limit is None or self.active < limit):
            turn = next(iter(self.waiting))
            del self.waiting[turn]
            if not turn.done():
                self.active += 1
                turn.set_result(None)

    async def __aenter__(self):
        turn = asyncio.get_running_loop().create_future()
        self.waiting[turn] = None
        self._fill()
        try:
            await turn
        except BaseException:
            if not turn.cancelled():
                self.active -= 1  # Cancellation raced a permit handoff.
            else:
                self.waiting.pop(turn, None)  # A release may already have skipped it.
            self._fill()
            raise

    async def __aexit__(self, *_):
        self.active -= 1
        self._fill()


@asynccontextmanager
async def rendering_page():
    async with _render_slot():
        yield
    if rendered := PDF_RENDERED.get():
        await rendered()


@asynccontextmanager
async def _render_slot():
    """Avoid overlapping the first two render peaks on a constrained host.

    Release on obtaining the image, before any model or network wait. Once
    primed, the existing worker pool can render at full speed.
    """
    budget = current_budget()
    window = budget.page_window if budget is not None else None
    if (window is not None and not window.rendered and window.headroom is not None
            and window.headroom < _READER_BYTES):
        async with local_slot(window.first_render):
            if not window.rendered:
                yield
                window.rendered = True
                return
    yield


@asynccontextmanager
async def preparing_page():
    budget = current_budget()
    if budget is None or budget.operation_type != "submission_recognition":
        yield
        return
    budget.check()
    if budget.page_window is None:
        budget.page_window = SubmissionPageWindow()
    async with local_slot(budget.page_window):
        budget.check()
        yield
