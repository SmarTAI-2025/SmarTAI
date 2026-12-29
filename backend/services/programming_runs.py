"""Question-scoped test preparation and submission-scoped execution for programming.

The leased grading run owns these records. Only a successful preparation or a
validated execution can be restored. A failed-only retry can inherit the
shared test basis without inheriting the failed student's execution.
"""
from __future__ import annotations

import ast
import asyncio
import hashlib
import json
import keyword
import math
import re
import uuid
from collections import defaultdict, deque
from contextlib import contextmanager
from contextvars import ContextVar
from copy import deepcopy
from dataclasses import asdict, dataclass, replace
from typing import Literal

from backend.config import settings
from backend.db import grading_repository
from backend.models import ProblemInfo, StudentAnswerInfo, TestCase, is_programming_question_type
from pydantic import ValidationError
from backend.services.grading_checkpoints import CheckpointWriteError, current_checkpoints
from backend.services.programming_reference_inputs import ReferenceInputCase, expectations_from_reference
from backend.services.programming_submission_mapping import (
    C_FAMILY_FLAG, NATIVE_LANGUAGES, PYTHON_FLAG, SOURCE_LANGUAGE_FLAGS, has_markup_fence,
)
from backend.services.programming_test_contract import has_function_only_contract, native_standard_supported
from backend.services.python_source_encoding import PythonSourceEncodingError, python_execution_source
from backend.tools.code_interpreter import ExecutionReport, FunctionReturnUnavailable, TestResult, HostCodeExecutionDisabled
from backend.tools.oci_grading_runner import IsolatedRunnerUnavailable, NativeBuildUnavailable
from backend.tools.structured_llm import (
    PermanentLLMError, StructuredOutputBoundsError, StructuredOutputInvalidError, TransientLLMError,
)

VERSION = "programming_run_v1"
PREPARED = grading_repository.PROGRAMMING_CASES_PREPARED
QUESTION_OUTPUT = grading_repository.QUESTION_OUTPUT_OBSERVED
AUXILIARY = grading_repository.PROGRAMMING_AUXILIARY_CHECK
STARTED = grading_repository.PROGRAMMING_PREPARATION_STARTED
PARTIAL = grading_repository.PROGRAMMING_EXECUTION_PARTIAL
COMPLETED = grading_repository.PROGRAMMING_EXECUTION_COMPLETED
_REUSABLE = (PREPARED, PARTIAL, COMPLETED, AUXILIARY, QUESTION_OUTPUT)
_QUESTION_BASIS = (PREPARED, QUESTION_OUTPUT)
_current = ContextVar("programming_run", default=None)


def digest(data):
    payload = json.dumps(data, ensure_ascii=False, sort_keys=True, separators=(",", ":"), allow_nan=False)
    return hashlib.sha256(payload.encode()).hexdigest()


def input_review_fingerprint(problem, cases):
    from backend.services.programming_rubric import domain_criterion

    return digest(["programming_input_review_v1", problem.stem, domain_criterion(problem) or "",
                   [case.model_dump(mode="json") for case in cases]])


def source_hash(code):
    return hashlib.sha256(code.encode()).hexdigest()


@dataclass
class ProgrammingEvidence:
    status: Literal["executed", "unavailable", "unsupported", "no_submission", "code_only"]
    code: str
    cases: list[TestCase]
    report: ExecutionReport | None = None
    reason: str = ""
    evidence_id: str = ""
    case_ids: tuple[str, ...] = ()
    source_language: str | None = None
    domain_review: dict | None = None
    source_positions: tuple[int, ...] = ()


def _saved(run_id, manifest, owner, *, auxiliary_events=None, kinds=None):
    # Failed-only manifests carry small source references. Keep large output
    # and every case observation exactly once, in the originating run.
    records = {}
    references = manifest.get("programming_artifacts") or {}
    if kinds is None:
        kinds = _REUSABLE
    else:
        references = {key: ref for key, ref in references.items() if ref.get("kind") in kinds}
    if auxiliary_events is not None:
        kinds = (AUXILIARY,)
        references = {key: ref for key, ref in references.items() if ref.get("kind") == AUXILIARY}
    source_runs = {ref["origin_run"] for ref in references.values()}
    for source in source_runs:
        for event in grading_repository.list_events(source, actor_id=owner, messages=kinds):
            row = event["payload"]
            ref = references.get(row.get("key"), {})
            if (row.get("owner") == owner and row.get("version") == VERSION
                    and ref.get("origin_run") == source and ref.get("digest") == row.get("digest")
                    and ref.get("kind") == row.get("kind")):
                records[row["key"]] = row
    if references.keys() - records.keys():
        raise CheckpointWriteError("programming_retry_evidence_missing")
    current = (auxiliary_events if auxiliary_events is not None else
               grading_repository.list_events(run_id, actor_id=owner, messages=(*kinds, STARTED)))
    for event in current:
        row = event["payload"]
        if row.get("version") == VERSION and row.get("owner") == owner:
            records[row["key"]] = row
    return records


def auxiliary_for_handoff(run, manifest, events):
    """Read completed or uncertain checks under the existing stop transaction."""
    current = [{"payload": event.payload} for event in events if event.message == AUXILIARY]
    records = _saved(run.id, manifest, run.teacher_id, auxiliary_events=current)
    for key, record in records.items():
        if (record.get("kind") != AUXILIARY or record.get("assignment") != run.assignment_id
                or record.get("key") != key or record.get("digest") != digest(record.get("value"))):
            raise CheckpointWriteError("programming_checkpoint_identity_invalid")
    return {key: record["value"] for key, record in records.items()}


def _reusable_on_retry(row):
    return row["kind"] in _REUSABLE and (row["kind"] != AUXILIARY or row["value"].get("status") == "done")


def artifacts_for_retry(run_id, manifest, owner, *, shared_only=False):
    # An interrupted preparation has unknown submission status and is never
    # inherited as a success. Only an explicit retry may start it again.
    kinds = _QUESTION_BASIS if shared_only else None
    return {k: {**{field: row[field] for field in ("origin_run", "kind", "digest")},
                **({"q_id": row["value"]["q_id"]} if row["kind"] == PREPARED else {})}
            for k, row in _saved(run_id, manifest, owner, kinds=kinds).items()
            if (kinds is None or row["kind"] in kinds) and _reusable_on_retry(row)}


