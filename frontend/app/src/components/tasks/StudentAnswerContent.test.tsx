import { render, waitFor } from "@testing-library/react";
import { describe, expect, it } from "vitest";
import { StudentAnswerContent } from "./StudentAnswerContent";

const base = { q_id: "q1", number: "1", type: "programming", flag: [] };

describe("StudentAnswerContent", () => {
  it("preserves source spacing, markup literals and incomplete Python", async () => {
    const content = '# note\r\ndef solve(x):\r\n\tprint("<script>", x, "\\n")\r\n\treturn (';
    const { container } = render(<StudentAnswerContent answer={{ ...base, source_language: "python", content }} />);
    await waitFor(() => expect(container.querySelector("code span")).toBeInTheDocument());
    expect(container.querySelector("pre")?.textContent).toBe(content);
    expect(container.querySelector("script")).toBeNull();
  });

  it("renders fenced C++ alongside ordinary text and math", async () => {
    const content = "Using $x^2$\n\n```c++\nstd::cout << x;\n```";
    const { container } = render(<StudentAnswerContent answer={{ ...base, content }} />);
    await waitFor(() => expect(container.querySelector('code[data-language="cpp"] span')).toBeInTheDocument());
    expect(container.querySelector(".katex")).toBeInTheDocument();
  });

  it("highlights the end of a long source and carries comment styling across sections", async () => {
    const content = "/*" + "x".repeat(35_000) + "*/\nint main() { return 42; }";
    const { container } = render(<StudentAnswerContent answer={{ ...base, source_language: "c", content }} />);
    await waitFor(() => expect([...container.querySelectorAll("code span")].some(node => node.textContent === "return")).toBe(true));
    expect(container.querySelectorAll("code span.italic")).toHaveLength(2);
    expect(container.querySelector("pre")?.textContent).toBe(content);
  });

  it("identifies an unlabelled programming fence while preserving accompanying prose", async () => {
    const content = "My algorithm\n\n```\ndef square(x):\n    return x*x\n```";
    const { container } = render(<StudentAnswerContent answer={{ ...base, content }} />);
    await waitFor(() => expect(container.querySelector('code[data-language="python"] span')).toBeInTheDocument());
    expect(container.querySelector("p")?.textContent).toBe("My algorithm");
  });

  it.each([
    ["# Q4\nvalues = list(map(int, input().split()))", "python"],
    ["#include <stdio.h>\nint main(void) {return 0;}", "c"],
    ["#include <iostream>\nint main() {std::cout << 1;}", "cpp"],
  ])("recognizes an older document code answer", async (content, language) => {
    const { container } = render(<StudentAnswerContent answer={{ ...base, content }} />);
    await waitFor(() => expect(container.querySelector(`code[data-language="${language}"] span`)).toBeInTheDocument());
    expect(container.querySelector("pre")?.textContent).toBe(content);
  });

  it("keeps written responses and math in their usual layout", () => {
    const { container } = render(<StudentAnswerContent answer={{ ...base, type: "reasoning", content: "x = $2^3$" }} />);
    expect(container.querySelector(".katex")).toBeInTheDocument();
    expect(container.querySelector("pre")).toBeNull();
  });
});
