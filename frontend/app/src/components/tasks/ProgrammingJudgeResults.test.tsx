import { fireEvent, render, screen } from "@testing-library/react";
import { describe, expect, it } from "vitest";
import { QueryClient, QueryClientProvider } from "@tanstack/react-query";
import { taskKeys } from "@/api/hooks/keys";
import type { ProgrammingJudgeCase } from "@/types";
import { ProgrammingCaseDetails, ProgrammingJudgeResults } from "./ProgrammingJudgeResults";
import { scoringRows } from "./resultsModel";

function sample(number: number, verdict: string, overrides: Partial<ProgrammingJudgeCase> = {}): ProgrammingJudgeCase {
  const reason: Record<string, string> = { AC: "success", WA: "wrong_answer", CE: "syntax_error", TLE: "timeout" };
  return {
    case_number: number, case_id: String(number), title: `Sample ${number}`, source: "teacher",
    visibility: "example", io_mode: "stdin", input: `input ${number}\n`, expected: `expected ${number}\n`,
    actual: "", stdout: "", stdout_truncated: false, passed: verdict === "AC",
    exit_reason: reason[verdict], verdict, ...overrides,
  };
}

function show(cases: ProgrammingJudgeCase[], total_count = cases.length, locale = "zh-CN") {
  return render(<ProgrammingJudgeResults locale={locale} judge={{ evidence_id: "receipt", total_count, cases }} />);
}

describe("programming case results", () => {
  it("filters the list and jumps to original numbers when there are gaps", () => {
    show([sample(1, "AC"), sample(3, "WA"), sample(42, "AC")], 45);
    const filter = screen.getByRole("combobox", { name: "判定状态" });
    const picker = () => screen.getByRole("textbox", { name: "样例序号" });
    const numbers = () => [...screen.getByRole("combobox", { name: "选择样例" }).querySelectorAll("option")].map(option => option.getAttribute("value"));
    expect(screen.getByText("共 45 例，公开 3 例")).toBeVisible();
    fireEvent.change(filter, { target: { value: "AC" } });
    expect(numbers()).toEqual(["1", "42"]);
    fireEvent.change(picker(), { target: { value: "42" } });
    expect(screen.getByText("input 42")).toBeVisible();
    fireEvent.change(picker(), { target: { value: "3" } });
    fireEvent.blur(picker());
    expect(picker()).toHaveValue("42");
    fireEvent.change(filter, { target: { value: "WA" } });
    expect(numbers()).toEqual(["3"]);
    expect(picker()).toHaveValue("3");
    expect(screen.getByText("（空）")).toBeVisible();
    fireEvent.change(filter, { target: { value: "" } });
    expect(numbers()).toEqual(["1", "3", "42"]);
    fireEvent.change(screen.getByRole("combobox", { name: "选择样例" }), { target: { value: "42" } });
    expect(picker()).toHaveValue("42");
  });

  it("distinguishes an absent return, zero, and stdout from a function call", () => {
    const { container } = show([
      sample(1, "CE", { actual: null, stdout: null }),
      sample(2, "WA", { io_mode: "function", function_name: "solve", function_args: [0],
        function_kwargs: { limit: 4 }, actual: "0", stdout: "debug\n", stdout_truncated: true }),
      sample(3, "TLE", { actual: null }),
    ], 3, "en-US");
    expect(screen.getByText("CE · Syntax error")).toBeVisible();
    expect(screen.getByText("Not recorded")).toBeVisible();
    const filter = screen.getByRole("combobox", { name: "Verdict" });
    fireEvent.change(filter, { target: { value: "WA" } });
    const blocks = [...container.querySelectorAll("pre")].map(block => block.textContent);
    expect(JSON.parse(blocks[0]!)).toEqual({ args: [0], kwargs: { limit: 4 } });
    expect(blocks.slice(1)).toEqual(["expected 2\n", "0", "debug\n"]);
    expect(screen.getByText("Standard output truncated")).toBeVisible();
    fireEvent.change(filter, { target: { value: "TLE" } });
    expect(screen.getByText("TLE · Time limit exceeded", { selector: "strong" })).toBeVisible();
  });

  it("keeps the sandbox subtotal in a single row and preserves ordinary awards", () => {
    const item = { step_no: 1, desc: "Of 2 test cases, 1 passed and 1 returned an incorrect answer.", score: 1, is_correct: false, deductions: [],
      awards: [{ item_id: "first", desc: "First item", points: 1, is_correct: true }] };
    expect(scoringRows([{ ...item, programming_test_suite: true }, { ...item, step_no: 2 }]).map(row => row.desc))
      .toEqual(["Of 2 test cases, 1 passed and 1 returned an incorrect answer.", "First item"]);
  });
});

it("keeps an opened result and its verdict filter while scroll activates another question", () => {
  const client = new QueryClient({ defaultOptions: { queries: { staleTime: Infinity } } });
  client.setQueryData(taskKeys.programmingCases("task", "result"), {
    programming_judge: { evidence_id: "receipt", total_count: 2, cases: [sample(1, "AC"), sample(3, "WA")] },
  });
  const view = (active: boolean) => <QueryClientProvider client={client}>
    <ProgrammingCaseDetails taskId="task" resultId="result" active={active} locale="en-US" />
  </QueryClientProvider>;
  const { rerender } = render(view(false));
  expect(screen.getByRole("button", { name: "View test case results" })).toBeVisible();
  rerender(view(true));
  fireEvent.change(screen.getByRole("combobox", { name: "Verdict" }), { target: { value: "WA" } });
  rerender(view(false));
  expect(screen.getByRole("combobox", { name: "Verdict" })).toHaveValue("WA");
  expect(screen.getByRole("textbox", { name: "Case number" })).toHaveValue("3");
});
