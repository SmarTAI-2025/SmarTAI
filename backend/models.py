"""
SmarTAI unified data models.
Extends the original Correction/StepScore with multi-expert support and progress tracking.
"""
from __future__ import annotations

import time
import math
from typing import Annotated, List, Optional, Literal, Dict, Any
from pydantic import BaseModel, BeforeValidator, ConfigDict, Field, PrivateAttr, field_validator, model_serializer, model_validator

from backend.domain.confidence_policy import confidence_value
from backend.domain.code_output import CodeOutputQuestion
from backend.domain.question_types import normalize_question_type
from backend.services.question_structure import (
    MajorQuestionStructureV1,
    RubricPointSummaryV1,
)


# ─── Grading result models ────────────────────────────────────────────────────

def _optional_confidence(value: Any) -> float | None:
    if isinstance(value, bool):
        return None
    try:
        confidence = float(value)
    except (TypeError, ValueError):
        return None
    return confidence if math.isfinite(confidence) and 0 <= confidence <= 1 else None


GradingConfidence = Annotated[Annotated[float, Field(ge=0, le=1, allow_inf_nan=False)] | None,
    BeforeValidator(_optional_confidence), Field(description=(
        "Confidence in this grading judgment, from 0 to 1. Return your assessed confidence; "
        "use null only when unavailable. Zero means explicitly no confidence, not a missing value."
    ))]

GRADING_CONFIDENCE_INSTRUCTION = (
    "\n\nFor each grading assessment, always include confidence as a JSON number from 0 to 1 "
    "(for example 0.83), not a percentage, string, boolean or omitted field. Assess confidence "
    "in the correctness of your grading from the rubric, readable evidence and unresolved ambiguity; "
    "it is not the student's fraction of points earned. A confidently incorrect answer can have "
    "high grading confidence. Use 0 only if you genuinely have no confidence, never as a missing-value "
    "placeholder. If you cannot assess confidence, explicitly return null. Do not inflate confidence."
)


def _require_grading_confidence(schema):
    schema["required"] = list(dict.fromkeys([*schema.get("required", []), "confidence"]))
    schema["properties"]["confidence"].pop("default", None)


class GradingModelOutput(BaseModel):
    """Require confidence in the requested wire schema, retaining useful imperfect replies.

    Missing/invalid confidence parses as unknown rather than discarding a valid
    score or purchasing another grading call solely to populate this metadata.
    """
    model_config = ConfigDict(json_schema_extra=_require_grading_confidence)
    confidence: GradingConfidence = None

# Like grading, recognition receives an item-specific model assessment.
# Old artifacts and unavailable/invalid assessments remain unknown.
RecognitionConfidence = Annotated[float | None, BeforeValidator(confidence_value)]

class ScoreDeduction(BaseModel):
    desc: str
    points: float = Field(gt=0, allow_inf_nan=False)


class ScoreAward(BaseModel):
    item_id: str
    desc: str
    points: float = Field(ge=0, allow_inf_nan=False)
    is_correct: bool


class StepScore(BaseModel):
    part_id: str | None = Field(default=None, exclude_if=lambda v: v is None)
    item_id: str | None = Field(default=None, exclude_if=lambda v: v is None)
    step_no: int
    desc: str
    is_correct: bool
    score: float = Field(ge=0, allow_inf_nan=False)
    # Display details within a mixed net subtotal, never additional score leaves.
    awards: list[ScoreAward] | None = Field(default=None, exclude_if=lambda v: v is None)
    # None is an awarded step; [] is a deduction subtotal with no charged errors.
    deductions: list[ScoreDeduction] | None = Field(default=None, exclude_if=lambda v: v is None)
    deduction_base: float | None = Field(default=None, ge=0, allow_inf_nan=False, exclude_if=lambda v: v is None,
        description="Server-computed balance before deductions, used only to reconcile displayed rounding.")
    rounding_adjustment: float | None = Field(default=None, allow_inf_nan=False, exclude_if=lambda v: v is None,
        description="Cumulative display rounding minus the exact ledger amount; never an award or deduction.")
    is_alternative: bool = Field(default=False, exclude_if=lambda v: not v)


class ProgrammingTestCounts(BaseModel):
    passed: int = Field(default=0, ge=0)
    total: int = Field(default=0, ge=0)


