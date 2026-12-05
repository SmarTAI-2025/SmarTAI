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

  const explanation = "T = $O(n^2)$，因为两层循环各执行 $n$ 次。";
  it("renders an equation-led programming explanation from a document as prose and math", () => {
    const { container } = render(<StudentAnswerContent answer={{ ...base, content: explanation }} />);
    expect(container.querySelectorAll(".katex")).toHaveLength(2);
    expect(container.querySelector("pre")).toBeNull();
  });

  it.each([
    ["python", "count = 0\nfor i in range(n):\n    count += i\nprint(count)"],
    ["c", "#include <stdio.h>\nint main(void) {\n    return 0;\n}"],
    ["cpp", "std::cout << n;"],
    ["c", 'printf("%d", n);'],
    ["cpp", "#include <iostream>\nint main() {\n    std::cout << 1;\n}"],
  ])("highlights just the unfenced %s excerpt between an explanation and its conclusion", async (language, code) => {
    const content = [explanation, code, "总空间为 $O(1)$。"].join("\n");
    const { container } = render(<StudentAnswerContent answer={{ ...base, content }} />);
    await waitFor(() => expect(container.querySelector(`pre code[data-language="${language}"] span`)).toBeInTheDocument());
    expect(container.querySelector("pre")?.textContent?.trimEnd()).toBe(code);
    expect(container.querySelectorAll(".katex")).toHaveLength(3);
  });

  it("retains Markdown, display math and a labelled code fence next to unfenced Python", async () => {
    const content = "说明\n$$\nT = O(n^2)\n$$\n\nprint(n)\n\n```c++\nstd::cout << n;\n```\n\n**结论** $O(n)$";
    const { container } = render(<StudentAnswerContent answer={{ ...base, content }} />);
    await waitFor(() => expect(container.querySelectorAll("code[data-language]")).toHaveLength(2));
    expect(container.querySelector(".katex-display")).toBeInTheDocument();
    expect(container.querySelectorAll(".katex")).toHaveLength(2);
    expect(container.querySelector("strong")).toHaveTextContent("结论");
  });

  it("preserves a multi-line function and Markdown reference links across its excerpt", async () => {
    const code = 'def value():\n    # keep this comment\n    items = [\n        "a",\n        "b",\n    ]\n    return items';
    const content = `见[说明][ref]\n${code}\n得出 $n$。\n\n[ref]: /guide`;
    const { container } = render(<StudentAnswerContent answer={{ ...base, content }} />);
    await waitFor(() => expect(container.querySelector('code[data-language="python"] span')).toBeInTheDocument());
    expect(container.querySelector("pre")?.textContent?.trimEnd()).toBe(code);
    expect(container.querySelector("a")).toHaveAttribute("href", "/guide");
    expect(container.querySelector(".katex")).toBeInTheDocument();
  });

  it("leaves an isolated symbolic assignment and prose after a program in the document", async () => {
    const content = "T = O(n^2)\n\nprint(n)  # $n$ stays literal\n因此得证。";
    const { container } = render(<StudentAnswerContent answer={{ ...base, content }} />);
    await waitFor(() => expect(container.querySelector('code[data-language="python"] span')).toBeInTheDocument());
    expect(container.querySelector("pre")?.textContent?.trimEnd()).toBe("print(n)  # $n$ stays literal");
    expect(container.querySelectorAll("p")).toHaveLength(2);
    expect(container.querySelector(".katex")).toBeNull();
  });

  it("preserves math-like text inside native source literals and comments", async () => {
    const content = `# ${explanation}\nmessage = "$n$"`;
    const { container } = render(<StudentAnswerContent answer={{ ...base, source_language: "python", content }} />);
    await waitFor(() => expect(container.querySelector('code[data-language="python"] span')).toBeInTheDocument());
    expect(container.querySelector("pre")?.textContent).toBe(content);
    expect(container.querySelector(".katex")).toBeNull();
  });

  it("keeps written responses and math in their usual layout", () => {
    const { container } = render(<StudentAnswerContent answer={{ ...base, type: "reasoning", content: "x = $2^3$" }} />);
    expect(container.querySelector(".katex")).toBeInTheDocument();
    expect(container.querySelector("pre")).toBeNull();
  });
});
