"""PostgreSQL integration for the normalized education invariants (Task 14).

Runs only when ``SMARTAI_TEST_POSTGRES_URL`` points at a real PostgreSQL
database; otherwise the suite is skipped. Locally we run the SQLite suite, so
this file records that real PostgreSQL execution happens in GitHub Actions
rather than pretending it ran here. When enabled, it verifies the rules that
differ between SQLite and PostgreSQL against a live database:

* the single-active-run partial unique index rejects a second active run;
* an optimistic assignment UPDATE with a stale version is a 409 conflict;
* the lease claim predicate is owner-scoped;
* role-scoped assignment/submission reads hide other owners.
"""
from __future__ import annotations
from backend.tests.registration_invite_helpers import invite_code
from backend.tests.test_student_work import group

import asyncio
import hashlib
import os
import threading
import time
import uuid
from concurrent.futures import ThreadPoolExecutor

import pytest

PG_URL = os.environ.get("SMARTAI_TEST_POSTGRES_URL")


pytestmark = pytest.mark.skipif(
    not PG_URL,
    reason="Set SMARTAI_TEST_POSTGRES_URL to run PostgreSQL integration (GitHub Actions).",
)


@pytest.fixture
def pg_database(monkeypatch):
    from alembic import command
    from alembic.config import Config
    from backend.config import settings
    from backend.db.session import configure_database
    from sqlalchemy import create_engine

    monkeypatch.setattr(settings, "database_url", PG_URL)
    monkeypatch.setattr(settings, "database_heavy", True)
    configure_database(PG_URL)
    engine = create_engine(PG_URL)
    config = Config("alembic.ini")
    config.set_main_option("script_location", "backend/db/migrations")
    config.attributes.update(database_url=PG_URL, database_heavy=True)
    try:
        with engine.begin() as connection:
            connection.exec_driver_sql("DROP SCHEMA public CASCADE")
            connection.exec_driver_sql("CREATE SCHEMA public")
        command.upgrade(config, "head")
        yield
    finally:
        with engine.begin() as connection:
            connection.exec_driver_sql("DROP SCHEMA public CASCADE")
            connection.exec_driver_sql("CREATE SCHEMA public")
        engine.dispose()


def _seed_user(role: str) -> str:
    from backend.db.models import UserRecord
    from backend.db.session import session_scope
    uid = f"pg_{role}_{uuid.uuid4().hex[:8]}"
    with session_scope() as session:
        session.add(UserRecord(id=uid, username=uid, role=role, password_hash="x", is_active=True))
    return uid


@pytest.mark.parametrize("first_kind,second_kind", [
    ("question_preparation", "grading"),
    ("grading", "submission_recognition"),
])
def test_postgres_shared_slot_is_claimed_in_queue_order(pg_database, monkeypatch, first_kind, second_kind):
    from backend.config import settings
    from backend.tests.test_execution_admission_postgres import race
    from backend.tests.test_task_execution_control import claim_workload, seed_queued_workload

    monkeypatch.setattr(settings, "workload_max_in_flight", 2)
    holder, _, holder_id = seed_queued_workload("problem_extraction")
    claim_workload("problem_extraction", holder, holder_id)
    first_owner, _, first_id = seed_queued_workload(first_kind)
    second_owner, _, second_id = seed_queued_workload(second_kind)

    assert race([
        lambda: claim_workload(second_kind, second_owner, second_id),
        lambda: claim_workload(first_kind, first_owner, first_id),
    ]) == ["server_capacity_full", "running"]


def test_postgres_only_blocked_zips_yield_priority_to_grading(pg_database, monkeypatch):
    from backend.tests.test_submission_incremental import test_only_blocked_zips_yield_priority_to_grading
    test_only_blocked_zips_yield_priority_to_grading(monkeypatch)


@pytest.mark.asyncio
async def test_postgres_expired_demo_work_does_not_block_last_worker_slot(
    pg_database, tmp_path, monkeypatch,
):
    from backend.tests import test_workflow_worker

    await test_workflow_worker.test_expired_demo_work_does_not_block_last_worker_slot(
        tmp_path, monkeypatch,
    )


def test_postgres_progress_omits_trace_json_and_preserves_checkpoints(pg_database, monkeypatch):
    from backend.services import grading_runs
    from backend.tests.test_task_grading_retry import Registry
    from backend.tests.test_grading_source_readiness import _seed_legacy_structured_case
    from backend.tests.test_grading_checkpoints import test_progress_reads_one_snapshot_without_materializing_final_traces
    seeded = _seed_legacy_structured_case(question_count=2)
    monkeypatch.setattr(grading_runs, "_registry_for", lambda _owner: Registry())
    monkeypatch.setattr(grading_runs.settings, "e2e_fake_provider", False)
    test_progress_reads_one_snapshot_without_materializing_final_traces(
        (seeded["assignment_id"], seeded["owner_id"]), monkeypatch)


@pytest.mark.asyncio
async def test_postgres_current_source_diagnostics_remain_lightweight_and_match_review(pg_database, monkeypatch):
    from backend.tests.test_submission_incremental import (
        test_current_source_review_fields_match_full_review_policy_and_scope,
        test_state_poll_batches_current_diagnostics_without_serializing_answer_bodies,
    )
    await test_current_source_review_fields_match_full_review_policy_and_scope(monkeypatch)
    await test_state_poll_batches_current_diagnostics_without_serializing_answer_bodies(monkeypatch, 10)


@pytest.mark.asyncio
@pytest.mark.parametrize("container", [False, True])
async def test_postgres_manual_source_diagnostics_follow_conflicts_and_repairs(pg_database, monkeypatch, container):
    from backend.tests.test_submission_incremental import (
        test_manual_source_diagnostics_follow_new_conflicts_and_repairs_without_full_answer_reads,
    )
    await test_manual_source_diagnostics_follow_new_conflicts_and_repairs_without_full_answer_reads(monkeypatch, container)


@pytest.mark.asyncio
async def test_provider_admission_recovers_a_conflicting_learning_write(pg_database, monkeypatch):
    from backend.tests.test_adaptive_admission_lifecycle import (
        test_failed_generation_save_refreshes_and_allows_later_verified_save,
    )
    await test_failed_generation_save_refreshes_and_allows_later_verified_save(monkeypatch)


@pytest.mark.asyncio
@pytest.mark.parametrize("change", ["edit", "delete", "disable", "upsert"])
async def test_provider_admission_releases_departed_configuration(pg_database, change):
    from backend.tests.test_adaptive_admission_lifecycle import (
        test_database_changes_release_other_owner_without_another_departed_owner_call,
    )
    await test_database_changes_release_other_owner_without_another_departed_owner_call(change)


@pytest.mark.parametrize("case", ["race", "rollback", "resend", "single_use"])
def test_registration_invitations_are_atomic_on_postgres(pg_database, monkeypatch, case):
    from backend.config import settings
    from backend.tests import test_registration_invites as cases
    monkeypatch.setattr(settings, "allowed_email_domains", "ustc.edu.cn")
    if case == "race":
        cases.test_independent_confirmations_with_one_code_have_one_winner(monkeypatch)
    elif case == "rollback":
        cases.test_failed_mail_and_failed_account_creation_do_not_spend_code(monkeypatch)
    elif case == "resend":
        cases.test_resend_preserves_code_and_only_latest_link_can_consume_it()
    else:
        cases.test_code_is_spent_only_on_registration_and_replay_does_not_spend_again()


def test_postgres_task_metadata_compare_and_update_is_atomic(pg_database):
    from backend.tests.test_task_metadata_conflicts import (
        test_simultaneous_metadata_updates_have_exactly_one_winner,
        test_invalid_tags_roll_back_name_and_semester_and_enforce_owner,
    )
    test_simultaneous_metadata_updates_have_exactly_one_winner()
    test_invalid_tags_roll_back_name_and_semester_and_enforce_owner()


@pytest.mark.asyncio
@pytest.mark.parametrize("case", ["pause", "failure", "fields", "28_questions"])
async def test_postgres_incremental_question_results_survive_independent_work(pg_database, monkeypatch, case):
    from backend.tests import test_incremental_question_preparation as cases
    if case == "28_questions":
        await cases.test_real_worker_roundtrip_multiple_snapshot_sizes(monkeypatch, 28)
    elif case == "fields":
        await cases.test_failed_field_keeps_valid_answer_and_retries_only_rubric(monkeypatch, malformed_reply=False)
    else:
        run = {
            "pause": cases.test_one_chunk_is_durable_while_another_waits_and_manual_never_calls_model,
            "failure": cases.test_one_chunk_failure_does_not_cancel_other_questions,
        }[case]
        await run(monkeypatch)


@pytest.mark.asyncio
@pytest.mark.parametrize("outcome", ["failed", "empty", "paused"])
async def test_postgres_empty_question_handoff_allows_manual_count(pg_database, monkeypatch, outcome):
    from backend.tests.test_question_manual_completion import (
        test_empty_worker_projection_allows_manual_count_and_completion,
    )
    await test_empty_worker_projection_allows_manual_count_and_completion(monkeypatch, outcome, True)