class ProgrammingEvidence(BaseModel):
    """Public scoring facts. Full source and case output stay in the run evidence."""
    contract: Literal["smartai.programming_evidence"] = "smartai.programming_evidence"
    schema_version: Literal[1] = 1
    evidence_id: str = ""
    score_status: Literal["final", "provisional", "unavailable"]
    execution_status: Literal["executed", "not_requested", "not_executed", "unsupported"]
    mapping_status: Literal["valid", "ambiguous", "missing", "conflict", "unknown"] = "unknown"
    isolation_mode: str | None = None
    teacher_tests: ProgrammingTestCounts = Field(default_factory=ProgrammingTestCounts)
    generated_tests: ProgrammingTestCounts = Field(default_factory=ProgrammingTestCounts)
    failure_counts: dict[str, int] = Field(default_factory=dict)
    primary_reason: str
    partial_check: dict[str, Any] | None = Field(default=None, exclude_if=lambda value: value is None)
    # Keep score concerns separate from the observed reason a test failed.
    score_review_reason: Literal["programming_teacher_tests_passed_deduction", "programming_teacher_tests_failed_full_credit"] | None = Field(default=None, exclude_if=lambda value: value is None)
    requires_human_review: bool
    safe_summary: str
    boundary_note: str | None = Field(default=None, exclude_if=lambda value: value is None)


class ExpertResult(BaseModel):
    """Result from a single expert (provider) grading a question."""
    provider: str = Field(description="Provider identifier, e.g. 'openai:gpt-4o', 'gemini:gemini-2.5-pro'")
    provider_id: Optional[str] = Field(default=None, description="Stable selected configuration ID; distinct from the model display name")
    score: float = Field(ge=0, allow_inf_nan=False)
    max_score: float = Field(default=10.0, gt=0, allow_inf_nan=False)
    confidence: GradingConfidence = None
    comment: str
    steps: List[StepScore] = []
    hits: Optional[List[str]] = None
    logs: Optional[str] = None
    programming_evidence: ProgrammingEvidence | None = Field(default=None, exclude_if=lambda value: value is None)
    raw_output: Optional[str] = Field(None, description="Raw LLM output for traceability")
    knowledge_citations: List[Dict[str, Any]] = Field(default_factory=list, max_length=10,
        description="System-supplied retrieved references, not verified support for a model claim")
    duration_ms: Optional[float] = Field(None, description="Wall-clock time for this expert's grading")
    error_kind: Optional[str] = Field(
        None,
        description="When the skill failed (independent of confidence), why: "
                    "'quota_exhausted' | 'transient_llm' | 'parse_failed' | 'general'. "
                    "Used by multi_expert/grading_agent to pick a friendly comment.",
    )
    provider_failure: ProviderFailure | None = Field(default=None, exclude_if=lambda value: value is None)


class Correction(BaseModel):
    """Grading result for a single question."""
    q_id: str
    type: str
    score: float = Field(ge=0, allow_inf_nan=False)
    max_score: float = Field(gt=0, allow_inf_nan=False)
    confidence: GradingConfidence = None
    comment: str
    steps: List[StepScore]
    hits: Optional[List[str]] = None
    logs: Optional[str] = None
    # Multi-expert traceability
    expert_results: List[ExpertResult] = Field(default_factory=list, description="Individual expert results (empty for single-expert)")
    synthesis_method: Optional[str] = Field(None, description="'single' | 'multi_sample' | 'weighted_average' | 'judge_agent' | 'degraded_to_single' | 'all_failed' | 'quota_exhausted'")

    # ─── Advisory expert disagreement (Indecisiveness Score) ─────────────────
    is_score: Optional[float] = Field(
        None,
        description="Indecisiveness Score: std-of-scores / max_score across experts/samples. "
                    "None when only one sample was available (cannot estimate variance).",
    )
    requires_human_review: bool = Field(
        False,
        description="True when population standard deviation / max_score > 0.15. "
                    "The synthesized score is still set so the pipeline does not block; "
                    "the frontend should surface this flag for teacher attention.",
    )
    review_reasons: List[str] = Field(
        default_factory=list,
        description="Why review was flagged: e.g. 'high_indecisiveness'. "
                    "Stable string IDs so the frontend can localize without parsing.",
    )
    # Presentation/audit overlay only. Durable teacher reviews continue to live
    # in the normalized teacher_review table; these fields let grading DTOs be
    # rendered by the Figma result model without becoming a persistence source.
    teacher_score: Optional[float] = Field(None, ge=0)
    teacher_comment: str = Field("", max_length=4000)
    review_status: Literal["pending", "edited", "confirmed"] = "pending"
    reviewed_at: Optional[float] = None


