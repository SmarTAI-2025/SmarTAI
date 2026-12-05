import { useMemo } from "react";
import type { Components } from "react-markdown";
import { MarkdownMath } from "@/components/ui/MarkdownMath";
import { CodeText } from "@/components/ui/CodeText";
import { cn } from "@/lib/cn";
import { documentCodeRanges } from "./documentAnswerCode";

export default function DocumentAnswer({ content, className, codeBlocks }: {
  content: string; className?: string; codeBlocks: Pick<Components, "pre" | "code">;
}) {
  const ranges = useMemo(() => documentCodeRanges(content), [content]);
  if (ranges.length === 1 && ranges[0].from === 0 && ranges[0].to === content.length) {
    return <pre dir="ltr" className={cn("min-w-0 max-w-full overflow-auto text-left font-mono", className)}>
      <CodeText source={content} language={ranges[0].language} />
    </pre>;
  }

  // Render prose as one Markdown document so links, lists and math on either
  // side of a code excerpt keep their original context. Never edit the answer.
  const parts: string[] = [];
  let offset = 0;
  for (const { from, to, language } of ranges) {
    const source = content.slice(from, to);
    const fence = source.includes("```") ? "~~~" : "```";
    parts.push(content.slice(offset, from), fence, language, "\n", source,
      source.endsWith("\n") ? "" : "\n", fence, "\n");
    offset = to;
  }
  parts.push(content.slice(offset));
  return <MarkdownMath className={className} codeBlocks={codeBlocks}>{parts.join("")}</MarkdownMath>;
}