@pytest.mark.asyncio
@pytest.mark.parametrize("stop", [False, True])
@pytest.mark.parametrize("bad_field", ["content", "type"])
async def test_postgres_partial_submission_manual_preserves_valid_siblings(pg_database, monkeypatch, stop, bad_field):
    from backend.tests.test_submission_partial_responses import (
        test_unlabelled_response_persists_valid_siblings_before_repair_or_manual,
    )
    await test_unlabelled_response_persists_valid_siblings_before_repair_or_manual(monkeypatch, stop, bad_field)


@pytest.mark.asyncio
async def test_postgres_retry_preserves_question_boundary_evidence(pg_database, monkeypatch):
    from backend.tests.test_incremental_question_review_edges import (
        test_changed_model_copy_preserves_source_boundary_evidence,
    )
    await test_changed_model_copy_preserves_source_boundary_evidence(monkeypatch, True)


@pytest.mark.parametrize("kind", ["question", "student"])
@pytest.mark.parametrize("actions", [("add", "add"), ("add", "delete"), ("delete", "delete")])
def test_postgres_review_row_mutations_have_one_winner(pg_database, kind, actions):
    from backend.tests.test_review_row_concurrency import assert_concurrent_row_mutations
    assert_concurrent_row_mutations(kind, actions, attempts=3)


@pytest.mark.parametrize("kind", ["question", "question_confirm", "answer", "answer_confirm", "identity"])
@pytest.mark.parametrize("action", ["add", "delete"])
def test_postgres_detail_and_row_mutation_share_revision(pg_database, kind, action):
    from backend.tests.test_review_row_concurrency import assert_detail_and_row_mutation_share_revision
    assert_detail_and_row_mutation_share_revision(kind, action)


def test_postgres_linked_question_concurrent_edits(pg_database):
    from backend.tests.test_linked_questions import test_concurrent_peer_edits_publish_one_consistent_basis
    test_concurrent_peer_edits_publish_one_consistent_basis()


@pytest.mark.asyncio
async def test_postgres_linked_question_original_lifetime(pg_database):
    from backend.tests.test_linked_questions import test_delete_source_task_keeps_shared_object_and_last_delete_removes_it
    await test_delete_source_task_keeps_shared_object_and_last_delete_removes_it()


def test_postgres_task_identity_migration_preserves_existing_results(pg_database, monkeypatch):
    from sqlalchemy import select
    from alembic import command
    from alembic.config import Config
    from backend.db.session import get_engine, session_scope
    from backend.db.models import UserRecord
    from backend.tests.test_task_student_identities import _business_snapshot, _legacy_business_columns, _seed_legacy_imports
    from backend.api.analytics import _load_facts

    config = Config("alembic.ini")
    config.attributes.update(database_url=PG_URL, database_heavy=True)
    seeded = _seed_legacy_imports(monkeypatch)
    # Seed with the current ORM before restoring the historical schema.
    command.downgrade(config, "0026_image_capability")
    engine = get_engine()
    columns = _legacy_business_columns(engine)
    before = _business_snapshot(engine, columns)
    assert len(before["grade_results"]) == 3
    command.upgrade(config, "head")
    assert _business_snapshot(engine, columns) == before
    with engine.connect() as connection:
        assert connection.exec_driver_sql("SELECT COUNT(*) FROM submission_answers WHERE answer_key != id OR answer_key IS NULL").scalar_one() == 0
    removable, protected, real = [student.id for student in seeded["students"]]
    with session_scope() as session:
        assert session.get(UserRecord, removable) is None
        assert session.get(UserRecord, protected) is not None
        assert session.get(UserRecord, real) is not None
        owner = session.scalar(select(UserRecord.id).where(UserRecord.role == "teacher"))
    assert _load_facts(seeded["task_id"], owner).student_names[removable] == seeded["students"][0].username
    command.downgrade(config, "0026_image_capability")
    assert _business_snapshot(engine, columns) == before
    command.upgrade(config, "head")
    assert _business_snapshot(engine, columns) == before


@pytest.mark.parametrize("editor", [False, True])
def test_postgres_unchanged_matching_confirmation(pg_database, editor):
    from backend.tests.test_answer_assignment_review import test_matching_confirmation_without_rewriting_survives_reload_and_sibling_edit
    test_matching_confirmation_without_rewriting_survives_reload_and_sibling_edit(editor)


def test_postgres_answer_swap_and_grading_gate(pg_database):
    from backend.tests.test_answer_assignment_review import test_two_answers_swap_via_saved_duplicate_without_overwrite_and_can_grade
    test_two_answers_swap_via_saved_duplicate_without_overwrite_and_can_grade()


def test_postgres_partial_three_way_answer_conflict(pg_database):
    from backend.tests.test_answer_assignment_review import test_three_way_conflict_only_clears_resolved_answers
    test_three_way_conflict_only_clears_resolved_answers()


def test_postgres_explicit_email_login_and_username_mail_guard(pg_database, monkeypatch):
    from fastapi.testclient import TestClient
    from backend.auth import hash_password
    from backend.db.auth_repository import register_without_invite
    from backend.main import app
    from backend.config import settings

    first = register_without_invite(username="collision@ustc.edu.cn", email="", password_hash=hash_password("test-password"))
    second = register_without_invite(username="email-owner", email="collision@ustc.edu.cn", password_hash=hash_password("test-password"))
    client = TestClient(app)
    legacy = client.post("/auth/login", json={"username": "collision@ustc.edu.cn", "password": "test-password"})
    email = client.post("/auth/login", json={"login_type": "email", "email": " Collision@USTC.edu.cn. ", "password": "test-password"})
    assert legacy.status_code == email.status_code == 200
    assert legacy.json()["user"]["id"] == first.id
    assert email.json()["user"]["id"] == second.id
    assert client.post("/auth/refresh").json()["user"]["id"] == second.id
    assert client.post("/auth/register/username-check", json={"username": "email-owner"}).json() == {"available": False}

    class NoMail:
        def send(self, *_args):
            pytest.fail("An occupied username must not trigger mail")

    monkeypatch.setattr(settings, "allowed_email_domains", "ustc.edu.cn")
    monkeypatch.setattr("backend.api.auth.get_email_sender", NoMail)
    rejected = client.post("/auth/register/request", json={"invite_code": invite_code(), "username": "email-owner", "email": "new@ustc.edu.cn", "password": "test-password"})
    assert rejected.status_code == 409
    assert rejected.json() == {"detail": {"code": "registration_username_taken"}}


def test_postgres_registration_waits_for_cross_worker_flow_lock(pg_database, monkeypatch):
    from backend.services import email_registration
    from backend.db.session import get_engine
    from sqlalchemy import text

    monkeypatch.setattr(email_registration.settings, "allowed_email_domains", "ustc.edu.cn")
    source_ip = "203.0.113.199"
    lock_id = email_registration._database_flow_lock_id(f"ip:{source_ip}")
    sender_called = threading.Event()

    class Sender:
        def send(self, *_args):
            sender_called.set()

    with get_engine().connect() as connection:
        transaction = connection.begin()
        connection.execute(text("SELECT pg_advisory_xact_lock(:lock_id)"), {"lock_id": lock_id})
        with ThreadPoolExecutor(max_workers=1) as pool:
            future = pool.submit(
                email_registration.request_registration,
                username="pg-cross-worker",
                invite_code=invite_code(),
                email="pg-cross-worker@ustc.edu.cn",
                password="long-enough-password",
                source_ip=source_ip,
                sender=Sender(),
            )
            time.sleep(0.2)
            assert not sender_called.is_set(), "request must block on the database advisory lock"
            transaction.commit()
            result = future.result(timeout=5)

    assert result["status"] == "verification_required"
    assert sender_called.is_set()


def test_postgres_single_active_run(pg_database):
    from backend.db import course_repository, assignment_repository, grading_repository
    from backend.domain import education
    from backend.domain.errors import DuplicateActiveRun

    teacher = _seed_user("teacher")
    student = _seed_user("student")
    course = course_repository.create_course(teacher_id=teacher, name="C")
    course_repository.enroll(course_id=course.id, student_id=student)
    asg = assignment_repository.create_assignment(teacher_id=teacher, course_id=course.id, name="A")
    assignment_repository.add_question(
        assignment_id=asg.id, teacher_id=teacher, q_id="q1", order_index=0, type="concept", stem="?",
    )
    assignment_repository.publish(assignment_id=asg.id, teacher_id=teacher, expected_version=1)

    grading_repository.create_run(assignment_id=asg.id, teacher_id=teacher, total_submissions=1)
    with pytest.raises(DuplicateActiveRun):
        grading_repository.create_run(assignment_id=asg.id, teacher_id=teacher, total_submissions=1)


