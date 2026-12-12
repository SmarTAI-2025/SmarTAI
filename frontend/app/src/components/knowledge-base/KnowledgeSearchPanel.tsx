import { LoaderCircle, Search } from "lucide-react";
import { useEffect, useRef, useState } from "react";
import { postJSON, type AuthAwareRequestConfig } from "@/api/client";
import { useFrontierWorkspace } from "@/lib/frontierContext";
import { useI18n } from "@/i18n/I18nProvider";
import { MarkdownMath } from "@/components/ui/MarkdownMath";
import { KnowledgeCitationPreview } from "./KnowledgeCitationPreview";
import type { KnowledgeMatch } from "@/types/knowledgeCitation";
import type { PersonalKnowledgeDocument } from "@/types/personalKnowledge";
import { useStageProviders } from "@/api/hooks/experts";
import { StageProviderSelect } from "@/components/models/StageProviderSelect";
import { enabledStageProviders } from "@/lib/modelPresentation";

interface QueryUsage { status: string; cached?: boolean; provider_calls?: number; input_tokens?: number | null; output_tokens?: number | null }

export function KnowledgeSearchPanel({ documentIds, revision }: { documentIds: string[]; revision?: string }) {
  const frontier = useFrontierWorkspace();
  const { locale } = useI18n();
  const zh = locale === "zh-CN";
  const [query, setQuery] = useState("");
  const [submitted, setSubmitted] = useState("");
  const [coverage, setCoverage] = useState<"none" | "partial" | null>(null);
  const [matches, setMatches] = useState<KnowledgeMatch[] | null>(null);
  const [applyingModel, setApplyingModel] = useState(false);
  const [pending, setPending] = useState(false);
  const [failed, setFailed] = useState(false);
  const expertsQuery = useStageProviders(!frontier && documentIds.length > 0);
  const experts = enabledStageProviders(frontier ? undefined : expertsQuery.data, "llm");
  const [providerId, setProviderId] = useState("");
  const [rewriteFailed, setRewriteFailed] = useState(false);
  const [queryUsage, setQueryUsage] = useState<QueryUsage | null>(null);
  const generation = useRef(0);
  const scope = JSON.stringify([...new Set(documentIds)].sort());
  useEffect(() => { generation.current += 1; setMatches(null); setPending(false); setFailed(false); setRewriteFailed(false); setQueryUsage(null); setCoverage(null); }, [scope, providerId, revision]);
  useEffect(() => () => { generation.current += 1; }, []);
  const ids = JSON.parse(scope) as string[];
  function search() {
    if (!query.trim() || applyingModel || pending || ids.length > 20) return;
    const current = ++generation.current;
    setSubmitted(query.trim()); setCoverage(null);
    setPending(true); setFailed(false); setRewriteFailed(false); setMatches(null); setQueryUsage(null);
    void postJSON<{ matches: KnowledgeMatch[]; query_plan?: QueryUsage; documents?: PersonalKnowledgeDocument[] }>("/knowledge/search", {
      query: query.trim(), document_ids: ids, limit: 5, ...(providerId ? { query_provider_id: providerId } : {}),
    }, { _authScope: frontier ? "frontier" : "teacher" } as AuthAwareRequestConfig)
      .then((result) => { if (current === generation.current) {
        setMatches(result.matches);
        if (result.documents?.length) {
          const searchable = result.documents.filter(doc => doc.chunk_count > 0 && ["ready", "partial"].includes(doc.status));
          if (!searchable.length) setCoverage("none");
          else if (searchable.length < result.documents.length || searchable.some(doc =>
            doc.status === "partial" || doc.ingestion?.coverage_complete === false)) setCoverage("partial");
        }
        setQueryUsage(result.query_plan ?? null);
        setRewriteFailed(Boolean(providerId && result.query_plan?.status.startsWith("rewrite_") && result.query_plan.status !== "rewritten"));
      } })
      .catch(() => { if (current === generation.current) setFailed(true); })
      .finally(() => { if (current === generation.current) setPending(false); });
  }
  if (!ids.length) return null;
  return <section className="mt-4 min-w-0 border-t pt-3" aria-label={zh ? "资料内容检索" : "Search material content"}>
    <StageProviderSelect allowByok={!frontier} allowEmpty id="knowledge-query-model" locale={locale}
      label={zh ? "检索方式" : "Search mode"} hint="" placeholder={zh ? "本地检索" : "Local search"}
      experts={experts} value={providerId} onChange={setProviderId} onApplyingChange={setApplyingModel} disabled={pending} />
    {providerId ? <p className="mb-2 text-xs text-muted-foreground">{zh ? "仅发送查询，不发送教材；可能产生模型费用。" : "Only your query is sent, not textbooks; model charges may apply."}</p> : null}
    <div role="search" className="flex items-center gap-2">
      <input value={query} onChange={(event) => setQuery(event.target.value)} maxLength={4000}
        onKeyDown={(event) => {
          if (event.key === "Enter" && !event.nativeEvent.isComposing) {
            event.preventDefault(); event.stopPropagation(); search();
          }
        }}
        aria-label={zh ? "检索词或题目" : "Search terms or question"} placeholder={zh ? "检索资料内容" : "Search material content"}
        className="h-9 min-w-0 flex-1 rounded-md border bg-background px-3 text-sm" />
      <button type="button" onClick={search} disabled={applyingModel || pending || !query.trim() || ids.length > 20} title={zh ? "检索" : "Search"}
        aria-label={zh ? "检索" : "Search"} className="flex h-9 w-9 shrink-0 items-center justify-center rounded-md border text-primary disabled:opacity-50">
        {pending ? <LoaderCircle aria-hidden="true" className="h-4 w-4 animate-spin" /> : <Search aria-hidden="true" className="h-4 w-4" />}
      </button>
    </div>
    {ids.length > 20 ? <p className="mt-2 text-xs text-muted-foreground">{zh ? "请将范围缩小到 20 份资料以内。" : "Narrow the selection to at most 20 materials."}</p> : null}
    {submitted === query.trim() ? <>
    {providerId && queryUsage?.provider_calls != null ? <p role="status" className="mt-2 text-xs text-muted-foreground">
      {zh ? "本次模型调用" : "Model calls this search"}: {queryUsage.provider_calls}
      {queryUsage.cached ? (zh ? " · 已复用查询" : " · Reused query") : ""}
      {queryUsage.input_tokens != null && queryUsage.output_tokens != null
        ? ` · tokens ${queryUsage.input_tokens + queryUsage.output_tokens}` : ""}
    </p> : null}
    {coverage === "partial" ? <p role="status" className="mt-2 text-xs text-muted-foreground">{zh ? "仅检索了已入库部分，请查看资料的识别进度。" : "Only indexed portions were searched. Check recognition progress for coverage."}</p> : null}
    {failed ? <p role="alert" className="mt-2 text-xs text-danger">{zh ? "检索暂不可用，请稍后重试或缩小资料范围。" : "Search unavailable. Retry or narrow the material selection."}</p> : null}
    {rewriteFailed ? <p role="alert" className="mt-2 text-xs text-muted-foreground">{zh ? "模型辅助暂不可用，以下为本地检索结果。" : "Model assistance unavailable; showing local search results."}</p> : null}
    {coverage === "none" ? <p role="status" className="mt-2 text-xs text-muted-foreground">{zh ? "所选资料还没有可检索的内容，请查看识别状态。" : "Nothing indexed yet. Check recognition status for these materials."}</p>
      : matches?.length === 0 ? <p role="status" className="mt-2 text-xs text-muted-foreground">{zh ? "已入库内容中未找到相关片段。" : "No matching passages in indexed content."}</p> : null}
    {matches?.length ? <p className="mt-2 text-xs text-muted-foreground">
      {zh ? "以下为候选片段，适用条件可能不同。点击文件名核对原件。" : "These passages may have different conditions. Select a file to check the original."}
    </p> : null}
    <ol className="mt-3 divide-y">
      {matches?.map((match) => <li key={match.citation.citation_id} className="min-w-0 py-3">
        <MarkdownMath className="break-words text-sm leading-6">{match.content}</MarkdownMath>
        <KnowledgeCitationPreview citation={match.citation} />
      </li>)}
    </ol>
    </> : null}
  </section>;
}
