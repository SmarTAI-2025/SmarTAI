"""Single-host consumer service. Never opens a public HTTP listener."""
import asyncio
import logging
import os
import signal
import socket
from contextlib import ExitStack

from backend.config import configure_provider_proxy_environment, settings

logger = logging.getLogger(__name__)


def _notify(message):
    address = os.environ.get("NOTIFY_SOCKET")
    if address:
        with socket.socket(socket.AF_UNIX, socket.SOCK_DGRAM) as client:
            client.settimeout(1)
            client.sendto(message, "\0" + address[1:] if address.startswith("@") else address)


async def _watchdog():
    # A hung event loop cannot keep the service alive. systemd kills the
    # complete cgroup on timeout, including PDF children and stuck threads.
    interval = max(.1, int(os.environ.get("WATCHDOG_USEC", "30000000")) / 3e6)
    while True:
        await asyncio.sleep(interval)
        _notify(b"WATCHDOG=1")


async def consume(stop):
    from backend.services.account_closure import account_closure_loop
    from backend.services.worker_runtime import WorkerGroup
    from backend.services.question_sources import expire_recognition_cache

    group = WorkerGroup()
    group.start()
    stopped = asyncio.create_task(stop.wait())
    # Only process durable closure requests. No private admin routes or
    # admin credentials are mounted in the consumer.
    aux = [
        stopped, asyncio.create_task(_watchdog()), asyncio.create_task(expire_recognition_cache()),
        asyncio.create_task(account_closure_loop(frontier_only=True)),
        asyncio.create_task(account_closure_loop()),
    ]
    try:
        from backend.services.worker_http import local_listener
        async with local_listener(group.workflow) as listener:
            _notify(b"READY=1")
            done, _ = await asyncio.wait([*group.tasks, *aux, listener], return_when=asyncio.FIRST_COMPLETED)
            group.workflow.stop()
            if stopped not in done:
                raise RuntimeError("A worker loop stopped unexpectedly")
    finally:
        for task in aux:
            task.cancel()
        await asyncio.gather(*aux, return_exceptions=True)
        await group.shutdown()


async def serve():
    if settings.worker_mode != "external" or settings.grading_engine != "v2":
        raise RuntimeError("The consumer requires external mode and the v2 engine")
    configure_provider_proxy_environment(settings)
    from backend.services.demo_logging import install_demo_log_redaction
    from backend.services.admin_lifecycle import service_lifespan
    from backend.llm.host_capacity import HostCapacity
    from backend.tools.sandbox_runtime import init_sandbox_semaphore
    from backend.tools.knowledge import set_retriever
    from backend.knowledge.retriever import CombinedKnowledgeRetriever
    from backend.db.session import database_ready
    from backend.services.host_budget import check_worker_limits

    install_demo_log_redaction()
    check_worker_limits()
    stop = asyncio.Event()
    loop = asyncio.get_running_loop()
    for signum in (signal.SIGINT, signal.SIGTERM):
        loop.add_signal_handler(signum, stop.set)
    with ExitStack() as stack:
        host = HostCapacity()
        stack.callback(host.close)
        singleton = host.try_acquire_model("smartai:external-consumer", 1)
        if singleton is None:
            raise RuntimeError("Another consumer owns this host")
        stack.enter_context(singleton)
        async with service_lifespan():
            if not database_ready():
                raise RuntimeError("Consumer database unavailable")
            init_sandbox_semaphore(limit=int(os.environ.get("SMARTAI_SANDBOX_CONCURRENCY", "8")))
            set_retriever(CombinedKnowledgeRetriever())
            await consume(stop)


if __name__ == "__main__":
    logging.basicConfig(level=logging.INFO)
    asyncio.run(serve())