def test_postgres_optimistic_update_conflict(pg_database):
    from backend.db import assignment_repository, course_repository
    from backend.domain.errors import VersionConflict

    teacher = _seed_user("teacher")
    course = course_repository.create_course(teacher_id=teacher, name="C")
    asg = assignment_repository.create_assignment(teacher_id=teacher, course_id=course.id, name="A")
    # Bump version out-of-band, then a stale client update must conflict.
    assignment_repository.rename_assignment(assignment_id=asg.id, teacher_id=teacher, expected_version=1, name="v2")
    with pytest.raises(VersionConflict):
        assignment_repository.rename_assignment(assignment_id=asg.id, teacher_id=teacher, expected_version=1, name="stale")


def test_postgres_lease_claim_is_owner_scoped(pg_database):
    from backend.db import course_repository, assignment_repository, grading_repository
    from backend.domain.errors import LeaseLost

    teacher = _seed_user("teacher")
    student = _seed_user("student")
    course = course_repository.create_course(teacher_id=teacher, name="C")
    course_repository.enroll(course_id=course.id, student_id=student)
    asg = assignment_repository.create_assignment(teacher_id=teacher, course_id=course.id, name="A")
    assignment_repository.add_question(
        assignment_id=asg.id, teacher_id=teacher, q_id="q1", order_index=0, type="concept", stem="?",
    )
    assignment_repository.publish(assignment_id=asg.id, teacher_id=teacher, expected_version=1)

    run = grading_repository.create_run(assignment_id=asg.id, teacher_id=teacher, total_submissions=1)
    grading_repository.claim_lease(run_id=run.id, worker_id="w1", lease_seconds=60)
    with pytest.raises(LeaseLost):
        grading_repository.claim_lease(run_id=run.id, worker_id="w2", lease_seconds=60)


def test_postgres_finalization_locks_grading_before_workflow(pg_database):
    """A finalization waiting on G must not already own W.

    This is the concrete PostgreSQL deadlock regression for the canonical
    grading lock order G -> W -> A.  The controlling transaction holds G and
    must still be able to take W while the real finalizer is blocked.
    """
    from sqlalchemy import select, text

    from backend.db import workflow_repository
    from backend.db.models import GradingRunRecord
    from backend.db.session import get_engine
    from backend.services import task_facade
    from backend.tests.test_task_finalization_contract import _prepared_task

    seeded = _prepared_task()
    workflow = workflow_repository.get_live_workflow(
        seeded["task_id"], owner_id=seeded["owner_id"]
    )

    def finalize() -> str:
        try:
            task_facade.generate_artifacts(
                task_id=seeded["task_id"],
                owner_id=seeded["owner_id"],
                expected_revision=workflow.workflow_revision,
            )
        except Exception as exc:  # lock order is the assertion, not release readiness
            return type(exc).__name__
        return "completed"

    with get_engine().connect() as connection:
        transaction = connection.begin()
        connection.execute(text("SET LOCAL lock_timeout = '750ms'"))
        connection.execute(
            select(GradingRunRecord)
            .where(GradingRunRecord.id == seeded["run_id"])
            .with_for_update()
        )
        with ThreadPoolExecutor(max_workers=1) as pool:
            future = pool.submit(finalize)
            time.sleep(0.2)
            # Old W -> G finalization times out here because it owns W while
            # waiting for this transaction's G lock.
            connection.execute(
                select(workflow_repository.AssignmentWorkflowRecord)
                .where(
                    workflow_repository.AssignmentWorkflowRecord.assignment_id
                    == seeded["task_id"]
                )
                .with_for_update()
            )
            transaction.commit()
            assert future.result(timeout=5) in {
                "ResultNotReleasable",
                "completed",
            }


@pytest.mark.parametrize("failure_stage", ["render", "persist"])
def test_postgres_report_failure_rolls_back_snapshot(pg_database, monkeypatch, failure_stage):
    from backend.tests.test_atomic_report_generation import test_generation_failure_rolls_back_snapshot_version_and_manifest

    test_generation_failure_rolls_back_snapshot_version_and_manifest(monkeypatch, failure_stage)


def test_postgres_concurrent_report_generation_is_idempotent(pg_database, monkeypatch):
    from backend.tests.test_atomic_report_generation import test_concurrent_generation_and_replay_only_create_one_report

    test_concurrent_generation_and_replay_only_create_one_report(monkeypatch)


@pytest.mark.parametrize("state", ["draft", "released", "missing"])
def test_postgres_invalid_review_leaves_all_state_unchanged(pg_database, state):
    from backend.tests.test_correction_review_atomic import test_invalid_score_has_no_persisted_side_effects

    test_invalid_score_has_no_persisted_side_effects(state, 11)


@pytest.mark.parametrize("state", ["draft", "released", "missing"])
def test_postgres_review_failure_rolls_back_all_state(pg_database, state):
    from backend.tests.test_correction_review_atomic import test_failure_after_review_flush_rolls_back_every_change

    test_failure_after_review_flush_rolls_back_every_change(state)


@pytest.mark.parametrize("state", ["draft", "released"])
def test_postgres_concurrent_reviews_have_one_winner(pg_database, state):
    from backend.tests.test_correction_review_atomic import test_concurrent_reviews_have_one_revision_winner

    test_concurrent_reviews_have_one_revision_winner(state)


def test_postgres_report_and_review_share_one_revision(pg_database):
    from backend.tests.test_correction_review_atomic import test_report_generation_and_review_share_one_revision_winner

    test_report_generation_and_review_share_one_revision_winner()


def test_postgres_task_delete_finalizer_locks_children_before_workflow(pg_database):
    """Task CASCADE must wait on G before it owns W/A."""
    from sqlalchemy import select, text

    from backend.db import task_deletion_repository, workflow_repository
    from backend.db.models import GradingRunRecord
    from backend.db.session import get_engine
    from backend.services import task_facade
    from backend.tests.test_task_finalization_contract import _prepared_task

    seeded = _prepared_task()
    accepted = task_facade.delete_task(
        task_id=seeded["task_id"], owner_id=seeded["owner_id"]
    )
    operation = workflow_repository.claim_operation(
        accepted["cleanup_operation_id"],
        owner_id=seeded["owner_id"],
        worker_id="pg-delete-finalizer",
        lease_seconds=30,
    )

    def finalize() -> bool:
        return task_deletion_repository.finalize_task_deletion(
            operation_id=operation.id,
            owner_id=seeded["owner_id"],
            assignment_id=seeded["task_id"],
            attempt=operation.attempt,
            worker_id="pg-delete-finalizer",
            lease_token=str(operation.lease_token),
        )

    with get_engine().connect() as connection:
        transaction = connection.begin()
        connection.execute(text("SET LOCAL lock_timeout = '750ms'"))
        connection.execute(
            select(GradingRunRecord)
            .where(GradingRunRecord.id == seeded["run_id"])
            .with_for_update()
        )
        with ThreadPoolExecutor(max_workers=1) as pool:
            future = pool.submit(finalize)
            time.sleep(0.2)
            # An old O(delete) -> W -> A -> implicit G cascade blocks here.
            connection.execute(
                select(workflow_repository.AssignmentWorkflowRecord)
                .where(
                    workflow_repository.AssignmentWorkflowRecord.assignment_id
                    == seeded["task_id"]
                )
                .with_for_update()
            )
            transaction.commit()
            assert future.result(timeout=5) is True


def test_postgres_role_scoped_reads_hide_other_owner(pg_database):
    from backend.db import assignment_repository, course_repository
    from backend.domain.errors import NotFound

    teacher = _seed_user("teacher")
    other = _seed_user("teacher")
    course = course_repository.create_course(teacher_id=teacher, name="C")
    asg = assignment_repository.create_assignment(teacher_id=teacher, course_id=course.id, name="Secret")
    with pytest.raises(NotFound):
        assignment_repository.get_assignment(assignment_id=asg.id, actor_id=other)


