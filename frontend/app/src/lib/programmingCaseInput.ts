import type { TestCase } from "@/types";

export function programmingCaseInput(test: Pick<TestCase, "input" | "io_mode" | "function_name" | "function_args" | "function_kwargs">): string {
  if (test.io_mode !== "function" && !test.function_name) return test.input;
  if (test.function_kwargs && Object.keys(test.function_kwargs).length) {
    return JSON.stringify({ args: test.function_args ?? [], kwargs: test.function_kwargs }, null, 2);
  }
  return test.function_args == null ? test.input : JSON.stringify(test.function_args, null, 2);
}