def runtime_identity():
    return {"mode": settings.program_runner_mode, "image": settings.program_runner_image,
            "runtime": settings.program_runner_runtime, "version": VERSION}


class ProgrammingRun:
    def __init__(self, provider=None):
        self.provider = provider
        self.checkpoints = current_checkpoints()
        self.question_basis_frozen = getattr(self.checkpoints, "prepared_questions_only", False)
        self.records = {}
        self.owner = None
        self.assignment = None
        self.run_id = uuid.uuid4().hex
        if self.checkpoints:
            cp = self.checkpoints
            run = grading_repository.get_run(cp.run_id)
            self.owner, self.assignment, self.run_id = run.teacher_id, run.assignment_id, run.id
            self.records = _saved(run.id, cp.manifest, self.owner)
        self.restored_evidence_ids = {r["value"]["evidence_id"] for r in self.records.values()
                                      if r["kind"] == COMPLETED and r["value"].get("evidence_id")}
        self.locks = {}
        # A shared unsuccessful attempt stops this batch's fan-out. It is never
        # persisted as a valid set of tests or a completed student execution.
        self.failures = {}
        self.domain_reviews = {}

    def lock(self, key):
        return self.locks.setdefault(key, asyncio.Lock())

    def store(self, kind, key, value):
        if kind == PREPARED and getattr(self.checkpoints, "manifest", {}).get("collection_task"):
            from backend.services.collection_basis import require_material
            require_material(self.checkpoints.manifest, "test_suite", value["q_id"], [key, value["suite_hash"]])
        row = {"kind": kind, "version": VERSION, "owner": self.owner, "assignment": self.assignment,
               "origin_run": self.run_id, "key": key, "value": value, "digest": digest(value)}
        if self.checkpoints:
            try:
                grading_repository.record_event(self.run_id, worker_id=self.checkpoints.worker_id,
                    level="info", message=kind, payload=row)
            except Exception as exc:
                raise CheckpointWriteError("programming_checkpoint_failed") from exc
        self.records[key] = row

    def read(self, key, kind):
        row = self.records.get(key)
        if row is None or row.get("kind") != kind:
            return None
        if (row.get("version") != VERSION or row.get("owner") != self.owner
                or row.get("assignment") != self.assignment or row.get("key") != key
                or row.get("digest") != digest(row.get("value"))):
            raise CheckpointWriteError("programming_checkpoint_identity_invalid")
        if row["origin_run"] != self.run_id and not _reusable_on_retry(row):
            return None  # A retry manifest created before the success-only filter.
        return deepcopy(row["value"])


def current_programming_run():
    return _current.get()


@contextmanager
def programming_run(registry, grading_setup):
    existing = _current.get()
    if existing is not None:
        yield existing
        return
    provider = None
    if grading_setup and callable(getattr(registry, "get", None)):
        provider = registry.get(grading_setup.primary_provider_id)
    elif callable(getattr(registry, "pick_default", None)):
        provider = registry.pick_default()
    state = ProgrammingRun(provider)
    token = _current.set(state)
    try:
        yield state
    finally:
        _current.reset(token)


_ENCLOSING_FENCE = re.compile(
    r"\s*(?P<fence>(?P<marker>`|~)(?P=marker){2,})(?P<language>python|py|c\+\+|cpp|c|java)?[ \t]*\r?\n"
    r"(?P<source>.*?)^[ \t]*(?P=fence)(?P=marker)*[ \t]*\s*",
    re.DOTALL | re.MULTILINE | re.IGNORECASE,
)


_DOCUMENT_BLOCK = re.compile(
    r"^[ \t]*(?P<fence>(?P<marker>`|~)(?P=marker){2,})(?P<language>python|py|c\+\+|cpp|c|java)?[ \t]*\r?\n"
    r"(?P<source>.*?)^[ \t]*(?P=fence)(?P=marker)*[ \t]*(?=\r?$)", re.I | re.M | re.S)
_DOCUMENT_RULE = re.compile(r"(?:(?:-[ \t]*){3,}|(?:\*[ \t]*){3,}|(?:_[ \t]*){3,})")
_DOCUMENT_LABEL = re.compile(r"(?:question\s*|problem\s*|q\s*|第\s*)[\d一二三四五六七八九十百零〇两]+(?:\.\d+)*\s*题?", re.I)
_SOURCE_CAPTION = re.compile(
    r"(?:my |the |here(?: is|'s) (?:my |the )?|below is (?:my |the )?)?"
    r"(?:submitted |python |final )?(?:answer|implementation|solution|source code|code)(?: (?:is|as) (?:below|follows))?"
    r"|(?:以下|下面|这是|我的|提交的)*(?:是|为)?(?:我的|本题的)?(?:Python\s*)?(?:代码|作答|程序|实现|解答|答案)(?:如下)?",
    re.I)


def _outside_display_math(lines):
    """Keep line indices while masking complete Markdown display formulas."""
    visible = list(lines)
    end_marker = ""
    for index, line in enumerate(lines):
        text = line.strip()
        if not end_marker:
            if not text.startswith(("$$", "\\[")):
                continue
            start = index
            end_marker = "$$" if text.startswith("$$") else "\\]"
            text = text[2:]
        if text.endswith(end_marker):
            visible[start:index + 1] = [""] * (index - start + 1)
            end_marker = ""
    return visible


def _explanation_line(line):
    """Recognize document text at the edge of a program, never inside its body."""
    title = re.sub(r"^(?:#{1,6}|[-*+]|\d+[.)])[ \t]+", "", line).strip("* ")
    if _SOURCE_CAPTION.fullmatch(title.strip("：:。.！! ")):
        return True
    if not title or title.startswith(("$$", "\\[")) or re.match(r"(?:`{3,}|~{3,})", title) or _DOCUMENT_LABEL.match(title):
        return False
    if re.fullmatch(r"[\u3400-\u9fff]{2,}", title) or re.match(r"^`[^`\n]+`\s*[^\W\d_]", title):
        return True
    # Code, including an incomplete statement, may contain words and formulas
    # in literals. Only consider lines that start like prose or typeset math.
    if not re.match(r"[^\W\d_]\w*(?:[ \t,，]+(?:[^\W\d_]|[\$`])|[:：])|[\u3400-\u9fff]|\$|\\(?:\(|\[)|"
                    r"[\w()]+\s*=\s*\$", title):
        return False
    first = title.split(maxsplit=1)[0]
    if keyword.iskeyword(first) or title.endswith((";", "{", "}")):
        return False
    try:
        ast.parse(title)
    except SyntaxError:
        return True
    except (ValueError, RecursionError):
        pass
    return False