# ─── Problem & student answer wire models ─────────────────────────────────────

PreparationSourceRole = Literal[
    "problem", "reference_answer", "rubric", "programming_tests",
]
ProblemStructureMode = Literal["organized", "extract_from_source"]


def is_programming_question_type(value: Any) -> bool:
    """Recognize both legacy English and current Chinese programming labels."""
    normalized = "".join(
        character for character in str(value or "").strip().casefold()
        if character not in {" ", "_", "-"}
    )
    return normalized in {
        "编程题", "程序设计题", "programming", "program", "code", "coding",
        "programmingquestion", "codingquestion",
    }

class TestCase(BaseModel):
    """A single sandbox test case for programming problems.

    Replaces the dataclass previously defined in backend/tools/code_interpreter.py
    so the same shape is used by normalized assignment questions,
    ingest_agent parsing, ProblemInfo storage, and the sandbox executor.
    """
    # Tell pytest NOT to try to collect this as a test class — without this,
    # the leading "Test" prefix triggers a PytestCollectionWarning.
    __test__ = False

    input: str = ""
    expected_output: str = ""
    description: str = ""
    title: str = ""
    visibility: Literal["example", "hidden"] = "example"
    purpose: Literal["normal", "boundary", "error", "performance", "other"] = "normal"
    io_mode: Literal["stdin", "function"] = "stdin"
    source: Literal["teacher", "llm_generated"] = "teacher"
    sandbox_feasible: bool = Field(
        default=True,
        description="LLM marks False when the test requires GUI / network / "
                    "large input / special env; teachers' uploads default True.",
    )
    # ─── LeetCode-style function-call mode (optional) ────────────────────────
    # Populated when the problem asks the student to *implement a function*
    # (e.g. "实现 fibonacci(n)"). Sandbox then injects student's code, parses
    # function_args from JSON on stdin, calls fn(*args), prints repr(result).
    # When `function_name` is set, `input` / `expected_output` are ignored;
    # `function_args` / `expected_return` drive the comparison instead.
    function_name: Optional[str] = Field(
        default=None,
        description="If set, run student code in function-call mode (LeetCode style).",
    )
    function_args: Optional[List[Any]] = Field(
        default=None,
        description="Positional arguments passed to function_name. JSON-serializable.",
    )
    function_kwargs: dict[str, Any] | None = Field(
        default=None, description="JSON keyword arguments passed to the function.",
    )
    comparison: Literal["default", "exact", "trimmed", "json", "tokens", "numeric"] = "default"
    abs_tol: float = Field(default=1e-9, ge=0, allow_inf_nan=False, strict=True)
    rel_tol: float = Field(default=0, ge=0, allow_inf_nan=False, strict=True)
    expected_return: Optional[str] = Field(
        default=None,
        description="repr() of expected return value; compared after ast.literal_eval normalization.",
    )


