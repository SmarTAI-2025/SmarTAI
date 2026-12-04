"""Verified stdout shared by question preparation and grading."""
import re

from backend.config import settings
from backend.domain.code_output import (
    CodeOutputQuestion, bind_code_output, blank_count, choice_output_items, code_output_data, multiple_choice,
)
from backend.models import TestCase
from backend.services.code_output_answers import CodeOutputUnavailable
from backend.services.programming_runs import _validate_report
from backend.tools.code_interpreter import HostCodeExecutionDisabled, compare_stdout, run_sandbox
from backend.tools.oci_grading_runner import IsolatedRunnerUnavailable


def bound_descriptor(problem, stem):
    descriptor = CodeOutputQuestion.model_validate(code_output_data(problem))
    if (descriptor.source is None or settings.program_runner_mode != "oci"
            or bind_code_output(descriptor.source, stem=stem, document=stem) != descriptor):
        raise CodeOutputUnavailable("The given program and input could not be verified.")
    return descriptor


async def execute_output(source):
    case = TestCase(input=source.stdin, expected_output="")
    try:
        report = await run_sandbox(source.code, [case], language=source.language)
        _validate_report(report, [case])
    except (IsolatedRunnerUnavailable, HostCodeExecutionDisabled, ValueError, TimeoutError) as exc:
        raise CodeOutputUnavailable("The given program could not be executed.") from exc
    row = report.results[0]
    # A nonempty stdout differs from the empty comparison probe even on success.
    if (row.isolation_mode != "oci_container" or row.stdout_truncated or row.stderr_truncated
            or row.exit_reason not in {"success", "wrong_answer"}):
        raise CodeOutputUnavailable("The given program did not return a complete output.")
    return row


def matching_output_choices(stem, source, stdout):
    multiple = multiple_choice(stem)
    outputs = choice_output_items(stem, stdout) if multiple else [stdout]
    labels = [key for key, value in source.choices.items()
              if any(compare_stdout(output, value) for output in outputs)]
    if not labels or (not multiple and len(labels) != 1):
        raise CodeOutputUnavailable("The program output does not identify an unambiguous answer.")
    return labels


async def reference_output(problem, language):
    stem = problem["stem"]
    source = bound_descriptor(problem, stem).source
    stdout = (await execute_output(source)).stdout
    # Keep whitespace and Markdown-like output literal in the teacher's answer.
    fence = "`" * max([3, *(len(run) + 1 for run in re.findall(r"`+", stdout))])
    if stdout:
        block = f"{fence}text\n{stdout}" + ("" if stdout.endswith("\n") else "\n") + fence
    else:
        block = "程序无输出。" if language == "zh" else "The program produces no output."
    if source.form == "choice":
        labels = matching_output_choices(stem, source, stdout)
        block = ", ".join(labels) + "\n\n" + block
    elif source.form == "blank":
        try:
            count = blank_count(stem, source.input_quote)
        except ValueError as exc:
            raise CodeOutputUnavailable(str(exc)) from exc
        if count > 1 and len(stdout.split()) != count:
            raise CodeOutputUnavailable("The output values cannot be assigned to the stated blanks.")
    return source.form, block