def _unfenced_document_program(source, question_number):
    """Trim only outer explanations; require the remaining *whole* Python program."""
    lines = source.splitlines(keepends=True)
    # Treat a displayed formula as one piece of prose, even if its contents
    # also happen to parse as Python. Slice source from the untouched lines.
    margins = _outside_display_math(lines) if "$$" in source or "\\[" in source else lines

    def margin(line):
        text = line.rstrip("\r\n")
        if not text.strip():
            return True
        if text.startswith(("#", " ", "\t")) or (text.isascii() and text.isidentifier()):
            return False
        return _explanation_line(text)

    start, end = 0, len(lines)
    while start < end and margin(margins[start]):
        start += 1
    while end > start and margin(margins[end - 1]):
        end -= 1
    # Leave plain modules (including leading/trailing whitespace) byte-for-byte
    # intact. Never hunt for a parseable subset inside a broken student program.
    if start == end or not ("".join(lines[:start]).strip() or "".join(lines[end:]).strip()):
        return source
    candidate = "".join(lines[start:end])
    heading = re.sub(r"^#{1,6}[ \t]+", "", lines[start].strip()).strip("*$ ：:")
    if _DOCUMENT_LABEL.fullmatch(heading):
        from backend.services.teacher_score_constraints import normalize_question_number
        if normalize_question_number(heading) != normalize_question_number(question_number):
            raise ValueError("programming_question_heading_mismatch")
        if not lines[start].lstrip().startswith("#"):
            candidate = "".join(lines[start + 1:end])
    if len(candidate.encode()) > 64 * 1024:
        return candidate  # evidence_for_answer reports the source size limit.
    try:
        module = ast.parse(candidate)
    except (SyntaxError, ValueError, RecursionError):
        module = None
    if module and any(isinstance(node, (ast.FunctionDef, ast.AsyncFunctionDef, ast.Call)) for node in ast.walk(module)):
        return candidate
    raise ValueError("programming_ambiguous_code_blocks")


def _document_program(content, question_number):
    """Select complete fenced source only if all surrounding lines are document text."""
    from backend.services.teacher_score_constraints import normalize_question_number

    target = normalize_question_number(question_number)
    blocks = list(_DOCUMENT_BLOCK.finditer(content))
    if not blocks:
        return None
    selected, seen = [], set()
    end = 0
    for block in [*blocks, None]:
        label = None
        outside = content[end:block.start() if block else len(content)]
        for line in _outside_display_math(outside.splitlines()):
            line = line.strip()
            if not line or _DOCUMENT_RULE.fullmatch(line):
                continue
            title = re.sub(r"^#{1,6}[ \t]+", "", line).strip("*$ ")
            number, _, caption = re.match(r"^(.*?)(\s*[-–—:：]+\s*|$)(.*)$", title).groups()
            if _DOCUMENT_LABEL.fullmatch(number):
                if caption and not (re.fullmatch(r"programming(?: question)?|编程题", caption, re.I)
                                    or _explanation_line(caption)):
                    return None
                next_label = normalize_question_number(number)
                if block is None or (label is not None and next_label != label):
                    return None
                if next_label == label:
                    # A page title and the student's heading can name the same
                    # following block. Neither changes the source it contains.
                    continue
                if next_label in seen:
                    return None
                label = next_label
                seen.add(label)
                continue
            if _explanation_line(line):
                continue
            return None
        if block is None:
            break
        if label is None and len(blocks) > 1:
            return None
        if not label or label == target:
            selected.append(block)
        end = block.end()
    if len(selected) == 1:
        block, = selected
        if not has_markup_fence(block["source"], python=(block["language"] or "python").lower() in {"python", "py"}):
            return block["source"]
    return None


def _source(content, *, question_number=None):
    """Remove document markup only when it identifies one answer unambiguously."""
    candidate = content
    plain_source = content
    if question_number and has_markup_fence(content):
        selected = _document_program(content, question_number)
        if selected is not None:
            return selected
    if question_number:
        from backend.services.teacher_score_constraints import normalize_question_number
        heading, _, body = content.lstrip().partition("\n")
        title = re.sub(r"^#{1,6}[ \t]+", "", heading.strip())
        title = re.sub(r"\*\*([^*]+)\*\*", r"\1", title)
        title = re.sub(r"^\$([^$]+)\$$", r"\1", title)
        label = re.sub(r"\s*[-–—:：]+\s*(?:programming(?: question)?|编程题)\s*$", "", title, flags=re.I)
        number = normalize_question_number(label)
        # A bare Q4 may itself be a Python expression. Only a fence or an
        # explicit document label distinguishes a heading from source.
        # An unfenced Markdown heading is also a valid Python comment. Keep it
        # in untagged legacy modules, including a .txt recognized as Python.
        comment = heading.strip().startswith("#")
        explicit = not comment and (title != heading.strip() or label != title or title.endswith((":", "：")))
        if number == normalize_question_number(question_number):
            candidate = body
            if explicit:
                plain_source = body
        elif explicit and re.fullmatch(r"[0-9]+(?:\.[0-9]+)*", number):
            raise ValueError("programming_question_heading_mismatch")
    fenced = _ENCLOSING_FENCE.fullmatch(candidate)
    language = fenced["language"] if fenced else None
    source = fenced["source"] if fenced else plain_source
    if has_markup_fence(source, python=(language or "python").lower() in {"python", "py"}):
        raise ValueError("programming_ambiguous_code_blocks")
    if question_number and not fenced:
        excerpt = _unfenced_document_program(candidate, question_number)
        if excerpt != candidate:
            return excerpt
    return source


