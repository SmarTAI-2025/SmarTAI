"""Paused votes can be resumed, while manual failed-item retries grade again."""
import pytest
import asyncio
import json
from types import SimpleNamespace

from backend.tests.test_task_grading_retry import case, start
from backend.tests.test_grading_checkpoints import prepare, retry, stop
from backend.db import provider_repository, workflow_repository as workflows, grading_repository as grades
from backend.models import ProviderConfig, ExpertResult, TaskGradingSetup, StudentAnswerInfo
from backend.services import task_facade, math_grading_context as context, math_rubric_plan as rubric
from backend.services.task_execution import continue_manual_grading
from backend.skills.math_grading import MathAssessment, TRACE_VERSION


@pytest.mark.parametrize("confidence", [.95, None, 0])
@pytest.mark.parametrize("manual_handoff", [False, True])
def test_saved_votes_resume_after_pause_but_manual_handoff_retries_fresh(
    case, monkeypatch, confidence, manual_handoff,
):
    task_id, owner = case
    flow = workflows.get_live_workflow(task_id, owner_id=owner)
    first = flow.grading_setup['selected_provider_ids'][0]
    second = provider_repository.upsert_provider_config(owner, ProviderConfig(
        provider_type='openai', api_key='synthetic-not-a-key', model='synthetic-second',
        base_url='https://api.openai.com/v1'),
        master_key='test-suite-provider-master-key-0123456789abcdef').id
    config={**flow.grading_setup,'selected_provider_ids':[first,second],
            'primary_provider_id':first,'aggregation_method':'weighted_average',
            'expert_weights':{first:1,second:1}}
    workflows.update_workflow(task_id,owner_id=owner,grading_setup=config)
    run_id=start(case,'two-initial-votes')['job_id']
    checkpoints, questions, revisions, _ = prepare(case,run_id)
    question=questions[0]; student=revisions[0][1]
    problem=context.problem_from_question(question)
    plan=rubric.fallback_math_rubric_plan(problem)
    checkpoints.save_math_plan(problem,plan)
    def vote(provider_id, score, comment):
        assessment = MathAssessment(
            route_id='holistic', route_reason='Original rubric.', score=score,
            confidence=confidence, comment=comment, claims=[],
        )
        trace = {
            'version': TRACE_VERSION, 'plan_id': plan.plan_id,
            'assessment': assessment.model_dump(mode='json'), 'review_pending': True,
            'relevance_review_pending': True, 'review_advisory': True, 'evidence': [],
        }
        return ExpertResult(
            provider=provider_id, provider_id=provider_id, score=score, max_score=10,
            confidence=confidence, comment=comment, steps=[], raw_output=json.dumps(trace),
        )

    for pid, score in [(first, 8), (second, 6)]:
        checkpoints.save_expert(student, question.q_id, pid, 0, vote(pid, score, 'Synthetic saved assessment.'))
    assert grades.list_results_for_run(run_id)==[]
    stop(case,run_id)
    row=next(x for x in grades.list_results_for_run(run_id) if x.q_id==question.q_id)
    assert row.ai_score==7
    assert len(row.ai_expert_results)==2
    assert 'grading_paused' in row.initial_review_reasons
    assert all(not x.get('error_kind') for x in row.ai_expert_results)
    if manual_handoff:
        revision = workflows.get_live_workflow(task_id, owner_id=owner).workflow_revision
        continue_manual_grading(task_id=task_id, owner_id=owner, job_id=run_id, expected_revision=revision)
        public = task_facade.task_results(task_id=task_id, owner_id=owner)
        correction = next(x for x in public['results'][0]['corrections'] if x['q_id'] == question.q_id)
        assert correction['score'] == 7
        assert [x['score'] for x in correction['expert_results']] == [8, 6]
        assert all(x['comment'] == 'Synthetic saved assessment.' for x in correction['expert_results'])
        assert all(x['raw_output'] is None for x in correction['expert_results'])
    resumed=retry(case,'resume-after-two-votes')
    restored,_,_,_=prepare(case,resumed,'resumed-worker')
    assert len(restored.saved) == (0 if manual_handoff else 2)
    from backend.agents import multi_expert
    from backend.skills import math_grading
    providers={pid:SimpleNamespace(provider_id=pid) for pid in (first,second)}
    registry=SimpleNamespace(list_available=lambda:list(providers.values()),get=lambda key:providers.get(key))
    initial_calls = []

    class ControlledExpert:
        name = 'synthetic'
        uses_math_evidence = True

        def __init__(self, provider, **kwargs):
            self.provider_id = provider.provider_id

        async def grade(self, *args, **kwargs):
            assert manual_handoff, 'Resuming a paused run should use its saved vote'
            initial_calls.append(self.provider_id)
            score = 4 if self.provider_id == first else 6
            return vote(self.provider_id, score, 'New assessment after manual retry.')

    review_calls=[]
    async def fake_review(problem,answer,experts,provider,**kwargs):
        review_calls.append(len(experts)); return experts
    monkeypatch.setattr(multi_expert, 'get_skill_for_type', lambda _: ControlledExpert)
    monkeypatch.setattr(math_grading,'review_math_experts',fake_review)
    result=asyncio.run(restored.run(multi_expert.run_multi_expert(
        problem=problem,answer=StudentAnswerInfo(q_id=question.q_id,number='1',type='concept',content='Synthetic answer.'),
        student_id=student,registry=registry,grading_setup=TaskGradingSetup.model_validate(config),
        aggregation_method='weighted_average')))
    assert result.score == (5 if manual_handoff else 7)
    assert sorted(initial_calls) == (sorted([first, second]) if manual_handoff else [])
    assert review_calls==[2]
