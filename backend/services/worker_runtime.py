"""One registry for embedded execution and the supervised consumer."""
import asyncio
import logging

from backend.config import settings

logger = logging.getLogger(__name__)


def create_workflow_worker():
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

    return WorkflowWorker(handlers={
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


class WorkerGroup:
    def __init__(self):
        from backend.services.knowledge_storage import KnowledgeStorageWorker
        from backend.knowledge.ingestion import KnowledgeIngestionWorker

        self.workflow = create_workflow_worker()
        self.storage = KnowledgeStorageWorker()
        self.ingestion = KnowledgeIngestionWorker()
        self.tasks = []

    def start(self):
        from backend.services.grading_runs import worker_loop

        worker_id = settings.grading_worker_id
        for name, run in (
            ("grading", worker_loop(worker_id=worker_id)),
            ("workflow", self.workflow.run_forever()),
            ("knowledge-storage", self.storage.run_forever()),
            ("knowledge-ingestion", self.ingestion.run_forever()),
        ):
            task = asyncio.create_task(run, name=name)
            self.tasks.append(task)
            task.add_done_callback(self._finished)

    def _finished(self, task):
        if task in self.tasks:
            cause = "cancelled" if task.cancelled() else type(task.exception()).__name__
            logger.error("Consumer loop exited: loop=%s reason=%s", task.get_name(), cause)

    async def shutdown(self):
        self.workflow.stop()
        self.storage.stop()
        self.ingestion.stop()
        tasks, self.tasks = self.tasks, []
        for task in tasks:
            task.cancel()
        await asyncio.gather(*tasks, return_exceptions=True)
        await self.workflow.shutdown()
