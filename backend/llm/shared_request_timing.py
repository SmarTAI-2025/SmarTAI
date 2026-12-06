"""Local timing evidence for one reserved shared-model generation request."""
import logging
from time import monotonic, time_ns

from backend.services.execution_control import current_execution
from backend.services.submission_work_budget import current_budget

logger = logging.getLogger(__name__)


class SharedRequestTiming:
    def __init__(self, charge_id: str):
        self.charge_id = charge_id
        operation = current_execution() or current_budget()
        self.job_id = operation.job_id if operation is not None else "-"
        self.started = monotonic()
        self.last = self.started
        self.phase = "none"
        self._sending_post = False
        self.mark("reserved")

    def mark(self, phase: str, *, status: int | None = None):
        now = monotonic()
        logger.info(
            "shared_model_timing charge_id=%s job_id=%s phase=%s unix_ms=%d "
            "elapsed_ms=%.1f previous=%s previous_ms=%.1f http_status=%s",
            self.charge_id, self.job_id, phase, time_ns() // 1_000_000,
            (now - self.started) * 1000, self.phase, (now - self.last) * 1000,
            status if status is not None else "-",
        )
        self.phase, self.last = phase, now

    async def trace(self, event: str, info: dict):
        # Proxy CONNECT uses the POST's trace extension too. Only the POST
        # writes model input. Never log trace-info (it can contain headers).
        if event in ("http11.send_request_body.started", "http2.send_request_body.started"):
            self._sending_post = getattr(info.get("request"), "method", None) == b"POST"
        elif self._sending_post and event in ("http11.send_request_body.complete", "http2.send_request_body.complete"):
            self._sending_post = False
            self.mark("request_body_sent")