def test_postgres_source_outcome_persistence_and_owner_isolation(
    pg_database,
    tmp_path,
):
    from backend.db import (
        assignment_repository,
        course_repository,
        source_outcome_repository,
        workflow_repository,
    )
    from backend.db.file_repository import save_file
    from backend.domain.errors import NotFound
    from backend.storage.local import LocalStorage

    teacher = _seed_user("teacher")
    other = _seed_user("teacher")
    course = course_repository.create_course(teacher_id=teacher, name="C")
    assignment = assignment_repository.create_assignment(
        teacher_id=teacher,
        course_id=course.id,
        name="A",
    )
    workflow_repository.ensure_workflow(
        assignment_id=assignment.id,
        owner_id=teacher,
    )
    operation, _ = workflow_repository.create_operation(
        assignment_id=assignment.id,
        owner_id=teacher,
        operation_type="submission_recognition",
        input_hash=uuid.uuid4().hex,
    )
    stored = save_file(
        storage=LocalStorage(tmp_path / "pg-source-files"),
        owner_id=teacher,
        kind="submission_source",
        original_name="answers.pdf",
        content=b"answers",
        content_type="application/pdf",
        assignment_id=assignment.id,
    )
    source, created = source_outcome_repository.register_source(
        owner_id=teacher,
        assignment_id=assignment.id,
        operation_id=operation.id,
        expected_attempt=operation.attempt,
        order_index=0,
        stored_file_id=stored.id,
    )
    source_outcome_repository.record_outcome(
        source_id=source.id,
        owner_id=teacher,
        status="parse_failed",
        student_candidate=None,
        matched_answer_count=0,
        unknown_question_ids=[],
        stable_error_code="submission_parse_failed",
        failure_phase="recognition",
        retryable=True,
    )
    summary = source_outcome_repository.summarize_sources(
        operation_id=operation.id,
        owner_id=teacher,
        attempt=operation.attempt,
    )

    assert created is True
    assert summary.uploaded_count == 1
    assert summary.failed_count == 1
    assert summary.is_complete is True
    with pytest.raises(NotFound):
        source_outcome_repository.get_source(source.id, owner_id=other)
    with pytest.raises(NotFound):
        source_outcome_repository.summarize_sources(
            operation_id=operation.id,
            owner_id=other,
            attempt=operation.attempt,
        )


def test_postgres_operation_checkpoint_cas_and_owner_isolation(pg_database):
    from backend.db import (
        assignment_repository,
        course_repository,
        workflow_repository,
    )
    from backend.domain.errors import NotFound, VersionConflict

    teacher = _seed_user("teacher")
    other = _seed_user("teacher")
    course = course_repository.create_course(teacher_id=teacher, name="C")
    assignment = assignment_repository.create_assignment(
        teacher_id=teacher,
        course_id=course.id,
        name="A",
    )
    workflow_repository.ensure_workflow(
        assignment_id=assignment.id,
        owner_id=teacher,
    )
    operation, _ = workflow_repository.create_operation(
        assignment_id=assignment.id,
        owner_id=teacher,
        operation_type="submission_recognition",
        input_hash=uuid.uuid4().hex,
    )

    def write_checkpoint(worker: str):
        try:
            saved = workflow_repository.save_operation_checkpoint(
                operation.id,
                owner_id=teacher,
                expected_attempt=operation.attempt,
                expected_checkpoint_revision=0,
                stage="parsing",
                checkpoint={"worker": worker},
            )
            return "saved", saved.checkpoint["worker"]
        except VersionConflict as exc:
            return "conflict", exc.code

    with ThreadPoolExecutor(max_workers=2) as executor:
        results = list(executor.map(write_checkpoint, ("first", "second")))

    assert [kind for kind, _value in results].count("saved") == 1
    assert results.count(("conflict", "stale_checkpoint_revision")) == 1
    persisted = workflow_repository.get_operation(operation.id, owner_id=teacher)
    assert persisted.checkpoint_revision == 1
    with pytest.raises(NotFound):
        workflow_repository.save_operation_checkpoint(
            operation.id,
            owner_id=other,
            expected_attempt=operation.attempt,
            expected_checkpoint_revision=persisted.checkpoint_revision,
            stage="hidden",
            checkpoint={},
        )


def test_postgres_operation_lease_one_winner_claim(pg_database):
    from backend.db import (
        assignment_repository,
        course_repository,
        workflow_repository,
    )
    from backend.domain.errors import LeaseLost

    teacher = _seed_user("teacher")
    course = course_repository.create_course(teacher_id=teacher, name="C")
    assignment = assignment_repository.create_assignment(
        teacher_id=teacher,
        course_id=course.id,
        name="A",
    )
    workflow_repository.ensure_workflow(
        assignment_id=assignment.id,
        owner_id=teacher,
    )
    operation, _ = workflow_repository.create_operation(
        assignment_id=assignment.id,
        owner_id=teacher,
        operation_type="submission_recognition",
        input_hash=uuid.uuid4().hex,
    )

    def claim(worker: str):
        try:
            workflow_repository.claim_operation(
                operation.id,
                owner_id=teacher,
                worker_id=worker,
                lease_seconds=60,
            )
            return "claimed"
        except LeaseLost:
            return "lost"

    with ThreadPoolExecutor(max_workers=2) as executor:
        results = list(executor.map(claim, ("worker-a", "worker-b")))

    assert results.count("claimed") == 1
    assert results.count("lost") == 1
    persisted = workflow_repository.get_operation(operation.id, owner_id=teacher)
    assert persisted.status == "running"
    assert persisted.lease_owner in {"worker-a", "worker-b"}
    assert persisted.lease_token is not None
    assert persisted.lease_expires_at is not None


def test_postgres_live_lease_rejects_same_worker_claim(pg_database):
    """A live lease fences a second claim even from the same worker_id.

    Two concurrent coroutines in one process share a worker_id; the claim
    predicate must not treat ``lease_owner == worker_id`` as claimable, or both
    could win and rotate the token independently.
    """
    from backend.db import (
        assignment_repository,
        course_repository,
        workflow_repository,
    )
    from backend.domain.errors import LeaseLost

    teacher = _seed_user("teacher")
    course = course_repository.create_course(teacher_id=teacher, name="A")
    assignment = assignment_repository.create_assignment(
        teacher_id=teacher,
        course_id=course.id,
        name="A",
    )
    workflow_repository.ensure_workflow(
        assignment_id=assignment.id,
        owner_id=teacher,
    )
    operation, _ = workflow_repository.create_operation(
        assignment_id=assignment.id,
        owner_id=teacher,
        operation_type="submission_recognition",
        input_hash=uuid.uuid4().hex,
    )

    first = workflow_repository.claim_operation(
        operation.id,
        owner_id=teacher,
        worker_id="worker-a",
        lease_seconds=60,
    )
    with pytest.raises(LeaseLost) as second_claim:
        workflow_repository.claim_operation(
            operation.id,
            owner_id=teacher,
            worker_id="worker-a",
            lease_seconds=60,
        )
    assert second_claim.value.code == "operation_not_claimable"

    persisted = workflow_repository.get_operation(operation.id, owner_id=teacher)
    assert persisted.lease_owner == "worker-a"
    assert persisted.lease_token == first.lease_token


def test_postgres_missing_source_and_replacement_use_user_then_file_lock_order(
    pg_database,
    tmp_path,
    monkeypatch,
):
    """Missing detection must not deadlock a concurrent replacement claim.

    The replacement is paused immediately after it owns the quota User row.
    The missing-object transition then reaches the same User lock. With the
    canonical User -> StoredFile order, releasing the replacement lets both
    transactions finish. The old StoredFile -> User order creates the exact
    PostgreSQL cycle: marker owns S and waits for U while replacement owns U
    and waits for S.
    """

    from backend.config import settings
    from backend.db import (
        assignment_repository,
        course_repository,
        file_repository,
        source_storage_repository,
    )
    from backend.storage.local import LocalStorage

    teacher = _seed_user("teacher")
    course = course_repository.create_course(teacher_id=teacher, name="C")
    assignment = assignment_repository.create_assignment(
        teacher_id=teacher,
        course_id=course.id,
        name="A",
    )
    monkeypatch.setattr(settings, "unfinished_source_quota_bytes", 10)
    storage = LocalStorage(tmp_path / "pg-missing-replacement-lock-order")
    old = file_repository.save_file(
        storage=storage,
        owner_id=teacher,
        kind="problem_source",
        original_name="old.pdf",
        content=b"old-source",
        content_type="application/pdf",
        assignment_id=assignment.id,
    )

    real_lock_quota_owner = source_storage_repository._lock_quota_owner
    replacement_has_user = threading.Event()
    marker_reached_user = threading.Event()
    release_replacement = threading.Event()
    pause_guard = threading.Lock()
    replacement_paused = False

    def controlled_lock_quota_owner(session, owner_id: str) -> None:
        nonlocal replacement_paused
        role = threading.current_thread().name
        if role == "pg-missing-marker":
            marker_reached_user.set()
        real_lock_quota_owner(session, owner_id)
        if role != "pg-replacement-reservation":
            return
        with pause_guard:
            should_pause = not replacement_paused
            replacement_paused = True
        if should_pause:
            replacement_has_user.set()
            if not release_replacement.wait(timeout=5):
                raise AssertionError("replacement lock-order test timed out")

    monkeypatch.setattr(
        source_storage_repository,
        "_lock_quota_owner",
        controlled_lock_quota_owner,
    )

    def reserve_replacement():
        threading.current_thread().name = "pg-replacement-reservation"
        content = b"new-source"
        return source_storage_repository.reserve_source_upload(
            file_id=f"pg-replacement-{uuid.uuid4().hex}",
            file_owner_id=teacher,
            kind="problem_source",
            original_name="new.pdf",
            storage_backend="local",
            storage_key=f"{teacher}/problem_source/new.pdf",
            content_type="application/pdf",
            requested_bytes=len(content),
            sha256=hashlib.sha256(content).hexdigest(),
            assignment_id=assignment.id,
            submission_revision_id=None,
            replacement_file_ids=(old.id,),
            replacement_group_id="pg-missing-replacement-group",
        )

    def mark_missing():
        threading.current_thread().name = "pg-missing-marker"
        return source_storage_repository.mark_available_source_missing(
            file_id=old.id,
            owner_id=teacher,
            assignment_id=assignment.id,
        )

    with ThreadPoolExecutor(max_workers=2) as executor:
        replacement_future = executor.submit(reserve_replacement)
        try:
            assert replacement_has_user.wait(timeout=5)
            missing_future = executor.submit(mark_missing)
            assert marker_reached_user.wait(timeout=5)
        finally:
            release_replacement.set()
        reservation = replacement_future.result(timeout=10)
        assert missing_future.result(timeout=10) is True

    assert reservation.replacement_credit_bytes == len(b"old-source")
    retired = file_repository.get_file(file_id=old.id, owner_id=teacher)
    assert retired.availability_status == "unavailable"
    assert retired.availability_reason == "missing"
    usage = source_storage_repository.source_quota_usage(teacher)
    assert usage.used_bytes == len(b"new-source")
    assert usage.available_source_bytes == 0
    assert usage.reserved_bytes == len(b"new-source")


