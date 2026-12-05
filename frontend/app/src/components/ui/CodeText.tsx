import { lazy, Suspense } from "react";

const SyntaxTokens = lazy(() => import("./SyntaxTokens"));
export type CodeLanguage = "python" | "c" | "cpp";

export function codeLanguage(label: string | undefined): CodeLanguage | undefined {
  switch (label?.toLowerCase()) {
    case "py":
    case "python": return "python";
    case "c": return "c";
    case "cc":
    case "cpp":
    case "c++":
    case "cxx":
    case "c_family": return "cpp";
    default: return undefined;
  }
}

export function CodeText({ source, language }: { source: string; language?: CodeLanguage }) {
  return <code data-language={language}>{language
    ? <Suspense fallback={source}><SyntaxTokens source={source} language={language} /></Suspense>
    : source}</code>;
}
