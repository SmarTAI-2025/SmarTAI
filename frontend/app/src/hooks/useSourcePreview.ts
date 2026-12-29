import { useCollection } from "@/components/tasks/CollectionContext";
import { useCallback, useEffect, useMemo, useRef, useState } from "react";
import {
  getTaskSourceFiles,
  isSourcePreviewCatalogMismatch,
  loadSourcePreviewFile,
  sourcePreviewErrorCode,
} from "@/api/sourcePreview";
import { inferSourcePreviewKind } from "@/lib/sourcePreview";
import type {
  SourceFileDescriptor,
  SourcePreviewErrorCode,
  SourcePreviewLoadState,
  SourcePreviewTriggerState,
  SourceUnavailableReason,
  TaskSourceFiles,
} from "@/types/sourcePreview";

export function useSourcePreview({
  taskId,
  workflowRevision,
  sourceKind,
  sourceId = null,
  displayName,
  hasFileChoices = false,
  refreshTask,
}: {
  taskId?: string | null;
  workflowRevision?: number | null;
  sourceKind: "problem" | "submission";
  sourceId?: string | null;
  displayName?: string | null;
  hasFileChoices?: boolean;
  refreshTask?: () => Promise<unknown>;
}) {
  const student = useCollection()?.student;
  const [catalogState, setCatalogState] = useState<"idle" | "loading" | "ready" | "error">("idle");
  const [catalog, setCatalog] = useState<TaskSourceFiles | null>(null);
  const [catalogScopeKey, setCatalogScopeKey] = useState<string | null>(null);
  const [catalogErrorCode, setCatalogErrorCode] = useState<SourcePreviewErrorCode | null>(null);
  const [catalogAttempt, setCatalogAttempt] = useState(0);
  const catalogMismatchRecoveryTaskRef = useRef<string | null>(null);
  const refreshTaskRef = useRef(refreshTask);
  const requestedCatalogScopeKey = `${student ? "personal" : "task"}:${taskId ?? "no-task"}:${workflowRevision ?? "unknown-revision"}`;

  useEffect(() => {
    refreshTaskRef.current = refreshTask;
  }, [refreshTask]);

  useEffect(() => {
    let cancelled = false;
    setCatalog(null);
    setCatalogScopeKey(null);
    setCatalogErrorCode(null);
    if (!taskId) {
      catalogMismatchRecoveryTaskRef.current = null;
      setCatalogState("ready");
      return () => {
        cancelled = true;
      };
    }
    if (workflowRevision === null || workflowRevision === undefined) {
      setCatalogState("loading");
      return () => {
        cancelled = true;
      };
    }
    setCatalogState("loading");
    void (student ? getTaskSourceFiles(taskId, workflowRevision, true) : getTaskSourceFiles(taskId, workflowRevision))
      .then((nextCatalog) => {
        if (cancelled) return;
        catalogMismatchRecoveryTaskRef.current = null;
        setCatalog(nextCatalog);
        setCatalogScopeKey(requestedCatalogScopeKey);
        setCatalogState("ready");
      })
      .catch(async (error: unknown) => {
        if (cancelled) return;
        if (
          isSourcePreviewCatalogMismatch(error)
          && catalogMismatchRecoveryTaskRef.current !== taskId
        ) {
          catalogMismatchRecoveryTaskRef.current = taskId;
          try {
            await refreshTaskRef.current?.();
          } catch {
            // The bounded catalog retry below still gets one chance to recover.
          }
          if (cancelled) return;
          setCatalogAttempt((current) => current + 1);
          return;
        }
        setCatalogErrorCode(sourcePreviewErrorCode(error));
        setCatalogState("error");
      });
    return () => {
      cancelled = true;
    };
  }, [student, catalogAttempt, requestedCatalogScopeKey, taskId, workflowRevision]);

  const materialSources = catalog?.task_id === taskId && catalogScopeKey === requestedCatalogScopeKey
    ? catalog?.material_sources : undefined;
  const selectedMaterial = materialSources?.find(item => `${item.role}:${item.source_id ?? item.file_id}` === sourceId)
    ?? materialSources?.find(item => item.role === "problem") ?? materialSources?.[0];
  const multipleFiles = hasFileChoices || (sourceKind === "problem" && (materialSources?.length ?? 0) > 1);
  const descriptor = useMemo<SourceFileDescriptor | null>(() => {
    if (!catalog || catalog.task_id !== taskId || catalogScopeKey !== requestedCatalogScopeKey) return null;
    if (sourceKind === "problem") return selectedMaterial ?? catalog.problem_source;
    if (!sourceId) return null;
    const selected = catalog.submission_sources[sourceId] ?? null;
    return selected?.source_id === sourceId ? selected : null;
  }, [catalog, catalogScopeKey, requestedCatalogScopeKey, sourceId, sourceKind, taskId, selectedMaterial]);

  useEffect(() => {
    if (descriptor?.status !== "processing" && descriptor?.status !== "cleanup_pending") return;
    const timer = window.setTimeout(() => setCatalogAttempt((current) => current + 1), 3_000);
    return () => window.clearTimeout(timer);
  }, [descriptor?.status]);
  const resolvedDisplayName = descriptor?.display_name.trim() || displayName?.trim() || "";
  const previewKind = descriptor?.preview_kind
    ?? inferSourcePreviewKind(resolvedDisplayName, descriptor?.mime_type);
  const catalogUnavailableReason: SourceUnavailableReason | null = catalogState === "error"
    ? catalogErrorCode === "source_preview_storage_unavailable"
      ? "storage_unavailable"
      : catalogErrorCode === "source_preview_not_found"
        ? "missing"
        : null
    : null;
  const unavailableReason: SourceUnavailableReason | null = descriptor?.unavailable_reason
    ?? catalogUnavailableReason
    ?? (catalogState === "ready" && !descriptor
      ? "missing"
      : !resolvedDisplayName && catalogState !== "loading"
        ? "missing"
        : previewKind === "unsupported" && catalogState === "ready"
          ? "unsupported_type"
          : null);
  const triggerState: SourcePreviewTriggerState = catalogState === "loading" || catalogState === "idle"
    ? "processing"
    : catalogState === "error" && resolvedDisplayName
      ? "ready"
      : descriptor?.status === "processing"
        ? "processing"
        : descriptor?.status === "cleanup_pending"
          ? "cleanup_pending"
          : descriptor?.status === "unavailable" || unavailableReason
            ? "unavailable"
            : "ready";
  const sourceKey = `${requestedCatalogScopeKey}:${sourceKind}:${sourceId ?? "no-source"}:${descriptor?.file_id ?? "no-file"}:${descriptor?.status ?? catalogState}:${resolvedDisplayName}:${previewKind}`;
  const [isOpen, setIsOpen] = useState(false);
  const [loadState, setLoadState] = useState<SourcePreviewLoadState>("idle");
  const [errorCode, setErrorCode] = useState<SourcePreviewErrorCode | null>(null);
  const [previewUrl, setPreviewUrl] = useState<string | null>(null);
  const [previewText, setPreviewText] = useState<string | null>(null);
  const [previewStateSourceKey, setPreviewStateSourceKey] = useState<string | null>(null);
  const [attempt, setAttempt] = useState(0);
  const resourceUrlRef = useRef<string | null>(null);
  const openerRef = useRef<HTMLElement | null>(null);

  const releaseResource = useCallback(() => {
    if (!resourceUrlRef.current) return;
    if (typeof URL.revokeObjectURL === "function") URL.revokeObjectURL(resourceUrlRef.current);
    resourceUrlRef.current = null;
  }, []);

  useEffect(() => {
    setAttempt(0);
  }, [sourceKey]);

  useEffect(() => {
    let cancelled = false;
    setPreviewStateSourceKey(sourceKey);
    releaseResource();
    setPreviewUrl(null);
    setPreviewText(null);
    setErrorCode(null);

    if (!isOpen) {
      setLoadState("idle");
      return () => {
        cancelled = true;
      };
    }

    if (catalogState === "loading" || catalogState === "idle") {
      setLoadState("loading");
      return () => {
        cancelled = true;
      };
    }

    if (catalogState === "error") {
      setErrorCode(catalogErrorCode ?? "source_preview_load_failed");
      setLoadState("error");
      return () => {
        cancelled = true;
      };
    }

    if (triggerState !== "ready" || !taskId || !descriptor) {
      setLoadState("idle");
      return () => {
        cancelled = true;
      };
    }

    setLoadState("loading");
    void (student ? loadSourcePreviewFile(taskId, descriptor, true) : loadSourcePreviewFile(taskId, descriptor))
      .then(async (blob) => {
        if (cancelled) return;
        if (descriptor.preview_kind === "text") {
          const text = await blob.text();
          if (cancelled) return;
          setPreviewText(text);
          setLoadState("ready");
          return;
        }
        if (typeof URL.createObjectURL !== "function") throw new Error("object_url_unavailable");
        const url = URL.createObjectURL(blob);
        resourceUrlRef.current = url;
        setPreviewUrl(url);
        setLoadState("ready");
      })
      .catch((error: unknown) => {
        if (cancelled) return;
        const code = sourcePreviewErrorCode(error);
        setErrorCode(code);
        setLoadState("error");
        if (
          code === "source_cleanup_pending"
          || code === "source_unavailable_task_finalized"
          || code === "source_unavailable_missing"
        ) {
          // The catalog was valid when the panel opened, but lifecycle state
          // changed before content arrived. Refresh the descriptor so the
          // trigger becomes non-actionable and cleanup polling continues.
          setCatalogAttempt((current) => current + 1);
        }
      });

    return () => {
      cancelled = true;
      releaseResource();
    };
  }, [student, attempt, catalogErrorCode, catalogState, descriptor, isOpen, releaseResource, sourceKey, taskId, triggerState]);

  useEffect(() => () => releaseResource(), [releaseResource]);

  const storageUnavailable = descriptor?.unavailable_reason === "storage_unavailable";
  const canOpenPanel = multipleFiles || storageUnavailable;
  const openPreview = useCallback(() => {
    if (!canOpenPanel && (triggerState === "unavailable" || triggerState === "cleanup_pending")) return;
    openerRef.current = document.activeElement instanceof HTMLElement ? document.activeElement : null;
    setIsOpen(true);
  }, [triggerState, canOpenPanel]);

  const closePreview = useCallback(() => {
    setIsOpen(false);
    window.requestAnimationFrame(() => openerRef.current?.focus());
  }, []);

  const retryPreview = useCallback(() => {
    if (catalogState === "error" || storageUnavailable) {
      setCatalogAttempt((current) => current + 1);
      return;
    }
    setAttempt((current) => current + 1);
  }, [catalogState, storageUnavailable]);

  const previewStateIsCurrent = previewStateSourceKey === sourceKey;

  return {
    descriptor,
    displayName: resolvedDisplayName,
    previewKind,
    materialSources,
    materialChoiceId: selectedMaterial ? `${selectedMaterial.role}:${selectedMaterial.source_id ?? selectedMaterial.file_id}` : undefined,
    triggerState: canOpenPanel ? "ready" as const : triggerState,
    unavailableReason,
    isOpen,
    loadState: previewStateIsCurrent ? loadState : isOpen ? "loading" : "idle",
    errorCode: previewStateIsCurrent ? errorCode : null,
    previewUrl: previewStateIsCurrent ? previewUrl : null,
    previewText: previewStateIsCurrent ? previewText : null,
    openPreview,
    closePreview,
    retryPreview,
  };
}