def _validate_report(report, cases):
    if (not isinstance(report, ExecutionReport) or len(report.results) != len(cases)
            or report.total_count != len(cases) or report.passed_count != sum(r.passed for r in report.results)
            or not math.isclose(report.pass_rate, report.passed_count / len(cases))):
        raise ValueError("programming_execution_contract_invalid")
    ids = set()
    for index, (case, result) in enumerate(zip(cases, report.results, strict=True)):
        if (result.test != case or result.executed is not True or type(result.passed) is not bool
                or (result.case_index is not None and result.case_index != index)
                or not math.isfinite(result.duration_ms) or result.duration_ms < 0):
            raise ValueError("programming_execution_contract_invalid")
        if settings.runtime_environment == "production" and result.isolation_mode != "oci_container":
            raise ValueError("programming_execution_contract_invalid")
        if result.isolation_mode == "oci_container":
            eid = getattr(result, "execution_id", None)
            if not eid or eid in ids or not re.fullmatch(r"[0-9a-f]{64}", getattr(result, "request_digest", "") or ""):
                raise ValueError("programming_execution_contract_invalid")
            ids.add(eid)


_ANSWER_FENCE = re.compile(
    r"^([ \t]*```(?:python|py|cpp|c\+\+|c)[^\S\n]*\r?\n.*?^[ \t]*```[^\S\n]*$)",
    re.I | re.M | re.S,
)


_MARKDOWN_FENCE = re.compile(r"^[ \t]*(`{3,}|~{3,})[^\n]*\n.*?(?:^[ \t]*\1[^\S\n]*$|\Z)", re.M | re.S)


def answer_code_block(answer):
    """An explicitly labelled, unambiguous reference block, including its language."""
    blocks = _ANSWER_FENCE.findall(answer or "")
    return blocks[0] if len(blocks) == 1 and (answer or "").count("```") == 2 else None


def reference_materials_digest(stem, answer):
    from backend.services.question_structure import scoring_stem
    return digest([scoring_stem(stem or ""), scoring_stem(answer or "")])


def reference_material(problem, *, include_generated=False, teacher_only=False):
    presentation = (problem._math_rubric_source or {}).get("presentation") or {}
    generated = presentation.get("ai_completion_provenance") or {}
    answer = (problem.reference_answer or "").strip()
    if "programming_reference_binding" in presentation:
        binding = presentation["programming_reference_binding"] or {}
        if binding.get("materials_sha256") != reference_materials_digest(problem.stem, problem.reference_answer):
            return None
        field = binding.get("field")
        if field in (binding.get("stale_fields") or ()) or teacher_only and (
            binding.get("source_kind") == "ai_generated" or field == "generated_code" or field in generated
        ):
            return None
        material = {
            "solution_code": problem.solution_code, "reference_answer": answer_code_block(answer),
            "generated_code": binding.get("generated_code"),
        }.get(field)
        if material and source_hash(material) == binding.get("sha256"):
            return material
        return None
    # Legacy grading accepts only independently supplied code. Initial material
    # generation may execute a generated solution to derive new expectations.
    if problem.solution_code and "solution_code" not in generated:
        return problem.solution_code
    if "reference_answer" not in generated and (block := answer_code_block(answer)):
        return block
    if "reference_answer" not in generated and answer.lower().startswith((
        "```python\n", "```py\n", "```cpp\n", "```c++\n", "```c\n",
    )):
        return answer
    return problem.solution_code if include_generated and not teacher_only else None


def _reference(problem, *, include_generated=False, teacher_only=False):
    material = reference_material(problem, include_generated=include_generated, teacher_only=teacher_only)
    return _source(material) if material else None


def current_reference_texts(source):
    """Project the version's materials for a model without disclosing retired code."""
    texts = {field: source.get(field) for field in ("solution_code", "reference_answer")}
    if "programming_reference_binding" not in source:
        return texts
    binding = source.get("programming_reference_binding") or {}
    if binding.get("materials_sha256") != reference_materials_digest(source.get("stem"), source.get("reference_answer")):
        binding = {}
    if binding.get("field") != "solution_code":
        texts["solution_code"] = None
    if binding.get("field") != "reference_answer":
        texts["reference_answer"] = _MARKDOWN_FENCE.sub("", texts["reference_answer"] or "").strip()
    if binding.get("field") == "generated_code":
        code = binding.get("generated_code")
        if code and source_hash(code) == binding.get("sha256"):
            texts["solution_code"] = code
    elif binding.get("field") in texts:
        field = binding["field"]
        material = answer_code_block(texts[field]) if field == "reference_answer" else texts[field]
        if not material or source_hash(material) != binding.get("sha256"):
            texts[field] = None
    return texts


def _reference_language(problem, source):
    material = reference_material(problem, include_generated=True)
    first = (material or "").lstrip().splitlines()[0].strip().lower()
    fenced = {"```c": "c", "```cpp": "cpp", "```c++": "cpp", "```python": "python", "```py": "python"}
    if first in fenced:
        return fenced[first]
    if not has_native_main(source):
        return "python"
    try:
        ast.parse(source)
    except (SyntaxError, ValueError, RecursionError):
        if re.search(r"c\+\+", problem.stem, re.I):
            return "cpp"
        if re.search(r"(?<![A-Za-z])C(?:11|17|语言|单文件|\b)", problem.stem, re.I):
            return "c"
        raise ValueError("programming_case_configuration_invalid") from None
    return "python"


def _reference_execution_identity(problem):
    runtime = runtime_identity()
    presentation = (problem._math_rubric_source or {}).get("presentation") or {}
    if "programming_reference_binding" in presentation:
        runtime["reference_binding"] = digest(presentation["programming_reference_binding"])
    try:
        source = _reference(problem)
        provenance = ((problem._math_rubric_source or {}).get("presentation") or {}).get("ai_completion_provenance") or {}
        if source and problem.solution_code and "solution_code" in provenance:
            # Old preparations may have validated this source in the excluded AI language.
            runtime["reference_language_selection_version"] = 1
        if source and not has_function_only_contract(problem.stem, problem.test_cases):
            # Prior validations may have run a rewritten numeric stdin payload.
            runtime["reference_stdin_binding_version"] = 2
        copied = python_execution_source(source) if source else source
        if copied != source:
            runtime["execution_source_sha256"] = source_hash(copied)
    except ValueError:
        # Keep unverified material out of a prior successful preparation.
        # The regular preparation path reports the specific conflict.
        runtime["reference_execution_unavailable"] = True
    return runtime


