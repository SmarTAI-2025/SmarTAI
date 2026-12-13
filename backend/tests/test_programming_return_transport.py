"""The return channel uses Python literal values, independently of JSON inputs."""
import pytest

from backend.models import TestCase as Case
from backend.tools.code_interpreter import _values_match, run_sandbox


LITERALS = [
    ("{1, 2}", "{2, 1}"),
    ("set()", "set()"),
    ("b'\\x00\\xff'", "b'\\x00\\xff'"),
    ("{(1, 2): b'ok'}", "{(1, 2): b'ok'}"),
    ("{b'key': [{1, 2}, (3, None)]}", "{b'key': [{2, 1}, (3, None)]}"),
    ("1 + 2j", "(1+2j)"),
]


@pytest.mark.asyncio
@pytest.mark.parametrize("value,expected", LITERALS)
async def test_python_literal_return_is_observed_and_compared(value, expected):
    report = await run_sandbox(f"def f(): return {value}", [
        Case(function_name="f", function_args=[], expected_return=expected),
        Case(function_name="f", function_args=[], expected_return="'wrong value'"),
    ])
    assert [row.passed for row in report.results] == [True, False]
    assert [row.exit_reason for row in report.results] == ["success", "wrong_answer"]
    assert all(row.return_value and not row.error and row.executed for row in report.results)


@pytest.mark.parametrize("actual,expected", [
    ("{True}", "{1}"), ("{(True,)}", "{(1,)}"),
    ("{(True,): 'x'}", "{(1,): 'x'}"),
    ("{((False,),): 'x'}", "{((0,),): 'x'}"),
    ("{1e999: 'x'}", "{1e999: 'x'}"), ("1e999j", "1e999j"),
])
def test_unordered_values_keep_nested_types_and_finite_numbers(actual, expected):
    assert not _values_match(actual, expected)


@pytest.mark.asyncio
@pytest.mark.parametrize("code", [
    "def f(): return float('nan')",
    "def f(): return frozenset({1, 2})",
    "def f(): return 10 ** 5000",
    "def f():\n x=[]; x.append(x); return x",
    "class Value:\n def __repr__(self): raise AssertionError('must not call custom repr')\ndef f(): return Value()",
])
async def test_uncomparable_return_is_ungraded_instead_of_student_runtime_failure(code):
    with pytest.raises(ValueError, match="^programming_return_value_unavailable$"):
        await run_sandbox(code, [Case(function_name="f", function_args=[], expected_return="1")])


@pytest.mark.asyncio
async def test_uncomparable_return_preserves_other_inputs_across_retries(monkeypatch):
    from backend.services import programming_runs
    from backend.tools import code_interpreter

    monkeypatch.setattr(code_interpreter, "get_sandbox_limit", lambda: 1)
    code = "def f(n): return n if n else object()"
    cases = [Case(function_name="f", function_args=[n], expected_return=str(n)) for n in range(3)]
    state = programming_runs.ProgrammingRun()
    attempted = []
    run_case = code_interpreter._run_case

    async def record(source, case, *args):
        attempted.append(case.function_args[0])
        return await run_case(source, case, *args)

    monkeypatch.setattr(code_interpreter, "_run_case", record)
    for _ in range(2):
        with pytest.raises(ValueError, match="^programming_return_value_unavailable$"):
            await programming_runs._execute_remaining(state, "suite", {}, code, cases, run_sandbox)
    assert attempted == [0, 1, 2, 0]
    saved = state.read("suite", programming_runs.PARTIAL)
    assert [row["case_index"] for row in saved["rows"] if row["passed"]] == [1, 2]
