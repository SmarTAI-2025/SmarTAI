import json
from types import SimpleNamespace

import pytest

from backend.services import task_facade
from backend.services.source_question_units import source_question_units
from backend.tests.rubric_fixtures import add_reviewed_question
from backend.tests.test_submission_incremental import _claim, _questions, _registry, _seed_task


@pytest.mark.asyncio
@pytest.mark.parametrize("heading,fence", [("Question 4", "```python"), ("**Question 4**", "```"),
                                             ("# Question 4", "~~~python"), ("Q4:", "```python"),
                                             ("Question 4: Programming", "```python")])
async def test_completed_code_page_with_question_comment_keeps_its_answer(monkeypatch, heading, fence):
    owner, task = _seed_task()
    known = {"q1": "concept", "q4": "编程题"}
    for i, (qid, kind) in enumerate(known.items()):
        add_reviewed_question(task, teacher_id=owner, q_id=qid, order_index=i,
                              number=qid[1:], type=kind, stem="Write a program" if qid=="q4" else "State the premise",
                              criterion="Award 10 points", max_score=10)
    codes = {"q1": "The premise.", "q4": "# Q4\nprint(3)"}
    async def call(messages):
        answers = [dict(q_id=q["q_id"], number=q["q_id"][1:], type=known[q["q_id"]], content=codes[q["q_id"]], flag=[])
                   for q in _questions(messages)]
        return SimpleNamespace(content=json.dumps(dict(stu_id="S1", stu_name="Student One", stu_ans=answers)))
    registry = _registry(monkeypatch, call)
    pages = {1:"Question 1: The premise.", 2:f"{heading}\n\n{fence}\n{codes['q4']}\n{fence[:3]}"}
    async def read(**kwargs):
        await kwargs["on_pages"]([dict(page_number=n,text=t) for n,t in pages.items()])
        return SimpleNamespace(text="\n\n".join(pages.values()),
                               recognition={"coverage":{"processed_pages":[1,2],"requested_pages":[1,2]}})
    monkeypatch.setattr(task_facade, "read_question_source", read)
    queued = task_facade.queue_task_submission_parsing(task_id=task, owner_id=owner, filename="S1.txt",
        content=b"Original synthetic submission", content_type="text/plain", registry=registry)
    await task_facade.run_durable_submission_recognition(_claim(owner, queued["job_id"]))
    result = task_facade.get_task(task_id=task, owner_id=owner)
    assert result["status"] == "submissions_ready"
    answers = {a["q_id"]:a for a in result["student_data"]["S1"]["stu_ans"]}
    assert answers["q4"]["content"] == codes["q4"]
    assert "recognition_failed" not in answers["q4"]["flag"]


def test_code_comments_preserve_real_repeats_math_headings_and_cross_page_continuations():
    pages = {1:"Question 4\n\n```python\n# Q4\nprint(3)\n```", 2:"Question 4: continued\nexplanation"}
    def units(pages, enabled):
        return source_question_units(pages, known_numbers={"1","4"}, programming_numbers=enabled, source_complete=True)
    assert [(u.number,u.closure) for u in units(pages, {"4"})] == [("4","source_end")]
    assert any(u.closure == "repeated_heading" for u in units(pages, set()))
    repeated = {1:pages[1], 2:"Question 1: another answer", 3:"Question 4: different attempt"}
    assert [u.closure for u in units(repeated, {"4"}) if u.number=="4"] == ["repeated_heading"]*2
    incomplete = {1:"Question 4\n```python\n# Q4\nprint(3)"}
    assert any(u.closure == "repeated_heading" for u in units(incomplete, {"4"}))