def _question_key(state, problem, *, runtime=None):
    from backend.services.programming_rubric import frozen_programming_steps
    from backend.services.rubric_drafts import saved_draft
    cp = state.checkpoints
    question = cp.questions.get(problem.q_id) if cp else None
    draft = saved_draft(problem)
    policy = draft.programming_scoring if draft else None
    return digest({
        **({"programming_scoring": policy.model_dump()} if policy is not None else {}),
        **({"generated_input_domain_version": 1} if not problem.test_cases or any(c.source == "llm_generated" for c in problem.test_cases) else {}),
        **({"test_suite_input_identity_version": 1} if frozen_programming_steps(problem) else {}),
        "engine": VERSION, "owner": state.owner, "assignment": state.assignment,
        "question": question.id if question else problem.q_id, "q_id": problem.q_id,
        "version": question.version if question else None, "stem": problem.stem,
        "rubric": problem.criterion, "max_score": problem.max_score, "reference": problem.reference_answer,
        "solution": problem.solution_code, "generated_reference_fields": sorted(
            ((problem._math_rubric_source or {}).get("presentation") or {}).get("ai_completion_provenance") or {}),
        "cases": [case.model_dump(mode="json") for case in problem.test_cases or ()],
        "config": cp.manifest.get("programming_preparation_config", cp.manifest.get("provider_configuration_fingerprint")) if cp else None,
        "runtime": _reference_execution_identity(problem) if runtime is None else runtime})


async def _notify(reporter, step):
    if reporter:
        from backend.services.math_grading_context import report_math_progress
        await report_math_progress(reporter._emit_message, step)


def _domain_review(state, plan_key):
    if plan_key not in state.domain_reviews:
        record = state.read(digest(["input_domain_audit_v1", plan_key]), AUXILIARY)
        state.domain_reviews[plan_key] = record.get("summary") if record else None
    return state.domain_reviews[plan_key]


def prepared_case_positions(prepared, domain_review=None, *, frozen_question=None):
    """Use the original question's numbering, including on receipts created before it was persisted."""
    cases = prepared["cases"]
    positions = prepared.get("source_positions")
    if positions is None:
        audit = domain_review or {}
        source = frozen_question or {}
        originals = source.get("test_cases") or []
        if len(originals) > len(cases) + len(audit.get("excluded") or []):
            from backend.services.programming_test_contract import adapt_programming_cases
            # The former deduplicator retained the first equivalent case of the winning
            # source (teacher takes precedence). Match the full prepared case, before binding.
            by_case = defaultdict(deque)
            for number, case in enumerate(adapt_programming_cases(source["stem"], originals), 1):
                by_case[case.model_dump_json()].append(number)
            positions = []
            for row in cases:
                matches = by_case[TestCase.model_validate(row).model_dump_json()]
                if not matches:
                    raise ValueError("programming_case_position_invalid")
                positions.append(matches.popleft())
        else:
            positions = audit.get("positions", list(range(1, len(cases) + 1)))
    if (not isinstance(positions, list) or len(positions) != len(cases)
            or any(type(n) is not int or not 1 <= n <= 50 for n in positions)
            or len(set(positions)) != len(positions)):
        raise ValueError("programming_case_position_invalid")
    return positions


async def _checked_case_inputs(state, plan_key, problem, originals, cases, source_positions, provider=None, reporter=None):
    from backend.services.programming_input_domain import input_domain
    from backend.services.programming_rubric import frozen_programming_steps
    domains = ["teacher" if problem.test_cases and c.source == "teacher" else input_domain(problem, c)
               for c in cases]
    presentation = (problem._math_rubric_source or {}).get("presentation") or {}
    generated = (presentation.get("ai_completion_provenance") or {}).get("test_cases") or {}
    # An edited question may legitimately have no saved suite. Its current
    # reference supplies outputs, but proposed inputs still need domain review.
    current_reference_inputs = (not problem.test_cases and presentation.get("programming_reference_binding")
                                and all(isinstance(row, ReferenceInputCase) for row in originals))
    approved = generated.get("input_review_fingerprint")
    if ("unknown" in domains and generated.get("source_kind") == "ai_generated"
            and approved and approved == input_review_fingerprint(problem, cases)):
        # Reuse the exact prepared suite and rules. A current deterministic
        # rejection still takes precedence over a stored semantic decision.
        domains = ["allowed" if domain == "unknown" else domain for domain in domains]
    elif ("unknown" in domains and provider is not None
          and (current_reference_inputs or frozen_programming_steps(problem)
               or generated.get("source_kind") == "ai_generated")):
        from backend.services.programming_input_review import review_input_domains
        from backend.progress.grading_activity import observe_auxiliary_request
        state.store(STARTED, plan_key, {"q_id": problem.q_id})
        async with observe_auxiliary_request(reporter, provider):
            domains = await review_input_domains(problem, cases, domains, provider, reporter=reporter)
    candidates, kept, positions = [], [], []
    for position, original, case, status in zip(source_positions, originals, cases, domains, strict=True):
        if status != "teacher":
            candidates.append({"position": position, "domain": status,
                               "original": original.model_dump(mode="json", exclude_unset=True)})
        if status in {"allowed", "teacher"}:
            kept.append(case)
            positions.append(position)
    excluded = [item for item in candidates if item["domain"] != "allowed"]
    if excluded or _domain_review(state, plan_key):
        has_teacher = len(candidates) < len(cases)
        withheld = bool(excluded) and not has_teacher
        summary = {"ai_count": len(candidates), "withheld": withheld, "positions": positions,
                   "excluded": [{"position": i["position"], "domain": i["domain"]} for i in excluded]}
        # Keep raw input-only drafts (without the reference comparison placeholder)
        # and any originally supplied expectation, once for the entire question.
        body = {"q_id": problem.q_id, "summary": summary, "ai_candidates": candidates, "status": "done"}
        if len(json.dumps(body, ensure_ascii=False, allow_nan=False).encode()) > 512 * 1024:
            raise ValueError("programming_cases_unavailable")
        state.store(AUXILIARY, digest(["input_domain_audit_v1", plan_key]), body)
        state.domain_reviews[plan_key] = summary if excluded else None
        if withheld:
            raise ValueError("programming_input_domain_unverified")
    return kept, positions


