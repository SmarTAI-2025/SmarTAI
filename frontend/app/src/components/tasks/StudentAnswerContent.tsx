import { lazy, Suspense } from "react";
import type { Components } from "react-markdown";
import { CodeText, codeLanguage, type CodeLanguage } from "@/components/ui/CodeText";
import { MarkdownMath } from "@/components/ui/MarkdownMath";
import { isProgrammingProblem } from "@/lib/questionPreparation";
import { cn } from "@/lib/cn";
import type { StudentAnswerInfo } from "@/types";

const DocumentAnswer = lazy(() => import("./DocumentAnswer"));

function fencedCodeLanguage(content: string): CodeLanguage | undefined {
  // A Markdown fence already identifies this text as code.
  const start = content.trimStart().replace(/^(?:#(?!\s*include\b)[^\n]*\n\s*)+/, "");
  if (/^(?:#\s*include\b|using namespace\b|std::|(?:int|void|float|double|char|long|bool)\s+\w+\s*[(=;\[])/.test(start)) {
    return /std::|\bnamespace\b|#\s*include\s*<(?:iostream|vector|string)>/.test(start) ? "cpp" : "c";
  }
  if (/^(?:(?:async\s+)?def\s+\w+\s*\(|(?:from\s+\w+\s+)?import\s+\w+|class\s+\w+\s*[:(]|(?:print|input)\s*\(|for\s+\w+\s+in\s+|\w+\s*=\s*[^=])/.test(start)) return "python";
  return undefined;
}

function answerCodeBlocks(inferLanguage: boolean): Pick<Components, "pre" | "code"> {
  return {
    pre: ({ children }) => <pre dir="ltr" className="max-w-full overflow-x-auto font-mono">{children}</pre>,
    code: ({ children, className }) => {
      // Markdown appends a newline to fenced blocks. Inline code stays inline.
      if (typeof children === "string" && children.endsWith("\n")) {
        const language = className ? codeLanguage(className.replace(/^language-/, ""))
          : inferLanguage ? fencedCodeLanguage(children) : undefined;
        return <CodeText source={children} language={language} />;
      }
      return <code className="rounded bg-muted px-1 py-0.5 text-xs">{children}</code>;
    },
  };
}

const namedBlocks = answerCodeBlocks(false);
const programmingBlocks = answerCodeBlocks(true);

export function StudentAnswerContent({ answer, question, className }: {
  answer: StudentAnswerInfo; question?: { type?: string | null; stem?: string | null }; className?: string;
}) {
  const content = answer.content;
  const programming = isProgrammingProblem({ type: question?.type || answer.type, stem: question?.stem ?? "" });
  const language = codeLanguage(answer.source_language);
  if (language) {
    return <pre dir="ltr" className={cn("min-w-0 max-w-full overflow-auto text-left font-mono", className)}><CodeText source={content} language={language} /></pre>;
  }
  const markdown = <MarkdownMath className={className} codeBlocks={programming ? programmingBlocks : namedBlocks}>{content}</MarkdownMath>;
  return programming
    ? <Suspense fallback={markdown}><DocumentAnswer content={content} className={className} codeBlocks={programmingBlocks} /></Suspense>
    : markdown;
}