class ProblemInfo(BaseModel):
    # Internal provenance for the frozen rubric interpreter; absent from both
    # serialization and the public API/LLM schema.
    _math_rubric_source: dict[str, Any] = PrivateAttr(default_factory=dict)
    # Set by source extraction after validating the literal code and input.
    code_output: CodeOutputQuestion | None = Field(default=None, exclude_if=lambda value: value is None)
    q_id: str = Field(description="Unique question ID, starting from 'q1'")
    number: str = Field(description="Display question number, e.g. '1', '2.3', 'III.'")
    type: str = Field(default="", description="Grading meaning: 计算题/概念题/推理题/编程题/其他; reasoning includes proofs. Choice/blank/short answer are response forms, not types; empty if unknown")
    stem: str = Field(description="Complete question stem including all text, formulas, and code")
    criterion: str = Field(description="Grading rubric/criteria")
    recognition_confidence: RecognitionConfidence = Field(default=None, ge=0, le=1)
    max_score: float = Field(
        default=10.0,
        gt=0,
        allow_inf_nan=False,
        description=(
            "Authoritative maximum score frozen with the normalized question. "
            "Model output must never replace this value."
        ),
    )
    question_structure: Optional[MajorQuestionStructureV1] = Field(
        default=None,
        description=(
            "Versioned internal (a)/(b)/(1)/(2) metadata. The enclosing "
            "ProblemInfo remains the only scored question and q_id."
        ),
    )
    rubric_point_summary: Optional[RubricPointSummaryV1] = Field(
        default=None,
        description=(
            "Derived summary of explicit subpart point allocations; never a "
            "second source of scores."
        ),
    )
    review_status: Literal["needs_review", "edited", "confirmed"] = "needs_review"
    reference_answer: Optional[str] = Field(
        default=None,
        description="Teacher-supplied reference answer (calculation-style problems). "
                    "Mathematical grading considers the original work and rubric "
                    "and verifies supported individual relations when useful.",
    )
    solution_code: Optional[str] = None
    test_cases: Optional[List[TestCase]] = Field(
        default=None,
        description="Teacher-supplied sandbox test cases (programming problems). "
                    "If None, ProgrammingSkill will scan keywords + ask the LLM to "
                    "generate up to 8 cases with a sandbox_feasible flag.",
    )

    @field_validator("type", mode="before")
    @classmethod
    def _normalize_type(cls, value):
        return normalize_question_type(value)

    @field_validator("q_id", mode="before")
    @classmethod
    def _coerce_q_id(cls, v):
        # Some LLMs (notably Gemini Flash variants) emit q_id as a bare JSON
        # integer (e.g. `"q_id": 1`) despite the prompt asking for "q1".
        # Normalize so Pydantic doesn't reject an otherwise-correct response.
        if isinstance(v, bool):
            return v
        if isinstance(v, int):
            return f"q{v}"
        return v

    @field_validator("number", mode="before")
    @classmethod
    def _coerce_number(cls, v):
        if isinstance(v, bool):
            return v
        if isinstance(v, (int, float)):
            return str(v)
        return v


class ProblemSet(BaseModel):
    problems: List[ProblemInfo] = Field(description="List of parsed problems")


class QuestionScorePolicy(BaseModel):
    """Authenticated teacher policy for freezing per-question score scales."""

    model_config = ConfigDict(extra="forbid")

    mode: Literal["default_10", "uniform", "per_question"] = "default_10"
    uniform_max_score: Optional[float] = Field(
        default=None,
        gt=0,
        le=10_000,
        allow_inf_nan=False,
    )
    per_question_text: Optional[str] = Field(default=None, max_length=12_000)
    follow_through_strictness: int = Field(default=50, ge=0, le=100, strict=True)

    @model_validator(mode="after")
    def _validate_mode_fields(self):
        if self.mode == "uniform":
            if self.uniform_max_score is None:
                raise ValueError("uniform_max_score is required in uniform mode")
            if self.per_question_text not in (None, ""):
                raise ValueError("per_question_text is only valid in per_question mode")
        elif self.mode == "per_question":
            if not (self.per_question_text or "").strip():
                raise ValueError("per_question_text is required in per_question mode")
            if self.uniform_max_score is not None:
                raise ValueError("uniform_max_score is only valid in uniform mode")
        elif self.uniform_max_score is not None or self.per_question_text not in (None, ""):
            raise ValueError("default_10 mode does not accept score overrides")
        return self


class StudentAnswerInfo(BaseModel):
    q_id: str = Field(max_length=64)
    number: str = Field(max_length=64)
    type: str = Field(max_length=64)
    content: str = Field(
        max_length=500_000,
        description="Student's answer content; empty string if unanswered",
    )
    flag: List[Annotated[str, Field(max_length=256)]] = Field(
        default_factory=list,
        max_length=100,
        description="Recognition issues/flags",
    )
    recognition_confidence: RecognitionConfidence = Field(default=None, ge=0, le=1)

    @field_validator("type", mode="after")
    @classmethod
    def canonical_question_type(cls, value):
        return normalize_question_type(value)

    @model_serializer(mode="wrap")
    def retain_answer_confidence(self, handler):
        data = handler(self)
        if "flag" not in data:
            return data
        data["flag"] = [
            flag for flag in data["flag"]
            if not flag.startswith(("recognition_confidence:", "answer_recognition_confidence:"))
            and flag not in {"recognition_low_confidence", "recognition_very_low_confidence",
                             "low_confidence", "very_low_confidence"}
        ]
        if self.recognition_confidence is not None:
            # Reuse the existing durable flag storage, with explicit answer
            # scope so legacy file scores can never become per-answer scores.
            data["flag"].append(f"answer_recognition_confidence:{self.recognition_confidence}")
        return data

    @field_validator("q_id", mode="before")
    @classmethod
    def _coerce_q_id(cls, v):
        if isinstance(v, bool):
            return v
        if isinstance(v, int):
            return f"q{v}"
        return v

    @field_validator("number", mode="before")
    @classmethod
    def _coerce_number(cls, v):
        if isinstance(v, bool):
            return v
        if isinstance(v, (int, float)):
            return str(v)
        return v