def test_postgres_question_preparation_atomic_publication_has_one_winner(
    pg_database,
):
    from backend.db import (
        assignment_repository,
        course_repository,
        workflow_repository,
    )
    from backend.domain.errors import DomainError
    from backend.db.session import session_scope
    from backend.services import task_facade
    from sqlalchemy import select

    teacher = _seed_user("teacher")
    course = course_repository.create_course(teacher_id=teacher, name="C")
    assignment = assignment_repository.create_assignment(
        teacher_id=teacher,
        course_id=course.id,
        name="A",
    )
    workflow_repository.ensure_workflow(
        assignment_id=assignment.id,
        owner_id=teacher,
    )
    start = threading.Barrier(2)

    def publish(input_hash: str):
        start.wait(timeout=10)
        try:
            operation, published, revision = (
                task_facade.publish_checkpointed_operation_atomic(
                    task_id=assignment.id,
                    owner_id=teacher,
                    operation_type="question_preparation",
                    input_hash=input_hash,
                    expected_workflow_revision=0,
                    operation_payload={"input_hash": input_hash},
                    initial_checkpoint_stage="sources_validated",
                    initial_checkpoint={"stage": "sources_validated"},
                    artifact_refs=[],
                    workflow_changes={
                        "active_operation": "question_preparation",
                        "presentation_status": "extracting_problems",
                    },
                    workflow_job_id_fields=(
                        "active_job_id",
                        "extract_job_id",
                    ),
                )
            )
            return "published", published, revision, operation.id
        except DomainError as exc:
            return "error", exc.code, None, None

    with ThreadPoolExecutor(max_workers=2) as executor:
        results = list(executor.map(publish, ("a" * 64, "b" * 64)))

    assert sum(
        result[0] == "published" and result[1] is True
        for result in results
    ) == 1
    assert [result[1] for result in results if result[0] == "error"] == [
        "workflow_busy"
    ]
    with session_scope() as session:
        rows = session.scalars(
            select(workflow_repository.WorkflowOperationRecord).where(
                workflow_repository.WorkflowOperationRecord.assignment_id
                == assignment.id
            )
        ).all()
    assert len(rows) == 1
    assert rows[0].status == "pending"


@pytest.mark.asyncio
async def test_postgres_task_delete_worker_removes_full_restrict_graph_and_storage(
    pg_database,
    tmp_path,
    monkeypatch,
):
    """A tombstoned task is physically and relationally erased on PostgreSQL.

    The source item/outcome rows deliberately add PostgreSQL-enforced RESTRICT
    links to two StoredFile rows.  The rest of the fixture covers the complete
    grading graph, including questions, submissions, revisions, answers,
    results, and a teacher review.  Running the real task-delete worker proves
    its explicit source-graph teardown happens before the assignment CASCADE.
    """
    from sqlalchemy import select, update

    from backend.db import (
        file_repository,
        grading_repository,
        source_outcome_repository,
        workflow_repository,
    )
    from backend.db.models import (
        AssignmentQuestionRecord,
        AssignmentRecord,
        CourseEnrollmentRecord,
        GradeResultRecord,
        GradingRunRecord,
        StoredFileRecord,
        SubmissionAnswerRecord,
        SubmissionRecord,
        SubmissionRevisionRecord,
        TeacherReviewRecord,
        UserRecord,
    )
    from backend.db.session import session_scope
    from backend.domain.source_storage import TASK_DELETE_OPERATION
    from backend.services import task_deletion, task_facade
    from backend.services.workflow_worker import WorkflowWorker
    from backend.storage.local import LocalStorage
    from backend.tests.test_task_finalization_contract import _prepared_task

    seeded = _prepared_task()
    storage = LocalStorage(tmp_path / "postgres-task-delete")
    monkeypatch.setattr(task_deletion, "get_storage", lambda: storage)

    producer, created = workflow_repository.create_operation(
        assignment_id=seeded["task_id"],
        owner_id=seeded["owner_id"],
        operation_type="submission_recognition",
        input_hash=uuid.uuid4().hex,
    )
    assert created is True

    source_file = file_repository.save_file(
        storage=storage,
        owner_id=seeded["owner_id"],
        kind="submission_source",
        original_name="student-answer.pdf",
        content=b"student source",
        content_type="application/pdf",
        assignment_id=seeded["task_id"],
    )
    artifact_file = file_repository.save_file(
        storage=storage,
        owner_id=seeded["owner_id"],
        kind="submission_parse_artifact",
        original_name="recognized.json",
        content=b'{"answers": ["structured"]}',
        content_type="application/json",
        assignment_id=seeded["task_id"],
    )
    source, source_created = source_outcome_repository.register_source(
        owner_id=seeded["owner_id"],
        assignment_id=seeded["task_id"],
        operation_id=producer.id,
        expected_attempt=producer.attempt,
        order_index=0,
        stored_file_id=source_file.id,
    )
    assert source_created is True
    source_outcome_repository.record_outcome(
        source_id=source.id,
        owner_id=seeded["owner_id"],
        status="parsed",
        student_candidate=seeded["student_id"],
        matched_answer_count=2,
        unknown_question_ids=[],
        stable_error_code=None,
        failure_phase=None,
        retryable=False,
        artifact_file_id=artifact_file.id,
    )
    review = grading_repository.add_teacher_review(
        seeded["required_result_id"],
        teacher_id=seeded["owner_id"],
        new_score=7,
        new_comment="confirmed",
        confirm=True,
    )

    with session_scope() as session:
        target = session.get(AssignmentRecord, seeded["task_id"])
        assert target is not None
        course_id = target.course_id
        imported_user_id = "imported_pg_task_only"
        session.add(UserRecord(
            id=imported_user_id,
            username="imported-pg-task-only",
            email=None,
            password_hash="!disabled-imported-account",
            role="student",
            is_active=False,
        ))
        session.flush()
        session.add_all([
            CourseEnrollmentRecord(
                course_id=course_id,
                student_id=imported_user_id,
            ),
            SubmissionRecord(
                id="sub-imported-pg-task-only",
                assignment_id=seeded["task_id"],
                student_id=imported_user_id,
                current_revision_id=None,
            ),
        ])
        session.flush()
        question_ids = tuple(session.scalars(
            select(AssignmentQuestionRecord.id).where(
                AssignmentQuestionRecord.assignment_id == seeded["task_id"]
            )
        ))
        submission_ids = tuple(session.scalars(
            select(SubmissionRecord.id).where(
                SubmissionRecord.assignment_id == seeded["task_id"]
            )
        ))
        revision_ids = tuple(session.scalars(
            select(SubmissionRevisionRecord.id).where(
                SubmissionRevisionRecord.submission_id.in_(submission_ids)
            )
        ))
        answer_ids = tuple(session.scalars(
            select(SubmissionAnswerRecord.id).where(
                SubmissionAnswerRecord.revision_id.in_(revision_ids)
            )
        ))

    revision_file = file_repository.save_file(
        storage=storage,
        owner_id=seeded["student_id"],
        kind="submission",
        original_name="revision-source.pdf",
        content=b"revision source",
        content_type="application/pdf",
        submission_revision_id=revision_ids[0],
    )
    physical_keys = (
        source_file.storage_key,
        artifact_file.storage_key,
        revision_file.storage_key,
    )
    assert all(storage.exists(key) for key in physical_keys)

    response = task_facade.delete_task(
        task_id=seeded["task_id"], owner_id=seeded["owner_id"]
    )
    assert response["status"] == "deletion_pending"
    delete_operation_id = response["cleanup_operation_id"]
    with session_scope() as session:
        tombstoned = session.get(AssignmentRecord, seeded["task_id"])
        assert tombstoned is not None
        assert tombstoned.deletion_requested_at is not None

    worker = WorkflowWorker(
        handlers={TASK_DELETE_OPERATION: task_deletion.run_task_deletion},
        worker_id="postgres-task-delete-worker",
        lease_seconds=60,
        heartbeat_seconds=60,
        poll_seconds=60,
        claim_batch_size=10,
        max_in_flight=1,
        shutdown_seconds=1,
    )
    for _ in range(12):
        with session_scope() as session:
            if session.get(AssignmentRecord, seeded["task_id"]) is None:
                break
            session.execute(
                update(workflow_repository.WorkflowOperationRecord)
                .where(
                    workflow_repository.WorkflowOperationRecord.id
                    == delete_operation_id,
                    workflow_repository.WorkflowOperationRecord.status == "pending",
                )
                .values(expires_at=0.0)
            )
        await worker.poll_once()
        for _ in range(500):
            if worker.in_flight_count == 0:
                break
            await asyncio.sleep(0.01)
        else:
            raise AssertionError("PostgreSQL task-delete worker did not drain")
    else:
        raise AssertionError("PostgreSQL task deletion did not finish")

    assert all(not storage.exists(key) for key in physical_keys)
    with session_scope() as session:
        assert session.get(AssignmentRecord, seeded["task_id"]) is None
        assert all(
            session.get(AssignmentQuestionRecord, row_id) is None
            for row_id in question_ids
        )
        assert all(
            session.get(SubmissionRecord, row_id) is None
            for row_id in submission_ids
        )
        assert all(
            session.get(SubmissionRevisionRecord, row_id) is None
            for row_id in revision_ids
        )
        assert all(
            session.get(SubmissionAnswerRecord, row_id) is None
            for row_id in answer_ids
        )
        assert session.get(GradingRunRecord, seeded["run_id"]) is None
        assert session.get(GradeResultRecord, seeded["required_result_id"]) is None
        assert session.get(GradeResultRecord, seeded["optional_result_id"]) is None
        assert session.get(TeacherReviewRecord, review.id) is None
        assert session.get(UserRecord, imported_user_id) is None
        assert session.get(
            CourseEnrollmentRecord,
            {"course_id": course_id, "student_id": imported_user_id},
        ) is None
        assert session.get(UserRecord, seeded["student_id"]) is not None
        assert session.get(source_outcome_repository.WorkflowSourceItemRecord, source.id) is None
        assert session.get(source_outcome_repository.WorkflowSourceOutcomeRecord, source.id) is None
        assert session.get(workflow_repository.WorkflowOperationRecord, producer.id) is None
        assert session.get(workflow_repository.WorkflowOperationRecord, delete_operation_id) is None
        assert all(
            session.get(StoredFileRecord, row_id) is None
            for row_id in (source_file.id, artifact_file.id, revision_file.id)
        )


