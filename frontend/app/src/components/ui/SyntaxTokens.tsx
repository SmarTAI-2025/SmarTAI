import { memo, useEffect, useMemo, useRef, useState, type ReactNode } from "react";
import { parser as pythonParser } from "@lezer/python";
import { parser as cppParser } from "@lezer/cpp";
import { highlightTree, tagHighlighter, tags } from "@lezer/highlight";
import type { CodeLanguage } from "./CodeText";

const palette = tagHighlighter([
  { tag: [tags.keyword, tags.modifier], class: "text-violet-800 dark:text-violet-300" },
  { tag: [tags.string, tags.character], class: "text-emerald-800 dark:text-emerald-300" },
  { tag: [tags.number, tags.bool, tags.null], class: "text-amber-800 dark:text-amber-300" },
  { tag: tags.comment, class: "italic text-muted-foreground" },
  { tag: [tags.typeName, tags.namespace, tags.function(tags.variableName), tags.function(tags.propertyName)], class: "text-blue-800 dark:text-blue-300" },
  { tag: tags.operator, class: "text-sky-800 dark:text-sky-300" },
  { tag: tags.meta, class: "text-rose-800 dark:text-rose-300" },
]);

const sectionSize = 32_768;
type SyntaxTree = ReturnType<typeof pythonParser.parse>;

function tokens(source: string, tree: SyntaxTree, start: number, end: number) {
  const parts: ReactNode[] = [];
  let offset = start;
  highlightTree(tree, palette, (from, to, className) => {
    if (from > offset) parts.push(source.slice(offset, from));
    parts.push(<span key={from} className={className}>{source.slice(from, to)}</span>);
    offset = to;
  }, start, end);
  parts.push(source.slice(offset, end));
  return parts;
}

type SectionProps = { source: string; start: number; end: number; treeThrough: (end: number) => SyntaxTree };

function VisibleSection({ source, start, end, treeThrough }: SectionProps) {
  const ref = useRef<HTMLSpanElement>(null);
  const [visible, setVisible] = useState(start === 0);
  useEffect(() => {
    if (!ref.current || typeof IntersectionObserver === "undefined") {
      setVisible(true);
      return;
    }
    const observer = new IntersectionObserver(([entry]) => setVisible(entry.isIntersecting), { rootMargin: "400px" });
    observer.observe(ref.current);
    return () => observer.disconnect();
  }, []);
  return <span ref={ref}>{visible ? tokens(source, treeThrough(end), start, end) : source.slice(start, end)}</span>;
}

export default memo(function SyntaxTokens({ source, language }: { source: string; language: CodeLanguage }) {
  const parser = language === "python" ? pythonParser : cppParser;
  const treeThrough = useMemo(() => {
    let tree: SyntaxTree | undefined;
    return (end: number) => {
      if (!tree || tree.length < end) {
        // Parse from the beginning to retain multiline strings and comments.
        // Grow geometrically while scrolling so total parsing work stays linear.
        const limit = Math.max(end + sectionSize, (tree?.length ?? 0) * 2);
        tree = parser.parse(source.slice(0, limit));
      }
      return tree;
    };
  }, [parser, source]);
  if (source.length <= sectionSize) return <>{tokens(source, treeThrough(source.length), 0, source.length)}</>;
  // Offscreen text stays selectable and searchable without a DOM node per token.
  return <>{Array.from({ length: Math.ceil(source.length / sectionSize) }, (_, i) =>
    <VisibleSection key={i} source={source} start={i * sectionSize} end={Math.min((i + 1) * sectionSize, source.length)} treeThrough={treeThrough} />
  )}</>;
});
