"""Cross-process admission for a single Linux host in external-worker mode."""
import asyncio
import sys
import threading
from contextlib import ExitStack, asynccontextmanager, contextmanager
from pathlib import Path

from backend.config import settings
from backend.domain.errors import DomainError
from backend.llm.host_capacity import HostCapacity

MIB = 1024**2


def cgroup_room(proc=Path("/proc"), root=Path("/sys/fs/cgroup"), *, require_leaf=False):
    group = next(line[3:] for line in (proc / "self/cgroup").read_text().splitlines()
                 if line.startswith("0::/"))
    if ".." in Path(group).parts or "memory" not in (root / "cgroup.controllers").read_text().split():
        raise RuntimeError("No usable cgroup v2 memory controller")
    path = root / group.lstrip("/")
    if require_leaf and (path == root or (path / "memory.max").read_text().strip() == "max"):
        raise RuntimeError("Set a dedicated worker memory.max")
    room = ceiling = sys.maxsize
    while True:
        for name in ("memory.max", "memory.high"):
            bound = path / name
            if path == root and not bound.exists():
                continue
            value = bound.read_text().strip()
            if value != "max":
                current = int((path / "memory.current").read_text())
                room = min(room, int(value) - current)
                if name == "memory.max":
                    ceiling = min(ceiling, int(value))
        if path == root:
            return room, ceiling
        path = path.parent


def check_worker_limits():
    if settings.runtime_environment != "production":
        return
    from backend.llm.concurrency import read_memory
    if not sys.platform.startswith("linux") or not settings.database_heavy:
        raise RuntimeError("External production workers require Linux and PostgreSQL")
    memory = read_memory()
    room, ceiling = cgroup_room(require_leaf=True)
    if not memory or room <= 0 or ceiling > memory[1] - max(512 * MIB, memory[1] // 4):
        raise RuntimeError("Configure a separate worker cgroup with a finite memory maximum")


def headroom():
    from backend.llm.concurrency import read_memory
    memory = read_memory()
    if memory is None:
        if settings.runtime_environment == "production":
            return 0
        import psutil
        host = psutil.virtual_memory()
        memory = host.available, host.total
    available, total = memory
    free = available - max(512 * MIB, total // 4)
    if sys.platform.startswith("linux"):
        try:
            room, _ = cgroup_room()
        except (OSError, ValueError, StopIteration, RuntimeError):
            # An unreadable bound must never grant an unbounded permit.
            return 0
        free = min(free, room - 32 * MIB)
    return free


def try_reserve(kind, cost, *, limit=128):
    """Callers must retain the lease until work and subprocess cleanup finish."""
    with ExitStack() as stack:
        host = HostCapacity()
        stack.callback(host.close)
        capacity = HostCapacity(host.directory / "peak-v1")
        stack.callback(capacity.close)
        return capacity.try_reserve_bytes(kind, cost, headroom, limit=limit)


class UploadAdmission:
    """Reserve downloads and multipart work before materializing large bodies."""

    def __init__(self, app):
        self.app = app

    async def __call__(self, scope, receive, send):
        if scope["type"] != "http":
            return await self.app(scope, receive, send)
        from starlette.datastructures import Headers
        from starlette.responses import JSONResponse
        headers = Headers(scope=scope)
        if scope["method"] == "GET":
            permit = try_reserve("download", 128 * MIB)
            code = "server_capacity_full"
        elif headers.get("content-type", "").lower().startswith("multipart/form-data"):
            try:
                length = int(headers.get("content-length", ""))
            except ValueError:
                length = 0
            cost = 2 * min(160 * MIB, length if length > 0 else 160 * MIB)
            permit = try_reserve("upload", max(cost, 4 * MIB))
            code = "submission_upload_server_busy"
        else:
            return await self.app(scope, receive, send)
        if permit is None:
            response = JSONResponse({"detail": {"code": code}},
                                    status_code=503, headers={"Retry-After": "3"})
            return await response(scope, receive, send)
        with permit:
            return await self.app(scope, receive, send)


class MediaSlots:
    """Drop-in nonblocking semaphore. Every media permit has the same cost."""

    def __init__(self, limit):
        self.limit = limit
        self._lock = threading.Lock()
        self._leases = []

    def acquire(self, *, blocking):
        if blocking:
            raise ValueError("Media slots require cooperative admission")
        with self._lock:
            if len(self._leases) >= self.limit:
                return False
            lease = None
            if settings.worker_mode == "external":
                lease = try_reserve("media", 256 * MIB, limit=self.limit)
                if lease is None:
                    return False
            self._leases.append(lease)
            return True

    def release(self):
        with self._lock:
            if not self._leases:
                raise ValueError("Unowned media slot")
            lease = self._leases.pop()
            if lease is not None:
                lease.release()


@contextmanager
def reserve_now(kind, cost, *, code="server_capacity_full"):
    if settings.worker_mode == "embedded" or cost <= 0:
        yield
        return
    lease = try_reserve(kind, cost)
    if lease is None:
        raise DomainError(code=code, status_code=503)
    with lease:
        yield


@asynccontextmanager
async def reserve(kind, cost, *, limit=128):
    if settings.worker_mode == "embedded":
        yield
        return
    from backend.services.submission_work_budget import wait_for_admission
    async with asyncio.timeout(30):
        while (lease := try_reserve(kind, cost, limit=limit)) is None:
            await wait_for_admission(asyncio.sleep(.1))
    with lease:
        yield


class _CombinedLease(ExitStack):
    def release(self):
        self.close()


def reserve_model(host, cost):
    """Wrap the existing model slot before recording an actual paced start."""
    if settings.worker_mode == "embedded":
        return host
    with _CombinedLease() as held:
        held.callback(host.release)
        peak = try_reserve("model", cost)
        if peak is None:
            return None
        held.enter_context(peak)
        return held.pop_all()