def test_postgres_knowledge_quota_concurrent_admission_has_one_winner(
    pg_database, monkeypatch,
):
    """The User quota gate serializes distinct hashes across processes."""
    from backend.config import settings
    from backend.db.knowledge_storage_repository import reserve_upload
    from backend.domain.errors import KnowledgeStorageQuotaExceeded

    owner_id = _seed_user("teacher")
    monkeypatch.setattr(settings, "knowledge_storage_quota_bytes", 4)
    barrier = threading.Barrier(2)

    def admit(payload: bytes) -> str:
        barrier.wait(timeout=5)
        try:
            reserve_upload(
                owner_id=owner_id,
                original_name=f"{payload.decode()}.txt",
                size_bytes=len(payload),
                sha256=hashlib.sha256(payload).hexdigest(),
            )
            return "reserved"
        except KnowledgeStorageQuotaExceeded:
            return "quota"

    with ThreadPoolExecutor(max_workers=2) as executor:
        results = list(executor.map(admit, (b"aaaa", b"bbbb")))
    assert results.count("reserved") == 1
    assert results.count("quota") == 1


def test_postgres_knowledge_attach_and_reserve_share_user_first_lock_order(
    pg_database,
):
    """Attachment FK writes and task-only admission cannot deadlock A/User."""
    from sqlalchemy import select

    from backend.db import assignment_repository, course_repository
    from backend.db.knowledge_storage_repository import (
        lock_knowledge_owner_in_session,
        mark_document_attached_in_session,
        publish_upload,
        reserve_upload,
    )
    from backend.db.models import (
        AssignmentKnowledgeDocumentRecord,
        AssignmentRecord,
    )
    from backend.db.session import session_scope
    from backend.domain.knowledge_storage import KNOWLEDGE_RETENTION_TASK_ONLY

    owner_id = _seed_user("teacher")
    course = course_repository.create_course(teacher_id=owner_id, name="C")
    assignment = assignment_repository.create_assignment(
        teacher_id=owner_id, course_id=course.id, name="A"
    )
    initial = reserve_upload(
        owner_id=owner_id,
        original_name="initial.txt",
        size_bytes=1,
        sha256=hashlib.sha256(b"i").hexdigest(),
        retention_policy=KNOWLEDGE_RETENTION_TASK_ONLY,
        origin_assignment_id=assignment.id,
    )
    assert initial.entry.writer_claim_token is not None
    publish_upload(
        reservation_id=initial.entry.id,
        owner_id=owner_id,
        writer_claim_token=initial.entry.writer_claim_token,
    )
    barrier = threading.Barrier(2)

    def attach() -> str:
        barrier.wait(timeout=5)
        with session_scope() as session:
            lock_knowledge_owner_in_session(session, owner_id)
            session.scalar(
                select(AssignmentRecord)
                .where(AssignmentRecord.id == assignment.id)
                .with_for_update()
            )
            session.add(AssignmentKnowledgeDocumentRecord(
                assignment_id=assignment.id,
                document_id=initial.document_id,
                source_kind="upload",
            ))
            session.flush()
            mark_document_attached_in_session(
                session,
                assignment_id=assignment.id,
                owner_id=owner_id,
                document_id=initial.document_id,
            )
        return "attached"

    def reserve_second() -> str:
        barrier.wait(timeout=5)
        reserve_upload(
            owner_id=owner_id,
            original_name="second.txt",
            size_bytes=1,
            sha256=hashlib.sha256(b"s").hexdigest(),
            retention_policy=KNOWLEDGE_RETENTION_TASK_ONLY,
            origin_assignment_id=assignment.id,
        )
        return "reserved"

    with ThreadPoolExecutor(max_workers=2) as executor:
        futures = [executor.submit(attach), executor.submit(reserve_second)]
        results = [future.result(timeout=10) for future in futures]
    assert sorted(results) == ["attached", "reserved"]


@pytest.mark.parametrize("same_task", [True, False], ids=["same-task", "cross-task"])
def test_postgres_source_and_task_knowledge_use_compatible_owner_assignment_order(
    pg_database,
    same_task,
):
    """Source W->User->A cannot deadlock knowledge User->A.

    The same-task case is the former concrete A/User cycle. The cross-task case
    proves a shared owner gate also serializes independent task rows without a
    hidden Workflow/Assignment inversion.
    """
    from backend.db import (
        assignment_repository,
        course_repository,
        source_storage_repository,
        workflow_repository,
    )
    from backend.db.knowledge_storage_repository import reserve_upload
    from backend.domain.knowledge_storage import KNOWLEDGE_RETENTION_TASK_ONLY

    owner_id = _seed_user("teacher")
    course = course_repository.create_course(teacher_id=owner_id, name="C")
    source_task = assignment_repository.create_assignment(
        teacher_id=owner_id, course_id=course.id, name="Source task"
    )
    workflow_repository.ensure_workflow(
        assignment_id=source_task.id, owner_id=owner_id,
    )
    if same_task:
        knowledge_task = source_task
    else:
        knowledge_task = assignment_repository.create_assignment(
            teacher_id=owner_id, course_id=course.id, name="Knowledge task"
        )
        workflow_repository.ensure_workflow(
            assignment_id=knowledge_task.id, owner_id=owner_id,
        )
    barrier = threading.Barrier(2)

    def reserve_source() -> str:
        payload = b"source"
        barrier.wait(timeout=5)
        source_storage_repository.reserve_source_upload(
            file_id=f"pg-source-{uuid.uuid4().hex}",
            file_owner_id=owner_id,
            kind="problem_source",
            original_name="problem.pdf",
            storage_backend="local",
            storage_key=(
                f"assignments/{source_task.id}/{uuid.uuid4().hex}/problem.pdf"
            ),
            content_type="application/pdf",
            requested_bytes=len(payload),
            sha256=hashlib.sha256(payload).hexdigest(),
            assignment_id=source_task.id,
            submission_revision_id=None,
        )
        return "source"

    def reserve_knowledge() -> str:
        barrier.wait(timeout=5)
        reserve_upload(
            owner_id=owner_id,
            original_name="task-note.txt",
            size_bytes=9,
            sha256=hashlib.sha256(
                f"knowledge-{knowledge_task.id}".encode()
            ).hexdigest(),
            retention_policy=KNOWLEDGE_RETENTION_TASK_ONLY,
            origin_assignment_id=knowledge_task.id,
        )
        return "knowledge"

    with ThreadPoolExecutor(max_workers=2) as executor:
        futures = [
            executor.submit(reserve_source),
            executor.submit(reserve_knowledge),
        ]
        assert sorted(future.result(timeout=10) for future in futures) == [
            "knowledge", "source",
        ]