async def _prepare(state, problem, provider, generate, execute, reporter):
    from backend.services.programming_test_contract import ProgrammingCaseError, adapt_programming_cases, bind_stdin_cases, required_function_name
    from backend.skills.programming import _error_kind, _scan_complexity_keywords
    runtime = _reference_execution_identity(problem)
    key = _question_key(state, problem, runtime=runtime)
    async with state.lock(key):
        if key in state.failures:
            return key, [], state.failures[key]
        saved = state.read(key, PREPARED)
        if saved:
            if (saved.get("q_id") != problem.q_id or saved.get("suite_hash") != digest(saved["cases"])
                    or not 1 <= len(saved["cases"]) <= 50):
                raise CheckpointWriteError("programming_suite_identity_invalid")
            return key, [TestCase.model_validate(row) for row in saved["cases"]], ""
        if state.question_basis_frozen and not problem.test_cases:
            # A grading worker has no authority to construct a replacement suite.
            from backend.services.rubric_drafts import saved_draft
            draft = saved_draft(problem)
            if draft and draft.programming_scoring and draft.programming_scoring.test_points == 0:
                return key, [], "programming_code_only"
            return key, [], "programming_no_cases"
        # A language fix invalidates successful evidence, not an uncertain paid submission.
        legacy_key = (_question_key(state, problem, runtime={k: v for k, v in runtime.items()
                      if k != "reference_language_selection_version"})
                      if "reference_language_selection_version" in runtime else key)
        if state.read(key, STARTED) or state.read(legacy_key, STARTED):
            return key, [], "programming_preparation_interrupted"
        cases = problem.test_cases
        if not cases:
            from backend.services.programming_rubric import frozen_programming_steps
            if frozen_programming_steps(problem):
                # New test-weighted rubrics require their prepared, executed
                # suite; never fall back to legacy model-predicted outputs.
                return key, [], "programming_cases_unavailable"
            if _scan_complexity_keywords(problem.stem):
                return key, [], "programming_mode_unsupported"
            state.store(STARTED, key, {"q_id": problem.q_id})
            await _notify(reporter, "prepare_programming_test_cases")
            from backend.progress.grading_activity import observe_auxiliary_request
            primary = state.provider or provider
            async with observe_auxiliary_request(reporter, primary):
                cases, error = await generate(primary, problem, function_name=required_function_name(problem.stem))
            if error or not cases:
                state.failures[key] = error or "programming_no_cases"
                return key, [], state.failures[key]
        try:
            originals = cases
            derive_expectations = not problem.test_cases and any(isinstance(case, ReferenceInputCase) for case in cases)
            reference = _reference(problem)
            if derive_expectations:
                if not reference or not all(isinstance(case, ReferenceInputCase) for case in cases):
                    raise ValueError("programming_cases_unavailable")
                cases = [case.comparison_probe() for case in cases]
            cases = adapt_programming_cases(problem.stem, cases)
            if not cases or len(cases) > 50 or any(not c.sandbox_feasible for c in cases):
                raise ValueError("programming_cases_unavailable")
            from backend.services.programming_rubric import distinct_scoring_cases
            originals, cases, positions = distinct_scoring_cases(problem, originals, cases)
            if state.question_basis_frozen:
                from backend.services.programming_input_domain import input_domain
                if any(case.source == "llm_generated" and input_domain(problem, case) == "outside" for case in cases):
                    # Report inconsistent prepared material as a question
                    # problem instead of silently changing the suite.
                    raise ValueError("programming_input_domain_unverified")
            else:
                try:
                    cases, positions = await _checked_case_inputs(state, key, problem, originals, cases, positions,
                                                                 state.provider or provider, reporter)
                except (PermanentLLMError, TransientLLMError, StructuredOutputInvalidError, StructuredOutputBoundsError) as exc:
                    state.failures[key] = _error_kind(exc)
                    return key, [], state.failures[key]
            data = [c.model_dump(mode="json") for c in cases]
            if len(json.dumps(data, ensure_ascii=False, allow_nan=False).encode()) > 256 * 1024:
                raise ValueError("programming_cases_unavailable")
            if reference:
                from backend.services.programming_test_contract import bind_programming_cases
                language = _reference_language(problem, reference)
                if language != "python" and not native_standard_supported(problem.stem + "\n" + problem.criterion, language, reference=True):
                    raise ValueError("native_standard_unsupported")
                executable = python_execution_source(reference) if language == "python" else reference
                ref_cases = (bind_programming_cases(problem.stem, cases, executable) if language == "python"
                             else bind_stdin_cases(problem.stem, cases))
                await _notify(reporter, "validate_programming_reference")
                report = await execute(executable, ref_cases, language=language, per_case_timeout=5.0)
                _validate_report(report, ref_cases)
                if derive_expectations:
                    cases = adapt_programming_cases(problem.stem, expectations_from_reference(cases, ref_cases, report))
                    data = [case.model_dump(mode="json") for case in cases]
                    if len(json.dumps(data, ensure_ascii=False, allow_nan=False).encode()) > 256 * 1024:
                        raise ValueError("programming_cases_unavailable")
                elif report.passed_count != len(cases):
                    raise ValueError("programming_reference_conflict")
        except ProgrammingCaseError as exc:
            state.failures[key] = ("programming_conflicting_expectations" if exc.issue == "conflicting_expectations"
                                   else "programming_case_configuration_invalid")
            return key, [], state.failures[key]
        except ValueError as exc:
            state.failures[key] = str(exc) if str(exc) in {
                "programming_conflicting_expectations", "programming_reference_conflict",
                "programming_cases_unavailable", "programming_input_domain_unverified", "programming_execution_contract_invalid", "native_standard_unsupported", "programming_return_value_unavailable",
            } else "programming_case_configuration_invalid"
            return key, [], state.failures[key]
        except (IsolatedRunnerUnavailable, HostCodeExecutionDisabled, TimeoutError) as exc:
            state.failures[key] = exc.reason if isinstance(exc, NativeBuildUnavailable) else "programming_execution_unavailable"
            return key, [], state.failures[key]
        state.store(PREPARED, key, {"q_id": problem.q_id, "cases": data, "suite_hash": digest(data), "source_positions": positions,
                                    "reference_checked": bool(reference), "reference_derived_expectations": derive_expectations})
        return key, cases, ""


