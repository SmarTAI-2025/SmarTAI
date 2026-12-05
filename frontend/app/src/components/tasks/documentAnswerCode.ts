import { parser as cpp } from "@lezer/cpp";
import { parser as python } from "@lezer/python";
import type { CodeLanguage } from "@/components/ui/CodeText";

type CodeRange = { from: number; to: number; language: CodeLanguage };
type Statement = NonNullable<ReturnType<typeof python.parse>["topNode"]["firstChild"]>;

const pythonStart = /^[ \t]*(?:#\s*Q\d+\b|(?:async\s+)?(?:def|for|with)\s+|(?:if|class|while|import|from|return)\b|(?:print|input)\s*\(|\w+\s*=(?!=))/m;
const nativeStart = /^[ \t]*(?:#\s*(?:include|define)\b|using\s+namespace\b|std::|\/\/|\/\*|(?:printf|scanf|puts|fgets|for|if|while|switch)\s*\(|(?:int|void|char|long|float|double|bool|auto|const|struct|unsigned)\s+\w+)/m;

function pythonEvidence(node: Statement, source: string): "strong" | "supporting" | undefined {
  if (node.name === "Comment") return /^#\s*Q\d+\b/.test(source) ? "supporting" : undefined;
  if (node.name === "AssignStatement") {
    // Equations such as T = O(n^2) can also parse as Python. A plain
    // assignment may initialize a program, but cannot establish one by itself.
    if (node.getChild("AssignOp")) {
      return /=\s*(?:[\[{"']|(?:list|map|set|dict|tuple|input|range|len|int|float|str)\s*\()/.test(source)
        ? "strong" : "supporting";
    }
    return undefined;
  }
  if (node.name === "ExpressionStatement") {
    return node.firstChild?.name === "CallExpression" && /^(?:print|input)\s*\(|^[\w.]+\.\w+\s*\(/.test(source)
      ? "strong" : undefined;
  }
  return /(?:Statement|Definition)$/.test(node.name) ? "strong" : undefined;
}

function nativeEvidence(node: Statement, source: string): "strong" | "supporting" | undefined {
  if (/^(?:Declaration|FunctionDefinition|PreprocDirective|UsingDeclaration|NamespaceDefinition|TypeDefinition|ForStatement|IfStatement|WhileStatement|SwitchStatement)$/.test(node.name)) return "strong";
  if (node.name === "ExpressionStatement") {
    return /^(?:std::|(?:printf|scanf|puts|fgets)\s*\()/.test(source) ? "strong" : "supporting";
  }
  return ["LineComment", "BlockComment"].includes(node.name) ? "supporting" : undefined;
}

function statementRanges(text: string, base: number, native: boolean): CodeRange[] {
  const start = text.search(native ? nativeStart : pythonStart);
  if (start < 0) return [];
  const source = text.slice(start);
  const tree = (native ? cpp : python).parse(source);
  const ranges: CodeRange[] = [];
  let group: CodeRange | undefined;
  let hasEvidence = false;
  function flush() {
    if (group && hasEvidence) ranges.push(group);
    group = undefined;
    hasEvidence = false;
  }

  for (let node = tree.topNode.firstChild; node; node = node.nextSibling) {
    const statement = source.slice(node.from, node.to).trimEnd();
    const evidence = native ? nativeEvidence(node, statement) : pythonEvidence(node, statement);
    if (!evidence || !statement) continue;
    let valid = true;
    node.cursor().iterate(child => { if (child.type.isError) valid = false; return valid; });
    if (!valid) continue;

    // Never color a recovered fragment of a prose line. Include an adjacent
    // source comment and its newline so the excerpt keeps the original text.
    const from = node.from ? source.lastIndexOf("\n", node.from - 1) + 1 : 0;
    const last = node.from + statement.length;
    const nextLine = source.indexOf("\n", last);
    const to = nextLine < 0 ? source.length : nextLine + 1;
    if (source.slice(from, node.from).trim()) continue;
    const rest = source.slice(last, to).trim();
    if (rest && !rest.startsWith(native ? "//" : "#")) continue;

    const offset = base + start;
    const gap = group ? source.slice(group.to - offset, from) : "";
    if (gap.trim() || gap.includes("\n")) flush();
    if (!group) group = { from: offset + from, to: offset + to, language: native ? "c" : "python" };
    group.to = offset + to;
    if (native && /\bstd::|\bnamespace\b|#\s*include\s*<(?:iostream|vector|string)>/.test(statement)) group.language = "cpp";
    if (evidence === "strong") hasEvidence = true;
  }
  flush();
  return ranges;
}

/** Only infer code in unmarked document text. Markdown fences and display
 * math already define their own boundaries. All offsets refer to the original. */
export function documentCodeRanges(content: string): CodeRange[] {
  const ranges: CodeRange[] = [];
  let start = 0, fence = "", mathEnd = "";
  function scan(end: number) {
    const part = content.slice(start, end);
    const candidates = [...statementRanges(part, start, true), ...statementRanges(part, start, false)]
      .sort((left, right) => left.from - right.from || right.to - left.to);
    for (const candidate of candidates) {
      if (!ranges.length || candidate.from >= ranges[ranges.length - 1].to) ranges.push(candidate);
    }
  }
  for (const match of content.matchAll(/[^\n]*\n|[^\n]+$/g)) {
    const line = match[0].trim();
    if (fence || mathEnd) {
      const closed = fence ? line.length >= fence.length && [...line].every(c => c === fence[0]) : line.includes(mathEnd);
      if (closed) { fence = ""; mathEnd = ""; }
      start = match.index + match[0].length;
      continue;
    }
    const marker = /^(`{3,}|~{3,})/.exec(line);
    const math = line.startsWith("$$") ? "$$" : line.startsWith("\\[") ? "\\]" : "";
    if (!marker && !math) continue;
    scan(match.index);
    fence = marker?.[1] ?? "";
    mathEnd = math && !line.slice(2).includes(math) ? math : "";
    start = match.index + match[0].length;
  }
  scan(content.length);
  return ranges;
}
