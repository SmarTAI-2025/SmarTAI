import { FileSearch } from "lucide-react";
import { useEffect, useState } from "react";
import { getBlob, getJSON, type AuthAwareRequestConfig } from "@/api/client";
import { useFrontierWorkspace } from "@/lib/frontierContext";
import { useI18n } from "@/i18n/I18nProvider";
import { inferSourcePreviewKind } from "@/lib/sourcePreview";
import { OriginalFilePreviewPanel } from "@/components/tasks/OriginalFilePreviewPanel";
import { citationNeedsReview, type KnowledgeCitation } from "@/types/knowledgeCitation";

export function KnowledgeCitationPreview({ citation, resultPath }: { citation: KnowledgeCitation; resultPath?: string }) {
  const frontier = useFrontierWorkspace();
  const { locale, t } = useI18n();
  const [open, setOpen] = useState(false);
  const [attempt, setAttempt] = useState(0);
  const [url, setUrl] = useState<string | null>(null);
  const [text, setText] = useState<string | null>(null);
  const [failed, setFailed] = useState(false);
  const [downloading, setDownloading] = useState(false);
  const kind = inferSourcePreviewKind(citation.original_name);
  const root = resultPath ?? `/knowledge/documents/${encodeURIComponent(citation.document_id)}`;
  const endpoint = `${root}/citations/${encodeURIComponent(citation.chunk_id)}`;
  const unit = locale === "zh-CN" ? ({ page: "页", section: "段", slide: "幻灯片" }[citation.unit ?? ""] ?? citation.unit)
    : citation.unit === "page" ? "p." : citation.unit;
  async function downloadOriginal() {
    setDownloading(true); setFailed(false);
    try {
      const blob = await getBlob(`${endpoint}/download`, { _authScope: frontier ? "frontier" : "teacher" } as AuthAwareRequestConfig);
      const anchor = document.createElement("a");
      const resource = URL.createObjectURL(blob);
      anchor.href = resource; anchor.download = citation.original_name;
      anchor.click();
      window.setTimeout(() => URL.revokeObjectURL(resource), 1000);
    } catch { setFailed(true); }
    finally { setDownloading(false); }
  }
  useEffect(() => {
    if (!open) return;
    const controller = new AbortController();
    let resource: string | null = null;
    setUrl(null); setText(null); setFailed(false);
    void (async () => {
      const evidence = await getJSON<{ content: string; content_version: string; source_sha256: string }>(
        endpoint, { signal: controller.signal, _authScope: frontier ? "frontier" : "teacher" } as AuthAwareRequestConfig);
      if (evidence.content_version !== citation.content_version || evidence.source_sha256 !== citation.source_sha256) throw new Error("Citation version unavailable");
      if (controller.signal.aborted) return;
      setText(evidence.content);
      if (kind !== "unsupported") {
        const blob = await getBlob(`${endpoint}/download`, { signal: controller.signal, _authScope: frontier ? "frontier" : "teacher" } as AuthAwareRequestConfig);
        if (controller.signal.aborted) return;
        resource = URL.createObjectURL(blob); setUrl(resource);
      }
    })().catch(() => { if (!controller.signal.aborted) setFailed(true); });
    return () => { controller.abort(); if (resource) URL.revokeObjectURL(resource); };
  }, [frontier, open, attempt, endpoint, citation.content_version, citation.source_sha256, kind]);
  return <div className="min-w-0">
    <button type="button" aria-expanded={open} className="inline-flex max-w-full items-center gap-1 py-1 text-left text-xs text-primary" onClick={() => setOpen(!open)}>
      <FileSearch aria-hidden="true" className="h-4 w-4 shrink-0" /><span className="min-w-0 [overflow-wrap:anywhere]">{citation.original_name}{citation.page_number ? ` · ${unit} ${citation.page_number}` : ""}</span>
    </button>
    {citationNeedsReview(citation) ? <p className="break-words text-xs text-amber-700 dark:text-amber-300">
      {citation.warning_codes?.includes("knowledge_layout_unverified")
        ? (locale === "zh-CN" ? "分栏、表格或上下标可能错位，请对照原件。" : "Columns, tables or exponents may be misread. Check the original.")
        : citation.warning_codes?.includes("knowledge_native_math_unverified")
          ? (locale === "zh-CN" ? "公式取自文件文字层，请点击文件名核对原件。" : "Formulas came from the text layer. Open the file to check them.")
          : (locale === "zh-CN" ? "原文覆盖不完整或识别待核对。" : "Incomplete coverage or unverified recognition.")}
    </p> : null}
    {open ? <div className="mt-2 space-y-2">
      {text && kind === "unsupported" ? <>
        <pre className="whitespace-pre-wrap break-words text-xs leading-5">{text}</pre>
        <button type="button" disabled={downloading} onClick={downloadOriginal} className="text-xs text-primary">
          {locale === "zh-CN" ? "下载原件" : "Download original"}
        </button>
      </> : null}
      {kind !== "unsupported" ? <OriginalFilePreviewPanel descriptor={null} displayName={citation.original_name} previewKind={kind}
        initialPage={citation.unit === "page" ? citation.page_number ?? 1 : 1}
        loadState={failed ? "error" : url ? "ready" : "loading"} errorCode={failed ? "source_preview_load_failed" : null}
        previewUrl={url} t={t} onClose={() => setOpen(false)} onRetry={() => setAttempt((value) => value + 1)} />
        : failed ? <p role="alert">{locale === "zh-CN" ? "引用内容暂不可用" : "Citation unavailable"}</p> : null}
    </div> : null}
  </div>;
}