def test_postgres_grading_knowledge_fence_and_cleanup_are_mutually_exclusive(
    pg_database,
    tmp_path,
):
    """Run creation and cleanup serialize on User+ledger with no TOCTOU."""
    from backend.db import (
        assignment_repository,
        course_repository,
        grading_repository,
        workflow_repository,
    )
    from backend.db.knowledge_storage_repository import request_document_cleanup
    from backend.domain.errors import InvalidTransition
    from backend.services.knowledge_storage import persist_knowledge_upload
    from backend.storage.local import LocalStorage

    owner_id = _seed_user("teacher")
    course = course_repository.create_course(teacher_id=owner_id, name="C")
    assignment = assignment_repository.create_assignment(
        teacher_id=owner_id, course_id=course.id, name="A"
    )
    workflow = workflow_repository.ensure_workflow(
        assignment_id=assignment.id, owner_id=owner_id,
    )
    uploaded = persist_knowledge_upload(
        storage=LocalStorage(tmp_path / "grading-cleanup"),
        owner_id=owner_id,
        original_name="frozen.txt",
        content=b"frozen",
    )
    from backend.db.knowledge_repository import replace_document_chunks
    replace_document_chunks(uploaded.document_id, ["frozen"])
    barrier = threading.Barrier(2)

    def start_grading() -> str:
        barrier.wait(timeout=5)
        try:
            grading_repository.create_run_bundle(
                assignment.id,
                teacher_id=owner_id,
                revision_ids=[],
                setup={},
                setup_fingerprint="f" * 64,
                input_manifest={
                    "knowledge_document_ids": [uploaded.document_id],
                },
                workflow_expected_revision=workflow.workflow_revision,
            )
            return "grading_created"
        except InvalidTransition as exc:
            return exc.code

    def cleanup() -> str:
        barrier.wait(timeout=5)
        try:
            request_document_cleanup(uploaded.document_id, owner_id)
            return "cleanup_created"
        except InvalidTransition as exc:
            return exc.code

    with ThreadPoolExecutor(max_workers=2) as executor:
        futures = [executor.submit(start_grading), executor.submit(cleanup)]
        results = {future.result(timeout=10) for future in futures}
    assert results in (
        {"grading_created", "knowledge_document_in_active_grading_run"},
        {"cleanup_created", "knowledge_storage_input_unavailable"},
    )


def test_postgres_grading_and_source_admission_share_workflow_first_order(
    pg_database,
    tmp_path,
):
    """Grading W->User->ledger->A and source W->User->A both complete."""
    from backend.db import (
        assignment_repository,
        course_repository,
        grading_repository,
        source_storage_repository,
        workflow_repository,
    )
    from backend.services.knowledge_storage import persist_knowledge_upload
    from backend.storage.local import LocalStorage

    owner_id = _seed_user("teacher")
    course = course_repository.create_course(teacher_id=owner_id, name="C")
    assignment = assignment_repository.create_assignment(
        teacher_id=owner_id, course_id=course.id, name="A"
    )
    workflow = workflow_repository.ensure_workflow(
        assignment_id=assignment.id, owner_id=owner_id,
    )
    uploaded = persist_knowledge_upload(
        storage=LocalStorage(tmp_path / "grading-source"),
        owner_id=owner_id,
        original_name="frozen.txt",
        content=b"frozen",
    )
    from backend.db.knowledge_repository import replace_document_chunks
    replace_document_chunks(uploaded.document_id, ["frozen"])
    barrier = threading.Barrier(2)

    def start_grading() -> str:
        barrier.wait(timeout=5)
        grading_repository.create_run_bundle(
            assignment.id,
            teacher_id=owner_id,
            revision_ids=[],
            setup={},
            setup_fingerprint="g" * 64,
            input_manifest={"knowledge_document_ids": [uploaded.document_id]},
            workflow_expected_revision=workflow.workflow_revision,
        )
        return "grading"

    def reserve_source() -> str:
        payload = b"source"
        barrier.wait(timeout=5)
        source_storage_repository.reserve_source_upload(
            file_id=f"pg-source-{uuid.uuid4().hex}",
            file_owner_id=owner_id,
            kind="problem_source",
            original_name="problem.pdf",
            storage_backend="local",
            storage_key=(
                f"assignments/{assignment.id}/{uuid.uuid4().hex}/problem.pdf"
            ),
            content_type="application/pdf",
            requested_bytes=len(payload),
            sha256=hashlib.sha256(payload).hexdigest(),
            assignment_id=assignment.id,
            submission_revision_id=None,
        )
        return "source"

    with ThreadPoolExecutor(max_workers=2) as executor:
        futures = [executor.submit(start_grading), executor.submit(reserve_source)]
        assert sorted(future.result(timeout=10) for future in futures) == [
            "grading", "source",
        ]


@pytest.mark.parametrize("archive", [False, True])
def test_postgres_completion_retains_failed_recognition_source(pg_database, tmp_path, archive):
    from backend.tests.test_source_retention import (
        test_completion_retains_unresolved_recognition_source_and_archive,
    )
    test_completion_retains_unresolved_recognition_source_and_archive(
        tmp_path, status="parse_failed", archive=archive,
    )


@pytest.mark.asyncio
@pytest.mark.usefixtures("legacy_cleanup_generation")
async def test_postgres_cleanup_rechecks_saved_inputs(pg_database, tmp_path, monkeypatch):
    from backend.tests.test_source_retention import (
        test_queued_cleanup_rechecks_missing_structured_input_before_delete,
    )
    await test_queued_cleanup_rechecks_missing_structured_input_before_delete(tmp_path, monkeypatch)


def test_postgres_shared_admission_profile_races(pg_database):
    from backend.tests.test_shared_admission import test_platform_profile_has_one_winner_for_insert_and_update
    test_platform_profile_has_one_winner_for_insert_and_update()


@pytest.mark.parametrize("period", ["daily", "weekly", "monthly"])
def test_shared_budget_reservations_and_settlements_are_atomic(pg_database, monkeypatch, period):
    from sqlalchemy import select,func
    from backend.config import settings
    from backend.db.business_config_models import BusinessConfigRecord
    from backend.db.session import session_scope,configure_database
    from backend.db.model_quota_models import SharedModelChargeRecord,ModelDailyUsageRecord
    from backend.services.shared_weekly_budget import reserve, finish, weekly_usage
    from backend.services.model_quota import ModelQuotaError
    monkeypatch.setattr(settings,"shared_pool_quota_mode","weekly_usd")
    monkeypatch.setattr(settings,"shared_pool_weekly_limit_cents",500)
    owner=_seed_user("teacher")
    with session_scope() as session:
        session.add(BusinessConfigRecord(id="global", overrides={"shared_pool_quota_period": period},
                                         version=1, updated_at=time.time()))
    from backend.tests.shared_pool_fixtures import seed_model
    _, route = seed_model(monkeypatch, price=dict(input_rate=0,cached_rate=0,write_rate=0,output_rate=100000))
    def admit(_):
        try:return reserve(owner,"fixture",1000,key_route=route,max_output_tokens=10000)[0]
        except ModelQuotaError:return None
    with ThreadPoolExecutor(max_workers=12) as pool:
        ids=[id for id in pool.map(admit,range(24)) if id]
    assert len(ids) == 5
    usage={"input_tokens":0,"output_tokens":10000,"total_tokens":10000,
           "input_tokens_details":{"cached_tokens":0,"cache_write_tokens":0},"output_tokens_details":{"reasoning_tokens":4000}}
    with ThreadPoolExecutor(max_workers=12) as pool:
        list(pool.map(lambda id:finish(owner,id,usage=usage),ids*3))
    configure_database().dispose()
    with pytest.raises(ModelQuotaError,match="weekly_limit_reached"):reserve(owner,"fixture",1000,key_route=route,max_output_tokens=10000)
    with session_scope() as session:
        assert session.scalar(select(func.sum(SharedModelChargeRecord.cost_nano_usd))) == 5_000_000_000
        assert session.scalar(select(ModelDailyUsageRecord)) is None
        assert weekly_usage(session, owner)["quota_period"] == period