def has_native_main(code):
    # Ignore comments, literals and prototypes when identifying an entry.
    tokens = re.sub(r"""//[^\n]*|/\*.*?\*/|"(?:\\.|[^"\\])*"|'(?:\\.|[^'\\])*'""", " ", code, flags=re.S)
    # A call to main inside a helper, or a prototype followed by a helper
    # definition, does not establish an entry. The isolated linker is final.
    depth = 0
    candidate = False
    for match in re.finditer(r"[{};]|\bmain\s*\(", tokens):
        token = match[0]
        if token == "{":
            if depth == 0 and candidate:
                return True
            depth += 1
        elif token == "}":
            depth = max(0, depth - 1)
        elif depth == 0:
            candidate = token != ";"
    return False


async def prepare_pending(state, problems, students, selection, reporter):
    """Prepare before expert fan-out, only for questions with work to grade."""
    if state.provider is None:
        return
    from backend.skills.programming import _generate_test_cases, _detect_language, run_sandbox
    pending = set()
    for student in students.values():
        sid = student.get("stu_id")
        for answer in student.get("stu_ans", ()):
            qid = answer.get("q_id")
            if not sid or qid not in problems or (selection is not None and qid not in selection.get(sid, ())):
                continue
            content = answer.get("content") or ""
            flags = answer.get("flag") or ()
            if not content.strip() or "recognition_manual_pending" in flags or C_FAMILY_FLAG in flags:
                continue
            if any(f in NATIVE_LANGUAGES for f in flags):
                question = problems[qid]
                material = (str(question.get("stem") or "") + "\n" + str(question.get("criterion") or "")
                            if isinstance(question, dict) else question.stem + "\n" + question.criterion)
                eligible = has_native_main(content) and all(
                    native_standard_supported(material, NATIVE_LANGUAGES[f]) for f in flags if f in NATIVE_LANGUAGES
                )
            else:
                eligible = PYTHON_FLAG in flags or _detect_language(content) not in {"cpp", "java"}
            if eligible:
                pending.add(qid)
    for qid, raw in problems.items():
        if qid not in pending or not is_programming_question_type(raw.get("type") if isinstance(raw, dict) else raw.type):
            continue
        try:
            problem = ProblemInfo.model_validate(raw)
        except ValidationError:
            continue  # The grading adapter already projects invalid question inputs as unscored.
        if isinstance(raw, dict):
            problem._math_rubric_source = raw.get("_math_rubric_source") or {}
        await _prepare(state, problem, state.provider, _generate_test_cases, run_sandbox, reporter)


def _report_from_rows(rows):
    total = len(rows)
    passed = sum(r.passed for r in rows)
    return ExecutionReport(passed_count=passed, total_count=total, pass_rate=passed / total,
                           results=rows, summary=f"Passed {passed}/{total} tests")


def _persisted_row(row):
    return {k: v for k, v in asdict(row).items() if k != "test"}


async def _execute_remaining(state, key, identity, code, cases, execute):
    """Resume only verified cases of this exact submission. Incomplete suites never vote."""
    rows = {}
    partial = state.read(key, PARTIAL)
    if partial:
        if partial.get("identity") != identity:
            raise CheckpointWriteError("programming_partial_identity_invalid")
        for item in partial["rows"]:
            index = item["case_index"]
            if type(index) is not int or not 0 <= index < len(cases) or index in rows:
                raise CheckpointWriteError("programming_partial_identity_invalid")
            rows[index] = TestResult(test=cases[index], **item)
    missing = [i for i in range(len(cases)) if i not in rows]
    if not missing:
        # Cancellation can arrive after the final compared case but before the
        # aggregate is returned. Revalidate every row without dispatching an empty suite.
        report = _report_from_rows([rows[i] for i in range(len(cases))])
        _validate_report(report, cases)
        return report
    subset = [cases[i] for i in missing]

    def restore_index(row, local):
        original = missing[local]
        return replace(row, case_index=original, case_id=getattr(cases[original], "case_id", None) or f"case-{original + 1}")

    async def completed(row):
        local = row.case_index
        if type(local) is not int or not 0 <= local < len(subset) or missing[local] in rows:
            raise ValueError("programming_execution_contract_invalid")
        if row.case_id != (getattr(subset[local], "case_id", None) or f"case-{local + 1}"):
            raise ValueError("programming_execution_contract_invalid")
        # Validate the callback before saving any partial evidence. Full reports
        # also verify unique execution IDs across cases upon assembly.
        local_row = replace(row, case_index=0)
        _validate_report(_report_from_rows([local_row]), [subset[local]])
        rows[missing[local]] = restore_index(row, local)

    options = {"language": identity.get("language", "python"), "per_case_timeout": 5.0}
    if getattr(execute, "supports_case_checkpoints", False) is True:
        options["on_case_complete"] = completed
    try:
        result = await execute(code, subset, **options)
        _validate_report(result, subset)
    except (IsolatedRunnerUnavailable, HostCodeExecutionDisabled, FunctionReturnUnavailable, TimeoutError, asyncio.CancelledError):
        if len(cases) - len(missing) < len(rows):
            state.store(PARTIAL, key, {"identity": identity,
                                      "rows": [_persisted_row(rows[i]) for i in sorted(rows)]})
        raise
    if not partial:
        return result
    for local, row in enumerate(result.results):
        rows[missing[local]] = restore_index(row, local)
    report = _report_from_rows([rows[i] for i in range(len(cases))])
    _validate_report(report, cases)
    return report