class StudentSubmission(BaseModel):
    stu_id: str = Field(max_length=160, description="Student ID extracted from filename")
    stu_name: str = Field(max_length=160, description="Student name extracted from filename")
    stu_ans: List[StudentAnswerInfo] = Field(max_length=1000)

    @model_validator(mode="after")
    def bound_total_structured_output(self) -> "StudentSubmission":
        total_characters = len(self.stu_id) + len(self.stu_name)
        total_characters += sum(
            len(answer.q_id)
            + len(answer.number)
            + len(answer.type)
            + len(answer.content)
            + sum(len(flag) for flag in answer.flag)
            for answer in self.stu_ans
        )
        if total_characters > 1_000_000:
            raise ValueError("structured output exceeds the safe total size")
        return self


class ProblemSourceDraft(BaseModel):
    """Short-lived extraction input DTO; never a durable Task aggregate."""

    source_token: str
    task_id: str
    owner_id: str
    role: PreparationSourceRole = "problem"
    source_kind: Literal["upload", "library", "inline_text"]
    structure_mode: ProblemStructureMode
    extraction_hint: str = ""
    filename: str
    content_type: str = "application/octet-stream"
    size_bytes: int
    content_sha256: str
    text: Optional[str] = Field(default=None, repr=False)
    library_material_id: Optional[str] = None
    base_workflow_revision: int = 0
    resident_bytes: int = 0
    candidates: List[Dict[str, Any]] = Field(default_factory=list)
    not_found: List[str] = Field(default_factory=list)
    requires_confirmation: bool = False
    recognition: Optional[Dict[str, Any]] = None
    recognition_requires_review: bool = False
    created_at: float = Field(default_factory=time.time)
    expires_at: float


# ─── Progress tracking models (for frontend feedback) ─────────────────────────

class ActiveUnit(BaseModel):
    """Represents a currently-running grading unit."""
    student_id: str
    q_id: str
    skill: str = Field(description="e.g. 'ConceptSkill', 'CalculationSkill'")
    expert: Optional[str] = Field(None, description="e.g. 'gemini:gemini-2.5-pro'; None for single-model")
    step: str = Field(description="Current substep, e.g. 'retrieve_knowledge', 'llm_grade', 'sympy_verify'")


class ProgressEvent(BaseModel):
    """A single progress event for the frontend timeline."""
    ts: float = Field(default_factory=time.time)
    level: Literal["info", "warn", "error"] = "info"
    message: str = Field(description="Human-readable message for frontend display")
    unit: Optional[ActiveUnit] = None
    recognition: Optional[dict] = None


class ModelWait(BaseModel):
    model: str
    reason: Literal["provider_rate_limited"] = "provider_rate_limited"
    attempt: int
    max_attempts: int
    retry_at: float


class ProviderFailure(BaseModel):
    """Bounded diagnostics, separate from retry/billing uncertainty. No raw errors."""
    code: Literal[
        "provider_upstream_unavailable", "provider_timeout", "provider_unreachable",
        "provider_rate_limited", "provider_response_invalid",
        "recognition_response_invalid", "grading_evidence_invalid", "provider_recitation_blocked", "provider_content_blocked",
    ]
    http_status: int | None = Field(default=None, strict=True, ge=400, le=599)
    pages: list[Annotated[int, Field(strict=True, ge=1, le=10000)]] = Field(default_factory=list, max_length=24)

    @model_serializer(mode="wrap")
    def omit_unknown_pages(self, handler):
        data = handler(self)
        if not self.pages:
            data.pop("pages", None)
        return data