def test_key_reset_after_receipt_read_before_settlement(pg_database, monkeypatch):
    from backend.db.model_quota_models import SharedModelChargeRecord
    from backend.db.session import session_scope
    from backend.db.shared_key_models import SharedKey, SharedKeyPool
    from backend.services import shared_weekly_budget
    from backend.services.shared_keys import POOL_ID, reset_key_billing, settle_key
    from backend.tests.shared_pool_fixtures import seed_model
    from backend.tests.test_shared_weekly_budget import usage

    owner = _seed_user("teacher")
    _, route = seed_model(monkeypatch)
    charge_id, _ = shared_weekly_budget.reserve(owner, "fixture", 1000, key_route=route)

    def reset_then_settle(session, charge):
        # Commit a reset in another transaction while finish holds stale charge data.
        with session_scope() as admin:
            admin.get(SharedKeyPool, POOL_ID, with_for_update=True)
            reset_key_billing(admin, admin.get(SharedKey, route.id))
        settle_key(session, charge)

    monkeypatch.setattr(shared_weekly_budget, "settle_key", reset_then_settle)
    shared_weekly_budget.finish(owner, charge_id, usage=usage())
    with session_scope() as session:
        row = session.get(SharedKey, route.id)
        assert row.held_nano_usd == row.spent_nano_usd == 0
        assert session.get(SharedModelChargeRecord, charge_id).cost_nano_usd == 139500


def test_weekly_unknown_hold_does_not_block_waiting_for_live_reservations(pg_database, monkeypatch):
    from backend.config import settings
    from backend.db.model_quota_models import SharedModelChargeRecord
    from backend.db.session import session_scope
    from backend.services.shared_weekly_budget import reserve, finish
    from backend.services.model_quota import ModelQuotaError
    monkeypatch.setattr(settings, 'shared_pool_weekly_limit_cents', 500)
    owner = _seed_user('teacher')
    from backend.tests.shared_pool_fixtures import seed_model
    _, route = seed_model(monkeypatch, price=dict(input_rate=0,cached_rate=0,write_rate=0,output_rate=100000))
    unknown, _ = reserve(owner,"fixture",1000,key_route=route, max_output_tokens=16)
    finish(owner, unknown)
    held = [reserve(owner,"fixture",1000,key_route=route, max_output_tokens=10000)[0] for _ in range(5)]
    with pytest.raises(ModelQuotaError, match='shared_pool_budget_pending'):
        reserve(owner,"fixture",1000,key_route=route,max_output_tokens=10000)
    finish(owner, held[0], usage={'input_tokens': 0, 'output_tokens': 100, 'total_tokens': 100,
        'input_tokens_details': {'cached_tokens': 0, 'cache_write_tokens': 0}})
    reserve(owner,"fixture",1000,key_route=route,max_output_tokens=10000)
    with session_scope() as session:
        row = session.get(SharedModelChargeRecord, unknown)
        assert row.state == 'unknown' and row.cost_nano_usd is None


def test_shared_text_probe_start_order_is_atomic_on_postgres(pg_database):
    from backend.db.shared_image_repository import shared_text_evidence, set_shared_text_evidence
    from backend.models import ProviderConfig
    owner = _seed_user("teacher")
    config = ProviderConfig(provider_type="openai", model="gpt-6-luna", api_key="synthetic")
    def start(_):
        return shared_text_evidence(owner, config, start_probe=True)
    with ThreadPoolExecutor(max_workers=8) as pool:
        snapshots = list(pool.map(start, range(8)))
    assert len({snapshot.updated_at for snapshot in snapshots}) == 8
    latest = max(snapshots, key=lambda s:s.updated_at)
    for snapshot in snapshots:
        assert set_shared_text_evidence(owner, snapshot, status="verified", checked_at=123,
            reason=None) is (snapshot is latest)
    assert shared_text_evidence(owner, config).status == "verified"


def test_workflow_deadline_interrupts_a_database_lock_wait(pg_database):
    from sqlalchemy import text
    from backend.domain.errors import DomainError
    from backend.db.session import get_engine, session_scope
    from backend.services.workflow_deadlines import guard_publication

    with get_engine().begin() as holder:
        holder.execute(text("SELECT pg_advisory_xact_lock(710731)"))
        with pytest.raises(DomainError, match="grading_wall_time_limit_reached") as error:
            with session_scope() as session:
                session.execute(text("SET LOCAL statement_timeout = '5s'"))
                guard_publication(session, {"deadline_at": time.time() + 0.2}, "grading")
                session.execute(text("SELECT pg_advisory_xact_lock(710731)"))
        assert error.value.__cause__.orig.sqlstate == "57014"
    with session_scope() as session:
        assert session.scalar(text("SELECT pg_try_advisory_xact_lock(710731)"))


@pytest.mark.parametrize("kind", ["question_preparation", "grading"])
@pytest.mark.parametrize("lock_target", ["job", "workflow"])
def test_deadline_sweep_finishes_other_teacher_before_lock_release(pg_database, monkeypatch, kind, lock_target):
    from sqlalchemy import select
    from backend.config import settings
    from backend.db import grading_repository as grades, workflow_repository as flows
    from backend.db.models import GradingRunRecord
    from backend.db.session import session_scope
    from backend.services.grading_runs import poll_queued_runs
    from backend.tests.test_task_execution_control import claim_workload, seed_queued_workload

    monkeypatch.setattr(settings, "workload_max_in_flight", 2)
    jobs = [seed_queued_workload(kind) for _ in range(2)]
    is_grading = kind == "grading"
    table = GradingRunRecord if is_grading else flows.WorkflowOperationRecord
    now = time.time()
    for owner, assignment, job in jobs:
        flows.update_workflow(assignment, owner_id=owner, active_operation=kind, active_job_id=job)
        claim_workload(kind, owner, job)
        with session_scope() as session:
            row = session.get(table, job)
            if is_grading:
                row.started_at, row.lease_expiry = now - 5500, now - 10
            else:
                row.lease_expires_at = now - 10
                row.checkpoint = {"execution_deadline": {
                    "attempt": row.attempt, "started_at": now - 2000, "deadline_at": now - 100}}

    def sweep():
        if is_grading:
            grades.expire_overdue_runs()
        else:
            flows.expire_overdue_operations([kind])

    def check(index, active):
        owner, assignment, job = jobs[index]
        with session_scope() as session:
            row = session.get(table, job)
            terminal = "failed" if is_grading else "error"
            assert row.status == ("running" if active else terminal)
            if not active:
                assert (row.error_message if is_grading else row.error_code) == kind + "_wall_time_limit_reached"
        assert flows.get_workflow(assignment, owner_id=owner).active_job_id == (job if active else None)

    _, locked_assignment, locked_job = jobs[0]
    waiting_owner, _, waiting_job = seed_queued_workload("submission_recognition")
    with ThreadPoolExecutor(1) as executor:
        with session_scope() as holder:
            key = table.id if lock_target == "job" else flows.AssignmentWorkflowRecord.assignment_id
            holder.execute(select(key).where(key == (locked_job if lock_target == "job" else locked_assignment))
                           .with_for_update()).scalar_one()
            executor.submit(sweep).result(timeout=5)
            check(0, active=True)
            check(1, active=False)
            claimable = poll_queued_runs() if is_grading else [row.id for row in flows.list_claimable_operations([kind])]
            assert locked_job not in claimable
            claim = executor.submit(claim_workload, "submission_recognition", waiting_owner, waiting_job)
            assert claim.result(timeout=5).status == "running"
    sweep()
    check(0, active=False)


def test_knowledge_deadline_sweep_defers_locked_owner_only(pg_database):
    from sqlalchemy import select
    from backend.db import knowledge_ingestion_repository as repo
    from backend.db.models import KnowledgeIngestionRecord, UserRecord
    from backend.db.session import session_scope
    from backend.tests.test_knowledge_ingestion import queued

    jobs = [queued(), queued()]
    for _, _, job_id in jobs:
        repo.claim_next(job_id=job_id)
        with session_scope() as session:
            job = session.get(KnowledgeIngestionRecord, job_id)
            clock = {"started_at": time.time() - 1900, "deadline_at": time.time() - 100}
            job.configuration = {**job.configuration, "execution_deadline": clock}
    with ThreadPoolExecutor(1) as executor:
        with session_scope() as holder:
            holder.execute(select(UserRecord.id).where(UserRecord.id == jobs[0][0]).with_for_update()).scalar_one()
            executor.submit(repo.expire_overdue_ingestions).result(timeout=5)
            with session_scope() as session:
                assert session.get(KnowledgeIngestionRecord, jobs[0][2]).status == "processing"
                assert session.get(KnowledgeIngestionRecord, jobs[1][2]).status == "paused"
    repo.expire_overdue_ingestions()
    assert repo.manifest(jobs[0][1], jobs[0][0])["summary"]["error_code"] == "knowledge_wall_time_limit_reached"


def test_postgres_student_closure_preserves_teacher_grades(pg_database, group, monkeypatch):
    from backend.tests.test_student_work import test_student_closure_keeps_graded_work_private_to_the_teacher
    test_student_closure_keeps_graded_work_private_to_the_teacher(group, monkeypatch)