async def evidence_for_answer(*, problem: ProblemInfo, answer: StudentAnswerInfo, student_id: str,
                              task_id, provider, reporter, generate, execute, saved_only=False) -> ProgrammingEvidence:
    from backend.services.programming_test_contract import bind_programming_cases, bind_stdin_cases
    from backend.skills.programming import _detect_language
    state = _current.get() or ProgrammingRun(provider)
    try:
        code = answer.content
        if SOURCE_LANGUAGE_FLAGS.isdisjoint(answer.flag):
            code = _source(code, question_number=problem.number)
    except ValueError:
        return ProgrammingEvidence("unavailable", answer.content, [], reason="programming_mapping_invalid")
    if "recognition_manual_pending" in answer.flag:
        return ProgrammingEvidence("unavailable", code, [], reason="programming_mapping_invalid")
    if len(code.encode()) > 64 * 1024:
        return ProgrammingEvidence("unavailable", code, [], reason="programming_source_too_large")
    if not code.strip():
        return ProgrammingEvidence("no_submission", code, [])
    native = [NATIVE_LANGUAGES[flag] for flag in answer.flag if flag in NATIVE_LANGUAGES]
    if native and (len(native) != 1 or PYTHON_FLAG in answer.flag or C_FAMILY_FLAG in answer.flag):
        return ProgrammingEvidence("unavailable", code, [], reason="programming_mapping_invalid")
    if native and not native_standard_supported(problem.stem + "\n" + problem.criterion, native[0]):
        return ProgrammingEvidence("unavailable", code, [], reason="native_standard_unsupported")
    if native and not has_native_main(code):
        return ProgrammingEvidence("unavailable", code, [], reason="native_main_required")
    if C_FAMILY_FLAG in answer.flag:
        return ProgrammingEvidence("unsupported", code, [], reason="programming_language_unsupported")
    if not native and PYTHON_FLAG not in answer.flag and _detect_language(code) in {"cpp", "java"}:
        try:
            ast.parse(code)  # A Python string or comment may contain a C/Java example.
        except (ValueError, SyntaxError, RecursionError):
            return ProgrammingEvidence("unsupported", code, [], reason="programming_language_unsupported")
    try:
        executable = code if native else python_execution_source(code)
    except PythonSourceEncodingError:
        return ProgrammingEvidence("unavailable", code, [], reason="programming_source_encoding_unavailable")
    if saved_only and not state.read(_question_key(state, problem), PREPARED):
        return ProgrammingEvidence("unavailable", code, [])
    plan_key, cases, reason = await _prepare(state, problem, provider, generate, execute, reporter)
    domain_review = _domain_review(state, plan_key)
    if reason == "programming_code_only":
        return ProgrammingEvidence("code_only", code, [], reason=reason)
    if reason:
        return ProgrammingEvidence("unsupported" if reason == "programming_mode_unsupported" else "unavailable",
                                   code, [], reason=reason, domain_review=domain_review)
    positions = prepared_case_positions(state.read(plan_key, PREPARED), domain_review,
                                        frozen_question={"stem": problem.stem, "test_cases": problem.test_cases})
    prepared_cases_sha = digest([c.model_dump(mode="json") for c in cases])
    case_ids = [digest([plan_key, index, c.model_dump(mode="json")]) for index, c in enumerate(cases)]
    try:
        hints = {f.removeprefix("programming_source_entry:") for f in answer.flag
                 if f.startswith("programming_source_entry:")}
        if len(hints) > 1:
            raise ValueError("programming_mapping_invalid")
        if native:
            if hints or any(case.io_mode != "stdin" for case in cases):
                return ProgrammingEvidence("unavailable", code, [], reason="native_main_required")
            cases = bind_stdin_cases(problem.stem, cases)
        elif hints:
            cases = bind_programming_cases(problem.stem, cases, executable, entry_hint=hints.pop())
        else:
            cases = bind_programming_cases(problem.stem, cases, executable, validated_reference=_reference(problem))
    except ValueError:
        return ProgrammingEvidence("unavailable", code, [], reason="programming_mapping_invalid")
    cp = state.checkpoints
    identity = {"plan": plan_key, "assignment": state.assignment or task_id, "student": student_id,
                "revision": cp.revisions[student_id] if cp else None, "source_sha256": source_hash(code),
                "q_id": problem.q_id, "cases_sha256": digest([c.model_dump(mode="json") for c in cases]),
                "runtime": runtime_identity()}
    if native:
        identity["language"] = native[0]
    if executable != code:
        identity["execution_source_sha256"] = source_hash(executable)
    key = digest(identity)
    async with state.lock(key):
        if key in state.failures:
            return ProgrammingEvidence("unavailable", code, cases, reason=state.failures[key])
        saved = state.read(key, COMPLETED)
        if saved:
            if saved.get("identity") != identity or len(saved["rows"]) != len(cases):
                raise CheckpointWriteError("programming_evidence_identity_invalid")
            rows = [TestResult(test=c, **r) for c, r in zip(cases, saved["rows"], strict=True)]
            report = ExecutionReport(results=rows, **saved["summary"])
        elif saved_only:
            return ProgrammingEvidence("unavailable", code, cases)
        else:
            await _notify(reporter, "run_programming_test_cases")
            try:
                report = await _execute_remaining(state, key, identity, executable, cases, execute)
            except (IsolatedRunnerUnavailable, HostCodeExecutionDisabled, TimeoutError, ValueError) as exc:
                if isinstance(exc, ValueError) and str(exc) == "programming_return_value_unavailable":
                    state.failures[key] = str(exc)
                elif isinstance(exc, NativeBuildUnavailable):
                    state.failures[key] = exc.reason
                else:
                    state.failures[key] = "native_runner_unavailable" if native else "programming_execution_unavailable"
                return ProgrammingEvidence("unavailable", code, cases, reason=state.failures[key])
            saved = {"identity": identity,
                "rows": [_persisted_row(row) for row in report.results],
                "summary": {k: getattr(report, k) for k in ("passed_count", "total_count", "pass_rate", "summary")},
                "case_ids": case_ids}
            if identity["cases_sha256"] != prepared_cases_sha:
                saved["bound_cases"] = [case.model_dump(mode="json") for case in cases]
            saved["evidence_id"] = digest([state.run_id, identity, saved["rows"]])
            state.store(COMPLETED, key, saved)
        _validate_report(report, cases)
        if saved["case_ids"] != case_ids:
            raise CheckpointWriteError("programming_case_identity_invalid")
        return ProgrammingEvidence("executed", code, cases, report, evidence_id=saved["evidence_id"],
                                   case_ids=tuple(case_ids), source_language=identity.get("language", "python"),
                                   domain_review=domain_review, source_positions=tuple(positions))