class JobProgress(BaseModel):
    """Fine-grained progress for a grading job, polled by frontend."""
    contract_version: int = 1
    job_id: Optional[str] = None
    phase: Literal[
        "pending",
        "ingesting",
        "extracting",      # NEW: extracting problems from assignment file
        "parsing",         # NEW: parsing student submissions
        "classifying",
        "grading",
        "reviewing",
        "aggregating",
        "done",
        "error",
    ] = "pending"
    total_students: int = 0
    total_questions: int = 0
    completed_units: int = Field(0, description="Number of (student, question) pairs finished")
    started_at: Optional[float] = None
    workflow: Optional[str] = None
    stage_sequence: List[str] = Field(default_factory=list)
    current_step: Optional[str] = None
    total_steps: Optional[int] = None
    completed_steps: Optional[int] = None
    stage_metrics: Dict[str, int] = Field(default_factory=dict)
    preparation_counts: Dict[str, int] = Field(default_factory=dict)
    preparation_review: List[Dict[str, Any]] = Field(default_factory=list)
    preparation_review_summary: Dict[str, int] = Field(default_factory=dict)
    question_labels: Dict[str, str] = Field(default_factory=dict)
    question_error_codes: Dict[str, str] = Field(default_factory=dict)
    completed_question_ids: List[str] = Field(default_factory=list)
    active_question_ids: List[str] = Field(default_factory=list)
    failed_question_ids: List[str] = Field(default_factory=list)
    last_activity_at: Optional[float] = None
    active: List[ActiveUnit] = Field(default_factory=list, description="Currently running units")
    messages: List[ProgressEvent] = Field(default_factory=list, description="Ring buffer of last N events")
    error_detail: Optional[str] = None
    model_waits: List[ModelWait] = Field(default_factory=list)
    provider_failures: List[ProviderFailure] = Field(default_factory=list, max_length=8)
    recognition_requests: List[dict] = Field(default_factory=list)


# ─── LLM provider config ─────────────────────────────────────────────────────

ProviderType = Literal[
    "openai",
    "gemini",
    "anthropic",
    "zhipu",
    "deepseek",
    "moonshot",
    "qwen",
    "tencent",
    "doubao",
    "minimax",
    "xai",
]
WireProtocol = Literal[
    "openai_chat_completions",
    "anthropic_messages",
    "gemini_generate_content",
]


ReasoningEffort = Literal["none", "minimal", "low", "medium", "high", "xhigh", "max"]


class ProviderConfig(BaseModel):
    """Configuration for a single LLM provider."""
    provider_type: ProviderType
    api_key: str
    model: str = Field(description="Model name, e.g. 'gpt-4o', 'gemini-2.5-pro'")
    base_url: Optional[str] = None
    endpoint_identity: Optional[str] = None
    wire_protocol: Optional[WireProtocol] = Field(
        default=None,
        description="Effective API protocol; omitted means the provider default.",
    )
    enabled: bool = True
    shared_model_id: Optional[str] = Field(default=None, exclude=True)
    shared_pool_revision: Optional[int] = Field(default=None, exclude=True, repr=False)
    shared_evidence_revision: Optional[str] = Field(default=None, exclude=True, repr=False)
    byok_connection_id: Optional[str] = Field(default=None, exclude=True)
    byok_saved_preset: bool = Field(default=True, exclude=True)
    concurrency_limit: int = Field(default=0, ge=0, le=50, exclude=True)
    reasoning_effort: Optional[ReasoningEffort] = None
    # Evidence is not part of workflow input/fingerprints or credential exports.
    image_capability_status: Literal["unverified", "passed", "unsupported", "inconclusive"] = Field(default="unverified", exclude=True)
    image_checked_at: Optional[float] = Field(default=None, exclude=True)
    image_reason: Optional[str] = Field(default=None, exclude=True)
    display_name: Optional[str] = Field(
        default=None,
        description="User-supplied label shown in dropdowns. Falls back to f'{provider_type}:{model}'.",
    )
    max_concurrent: int = Field(
        default=50,
        ge=1,
        description="Persisted initial automatic concurrency estimate; legacy values are retained "
                    "for snapshot compatibility. Runtime concurrency is derived from RPM and "
                    "healthy request duration, with a maximum of 50.",
    )
    scheduling_owner: Optional[str] = Field(
        default=None,
        exclude=True,
        repr=False,
        description="Private runtime scheduling identity; never serialized or persisted.",
    )
    rpm: int = Field(
        default=0,
        ge=0,
        description="User-specified requests per minute cap for this key. "
                    "0 = no user-specified cap; saved BYOK operating estimates, automatic "
                    "concurrency and server resource limits still apply. "
                    "Set this to the provider's per-minute quota. "
                    "When grading would exceed this, calls automatically queue until the "
                    "rolling 60s window has room — prevents 429 quota errors instead of "
                    "burning retries on them.",
    )


