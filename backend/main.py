# backend/main.py
"""
SmarTAI FastAPI application entry point.

Runs the V2 agents/skills/tools architecture exclusively. The legacy V1
routers (backend/routers/* + backend/correct/*) have been removed from the
codebase post-migration; only `SMARTAI_GRADING_ENGINE=v2` is valid here.
"""
import sys
import os
import logging
import random

sys.path.append(os.path.dirname(os.path.dirname(os.path.abspath(__file__))))

# ─── Proxy MUST be set before ANY Google/LangChain imports ────────────────────
# Google's HTTP client reads standard proxy variables during initialization.
from backend.config import (
    configure_provider_proxy_environment,
    settings as _settings,
)

configure_provider_proxy_environment(_settings)

from fastapi import FastAPI
from fastapi.exceptions import RequestValidationError
from fastapi.middleware.cors import CORSMiddleware

logging.basicConfig(level=logging.INFO)
logger = logging.getLogger(__name__)


def create_app() -> FastAPI:
    app = FastAPI(title="SmarTAI")
    from backend.api.errors import request_validation_error_response
    app.add_exception_handler(RequestValidationError, request_validation_error_response)
    from backend.services.demo_logging import DemoLoggingMiddleware, install_demo_log_redaction
    install_demo_log_redaction()
    app.add_middleware(DemoLoggingMiddleware)

    # ─── Engine guard ─────────────────────────────────────────────────────
    # V1 routers were removed in the post-migration cleanup. We refuse to
    # start under the old engine setting rather than crash later on a missing
    # `backend.routers` module — gives a clearer error message.
    from backend.config import settings
    engine = settings.grading_engine
    if engine != "v2":
        raise RuntimeError(
            f"Invalid SMARTAI_GRADING_ENGINE={engine!r}; only 'v2' is supported "
            f"(V1 routers were removed). Unset the env var or set it to 'v2'."
        )
    logger.info(f"Starting SmarTAI with GRADING_ENGINE={engine}")
    if settings.http_proxy or settings.https_proxy:
        # Proxy URLs can contain credentials.  Keep startup diagnostics useful
        # without copying the configured value into ordinary logs.
        logger.info("HTTP proxy enabled")

    # ── Wire up task-scoped knowledge retriever (RAG MVP) ─────────────
    # Replaces the default NoOpRetriever set in backend/tools/knowledge.py.
    # Pure in-memory; chunks + vectors live keyed by task_id so grading
    # skills can scope retrieval via `scope=self.task_id`. State is lost
    # on process restart — by design (matches "测一两个 task 退出失效").
    from backend.knowledge.retriever import CombinedKnowledgeRetriever
    from backend.tools.knowledge import set_retriever
    set_retriever(CombinedKnowledgeRetriever())

    # ── V2: new agents/skills/tools architecture ──────────────────────
    # The /tasks façade uses the normalized repositories/services directly.
    # Retained course-enrollment/student/assignment HTTP workflows are never
    # mounted here. Their contract tests use a separate, test-only app.
    from backend.api.auth import router as auth_router
    from backend.api.courses import public_router as courses_router
    from backend.api.knowledge import router as knowledge_router, assignment_router as assignment_knowledge_router
    from backend.api.experts import router as experts_router
    from backend.api.ocr_providers import router as ocr_providers_router
    from backend.api.tasks import router as tasks_router
    from backend.api.task_preparation import router as task_preparation_router
    from backend.api.materials import router as materials_router
    from backend.api.tags import router as tags_router
    from backend.api.analytics import router as analytics_router

    app.include_router(auth_router)
    if settings.runtime_environment != "production":
        from backend.api.users import router as users_router
        app.include_router(users_router)
    app.include_router(courses_router)
    # The public production app deliberately has no administrator surface.
    # Tests/local development may opt in to exercise the API contract; the
    # deployed console uses backend.private_main instead.
    if settings.runtime_environment != "production":
        from backend.api.admin import router as admin_router
        app.include_router(admin_router)
        from backend.api.admin_accounts import router as admin_accounts_router
        app.include_router(admin_accounts_router)
    app.include_router(knowledge_router)
    app.include_router(assignment_knowledge_router)
    app.include_router(experts_router)
    app.include_router(ocr_providers_router)
    from backend.api.collections import router as collection_router, protect_published_inputs
    from fastapi import Depends
    app.include_router(collection_router)
    from backend.api.student_work import router as student_work_router
    app.include_router(student_work_router)
    for task_router in (tasks_router, task_preparation_router):
        app.include_router(task_router, dependencies=[Depends(protect_published_inputs)])
    app.include_router(materials_router)
    app.include_router(tags_router)
    app.include_router(analytics_router)

    logger.info(
        "V2 routers loaded: auth, course-labels, "
        "knowledge, experts, ocr-providers, tasks, task-preparation, "
        "course-materials, tags, analytics"
    )

    # ─── CORS ─────────────────────────────────────────────────────────────
    origins = settings.frontend_urls.split(",")
    app.add_middleware(
        CORSMiddleware,
        allow_origins=origins,
        allow_credentials=True,
        allow_methods=["*"],
        allow_headers=["*"],
    )

    # ─── Health / root ────────────────────────────────────────────────────
    @app.get("/")
    def read_root():
        return {
            "message": "SmarTAI Backend is running",
            "engine": engine,
            "status": "success",
        }

    @app.get("/health")
    async def health_check():
        import psutil
        process = psutil.Process(os.getpid())
        memory_info = process.memory_info()
        return {
            "status": "healthy",
            "engine": engine,
            "memory_usage_mb": round(memory_info.rss / 1024 / 1024, 2),
            "cpu_percent": process.cpu_percent(),
            "workflow_timeout_minutes": {
                "question_preparation": settings.question_preparation_timeout_minutes,
                "submission_recognition": settings.submission_recognition_timeout_minutes,
                "grading": settings.grading_timeout_minutes,
                "knowledge_ingestion": settings.knowledge_ingestion_timeout_minutes,
            },
        }

    @app.get("/ready")
    async def readiness_check():
        from fastapi.responses import JSONResponse
        from backend.db.session import database_ready, admin_schema_ready
        from backend.storage import get_storage
        database_ok = database_ready() and admin_schema_ready()
        storage_ok = get_storage().ready()
        payload = {"status": "ready" if database_ok and storage_ok else "not_ready",
                   "database": database_ok, "storage": storage_ok}
        return JSONResponse(payload, status_code=200 if database_ok and storage_ok else 503)

    # ─── Sandbox concurrency cap ──────────────────────────────────────────
    # The grading pipeline fans out via nested asyncio.gather (students ×
    # questions × test cases) — without a global semaphore, a single batch can
    # spawn hundreds of subprocesses and OOM the host. 8 is a conservative
    # default; tunable via SMARTAI_SANDBOX_CONCURRENCY env var.
    @app.on_event("startup")
    async def _init_sandbox():
        from backend.tools.sandbox_runtime import init_sandbox_semaphore
        limit = int(os.environ.get("SMARTAI_SANDBOX_CONCURRENCY", "8"))
        init_sandbox_semaphore(limit=limit)

    # ─── Seed only after maintenance guard and schema gate are held ───────
    @app.on_event("startup")
    async def _seed_local_accounts():
        try:
            if settings.database_auto_create:
                from backend.db.session import create_schema
                create_schema()
            from backend.auth.seed import seed_test_users
            seed_test_users()
        except Exception as e:
            logger.warning(f"test users seeding skipped: {e}")

    # Guest expiry must work even when the private admin service is disabled.
    _frontier_cleanup = {"task": None}

    @app.on_event("startup")
    async def _start_frontier_cleanup():
        import asyncio
        from backend.services.account_closure import account_closure_loop
        _frontier_cleanup["task"] = asyncio.create_task(account_closure_loop(frontier_only=True))

    @app.on_event("shutdown")
    async def _stop_frontier_cleanup():
        import asyncio
        from contextlib import suppress
        task = _frontier_cleanup["task"]
        if task is not None:
            task.cancel()
            with suppress(asyncio.CancelledError):
                await task

    # ─── Recognition cache lifecycle ─────────────────────────────────────
    _recognition_cache_cleanup = {"task": None}

    @app.on_event("startup")
    async def _start_recognition_cache_cleanup():
        import asyncio
        from backend.services.question_sources import expire_recognition_cache
        _recognition_cache_cleanup["task"] = asyncio.create_task(expire_recognition_cache())

    @app.on_event("shutdown")
    async def _stop_recognition_cache_cleanup():
        import asyncio
        from contextlib import suppress
        task = _recognition_cache_cleanup["task"]
        if task is not None:
            task.cancel()
            with suppress(asyncio.CancelledError):
                await task

    # ─── Grading worker lifecycle (Task 7) ────────────────────────────────
    # One poller per process claims queued grading runs through the DB lease
    # predicate, so multiple processes are safe and shutdown simply stops
    # claiming new work (no unexpired lease is released). The loop is best-
    # effort: a crashed process leaves its lease to expire, after which another
    # worker reclaims the run.
    _grading_worker: dict[str, object] = {"task": None}

    @app.on_event("startup")
    async def _start_grading_worker():
        import asyncio as _asyncio
        from backend.config import settings as _s
        from backend.services.grading_runs import worker_loop

        async def _run():
            try:
                await worker_loop(worker_id=_s.grading_worker_id)
            except _asyncio.CancelledError:
                raise
            except Exception:
                logger.exception("grading worker loop exited")

        _grading_worker["task"] = _asyncio.create_task(_run())

    @app.on_event("shutdown")
    async def _stop_grading_worker():
        import asyncio as _asyncio

        task = _grading_worker.get("task")
        if task is not None:
            task.cancel()
            try:
                await task
            except _asyncio.CancelledError:
                pass
            except Exception:
                pass

    # ─── Durable workflow-operation worker (DB-W2-2) ──────────────────
    # Only operation types with restart-safe handlers are registered. Adding a
    # mapping is the cutover from request-memory dispatch to durable polling.
    _workflow_worker: dict[str, object] = {"worker": None, "task": None}

    @app.on_event("startup")
    async def _start_workflow_worker():
        import asyncio as _asyncio
        from backend.services.workflow_worker import WorkflowWorker
        from backend.services.source_cleanup import (
            run_source_cleanup,
            run_source_replacement_cleanup,
            run_source_reservation_cleanup,
        )
        from backend.services.task_deletion import run_task_deletion
        from backend.services.question_stem_save import QUESTION_STEM_SAVE_OPERATION, run as run_question_stem_save
        from backend.services.task_facade import (
            run_durable_problem_extraction,
            run_durable_submission_recognition,
        )
        from backend.api.task_preparation import (
            run_durable_ai_completion,
            run_durable_material_import,
            run_durable_question_preparation,
        )

        from backend.api.student_work import run_student_recognition
        worker = WorkflowWorker(handlers={
            "student_recognition": run_student_recognition,
            "problem_extraction": run_durable_problem_extraction,
            "submission_recognition": run_durable_submission_recognition,
            "material_import": run_durable_material_import,
            "ai_completion": run_durable_ai_completion,
            "question_preparation": run_durable_question_preparation,
            QUESTION_STEM_SAVE_OPERATION: run_question_stem_save,
            "source_cleanup": run_source_cleanup,
            "source_replacement_cleanup": run_source_replacement_cleanup,
            "source_reservation_cleanup": run_source_reservation_cleanup,
            "task_delete": run_task_deletion,
        })
        _workflow_worker["worker"] = worker
        app.state.workflow_worker = worker
        _workflow_worker["task"] = _asyncio.create_task(worker.run_forever())

    @app.on_event("shutdown")
    async def _stop_workflow_worker():
        import asyncio as _asyncio

        worker = _workflow_worker.get("worker")
        task = _workflow_worker.get("task")
        if worker is not None:
            worker.stop()
        if task is not None:
            task.cancel()
            try:
                await task
            except _asyncio.CancelledError:
                pass
            except Exception:
                logger.exception("workflow worker loop exited during shutdown")
        if worker is not None:
            await worker.shutdown()

    # ─── Independent knowledge-storage cleanup worker ─────────────────
    # Knowledge objects do not use assignment workflow operations. Their own
    # durable ledger retains quota and an exact object key across every retry.
    _knowledge_storage_worker: dict[str, object] = {
        "worker": None,
        "task": None,
    }

    @app.on_event("startup")
    async def _start_knowledge_storage_worker():
        import asyncio as _asyncio
        from backend.services.knowledge_storage import KnowledgeStorageWorker

        worker = KnowledgeStorageWorker()
        _knowledge_storage_worker["worker"] = worker
        _knowledge_storage_worker["task"] = _asyncio.create_task(
            worker.run_forever()
        )

    @app.on_event("shutdown")
    async def _stop_knowledge_storage_worker():
        import asyncio as _asyncio

        worker = _knowledge_storage_worker.get("worker")
        task = _knowledge_storage_worker.get("task")
        if worker is not None:
            worker.stop()
        if task is not None:
            task.cancel()
            try:
                await task
            except _asyncio.CancelledError:
                pass
            except Exception:
                logger.exception(
                    "knowledge storage worker exited during shutdown"
                )

    _knowledge_ingestion_worker = {}

    @app.on_event("startup")
    async def _start_knowledge_ingestion_worker():
        import asyncio
        from backend.knowledge.ingestion import KnowledgeIngestionWorker
        worker = KnowledgeIngestionWorker()
        _knowledge_ingestion_worker.update(worker=worker, task=asyncio.create_task(worker.run_forever()))

    @app.on_event("shutdown")
    async def _stop_knowledge_ingestion_worker():
        import asyncio
        worker, task = _knowledge_ingestion_worker.get("worker"), _knowledge_ingestion_worker.get("task")
        if worker:
            worker.stop()
        if task:
            task.cancel()
            try:
                await task
            except asyncio.CancelledError:
                pass

    from backend.services.admin_lifecycle import install_maintenance_lifespan
    install_maintenance_lifespan(app)
    return app


app = create_app()

if __name__ == "__main__":
    import uvicorn
    from backend.config import settings

    port = settings.backend_port or int(os.environ.get("BACKEND_PORT", random.randint(8000, 9000)))
    logger.info(f"Starting FastAPI on http://localhost:{port}")
    uvicorn.run(app, host="localhost", port=port)