# These are request/response configuration DTOs only. A normalized grading run
# must persist the approved snapshot in its own repository; this class is not a
# Task record and does not introduce a second source of durable workflow state.
GradingAggregationMethod = Literal["single", "weighted_average", "judge_agent"]
GradingKnowledgeScope = Literal["none", "all_task_docs"]
GradingFeedbackTone = Literal["encouraging", "neutral", "strict"]
GradingFeedbackLength = Literal["short", "medium", "long"]
GradingFeedbackLanguage = Literal["zh", "en"]


class TaskGradingSetup(BaseModel):
    model_config = ConfigDict(extra="forbid")

    schema_version: Literal[1] = 1
    selected_provider_ids: List[str] = Field(min_length=1, max_length=8)
    primary_provider_id: str = Field(min_length=1, max_length=240)
    aggregation_method: GradingAggregationMethod = "single"
    expert_weights: Dict[str, Annotated[float, Field(gt=0, allow_inf_nan=False)]] = Field(default_factory=dict)
    multi_sample_n: int = Field(default=1, ge=1, le=5)
    knowledge_scope: GradingKnowledgeScope = "all_task_docs"
    feedback_tone: GradingFeedbackTone = "neutral"
    feedback_length: GradingFeedbackLength = "medium"
    feedback_language: GradingFeedbackLanguage = "zh"
    suggest_corrections: bool = True
    low_confidence_threshold: float = Field(default=0.60, ge=0.30, le=0.80)

    @field_validator("low_confidence_threshold")
    @classmethod
    def _fixed_confidence_threshold(cls, value):
        # Accept legacy setup payloads; current policy is shared by all flows.
        return 0.60

    @model_validator(mode="after")
    def _validate_expert_weights(self):
        if self.expert_weights and set(self.expert_weights) != set(self.selected_provider_ids):
            raise ValueError("Custom weights must cover exactly the selected providers")
        return self

    @field_validator("selected_provider_ids", mode="before")
    @classmethod
    def _normalize_provider_ids(cls, value):
        if not isinstance(value, list):
            return value
        return [item.strip() if isinstance(item, str) else item for item in value]

    @field_validator("primary_provider_id", mode="before")
    @classmethod
    def _strip_text(cls, value):
        return value.strip() if isinstance(value, str) else value


# Presentation status vocabulary used by history/progress adapters. It is not
# persisted as a legacy Task model; normalized assignment/run rows stay true.
TaskStatus = Literal[
    "draft",
    "extracting_problems",
    "problems_paused",
    "problems_ready",
    "parsing_submissions",
    "submissions_paused",
    "submissions_ready",
    "grading_setup",
    "grading",
    "grading_paused",
    "graded",
    "finalized",
    "error",
]


# ─── User / Course / Assignment models (P0 — multi-role product) ──────────────

Role = Literal["teacher", "student", "admin"]


class User(BaseModel):
    """A user record (teacher / student / admin).

    Membership is read only from ``course_enrollments``; the legacy
    ``course_ids`` mirror is intentionally absent so there is one source of
    truth for who belongs to which course.
    """
    id: str
    username: str
    email: str = ""
    role: Role = "teacher"
    password_hash: str = Field("", description="bcrypt hash; never returned to clients")
    created_at: float = Field(default_factory=time.time)
    is_active: bool = True
    is_read_only: bool = False
    auth_invalid_before: float | None = Field(default=None, exclude=True)
    auth_version: int = Field(default=0, exclude=True)
    # Request-local capability, never persisted as a user role or returned by public().
    auth_scope: Literal["user", "frontier_demo"] = Field(default="user", exclude=True)

    def public(self) -> Dict[str, Any]:
        """Dict safe to return to clients (no password hash, no course_ids)."""
        return {
            "id": self.id,
            "username": self.username,
            "email": self.email,
            "role": self.role,
            "is_active": self.is_active,
            "is_read_only": self.is_read_only,
            "created_at": self.created_at,
        }
