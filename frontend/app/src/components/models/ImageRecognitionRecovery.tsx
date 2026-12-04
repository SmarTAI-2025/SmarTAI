import { useEffect, useRef, useState } from "react";
import { useLocation, useNavigate } from "react-router-dom";
import { useDraftLeave, type DraftController } from "@/hooks/useDraftLeave";
import { useDraftOwner } from "@/hooks/useDraftProtection";
import { rememberImageReturn, takeImageReturn } from "@/lib/imageRecoveryNavigation";
import { draftErrorCode, draftMessage } from "@/lib/draftMessages";
import { getAPIErrorCode } from "@/api/client";
import type { ExpertConfig } from "@/types";

const imageFailureCodes = new Set(["provider_vision_not_supported", "visual_capability_unavailable", "vision_provider_required", "image_recognition_unconfirmed", "ocr_empty_result"]);
export function needsImageRecovery(error: unknown) { return imageFailureCodes.has(getAPIErrorCode(error) ?? ""); }

// Restore first, then apply the latest explicit choice once. No model request.
export function useImageRecoveryReturn(loaded: boolean, onSelect: (id: string) => void) {
  const location = useLocation();
  const owner = useDraftOwner();
  const applied = useRef<string | null>(null);
  useEffect(() => {
    if (!loaded || applied.current === location.key) return;
    applied.current = location.key;
    const choice = takeImageReturn(owner, location.pathname);
    const model = choice || location.state?.imageRecoveryModel;
    if (typeof model === "string" && model) onSelect(model);
  }, [loaded, location.key, location.pathname, location.state, owner, onSelect]);
}

export function ImageRecognitionRecovery({ error, expert, returnTo, controller, isCurrent, locale }: {
  error: unknown; expert?: ExpertConfig; returnTo: string; controller: () => DraftController;
  isCurrent: () => boolean; locale: "zh-CN" | "en-US";
}) {
  const navigate = useNavigate();
  const leave = useDraftLeave();
  const owner = useDraftOwner();
  const busy = useRef(false);
  const [saving, setSaving] = useState(false);
  const [saveError, setSaveError] = useState<string | null>(null);
  const [dismissed, setDismissed] = useState(false);
  useEffect(() => setDismissed(false), [error]);
  if (!needsImageRecovery(error) || dismissed) return null;
  const zh = locale === "zh-CN";
  const code = getAPIErrorCode(error);
  const poorRead = code === "image_recognition_unconfirmed" || code === "ocr_empty_result";
  async function saveAndGo(mode: "verify" | "change") {
    if (busy.current || leave.saving) return;
    busy.current = true; setSaving(true); setSaveError(null);
    try {
      const original = controller();
      await leave.save([original.id]);
      const current = controller();
      if (!isCurrent() || current.id !== original.id || current.dirty || current.busy || current.savedAt === null) throw new Error("changedDuringSave");
      const params = new URLSearchParams({ returnTo, imageRecovery: "1", mode });
      if (expert) params.set("providerId", expert.provider_id);
      rememberImageReturn(owner, returnTo, expert?.provider_id ?? "");
      navigate(`/settings/byok?${params}`);
    } catch (failure) {
      setSaveError(draftErrorCode(failure));
    } finally { busy.current = false; setSaving(false); }
  }
  return <div role="alert" className="mt-4 rounded-lg border border-amber-300 bg-card p-4 text-sm">
    <p>{poorRead
      ? (zh ? "本次未能读清图片内容。请换清晰文件或换模型后继续。离开前会暂存文件和填写内容，返回后无需重新上传。" : "The image could not be read clearly. Try a clearer file or another model. Files and fields will be saved before leaving.")
      : code === "provider_vision_not_supported"
        ? (zh ? "当前模型配置未能接受这次图片输入。可以用当前模型直接重试，也可以更换模型。离开前会暂存文件和填写内容，返回后无需重新上传。" : "The selected model configuration could not accept this image input. Retry with this model or choose another. Files and fields will be saved before leaving.")
        : (zh ? "当前文件需要图片识别，暂时无法确认所选模型能否处理图片。你可以验证图片能力，或更换模型后继续。离开前会暂存文件和填写内容，返回后无需重新上传。" : "This file needs image recognition; image support is uncertain. Verify or change models. Files and fields will be saved before leaving.")}</p>
    <div className="mt-3 flex flex-wrap gap-2">
      <button type="button" disabled={saving || leave.saving} onClick={() => void saveAndGo("verify")} className="rounded border px-3 py-2">{zh ? "暂存并去验证" : "Save and verify"}</button>
      <button type="button" disabled={saving || leave.saving} onClick={() => void saveAndGo("change")} className="rounded border px-3 py-2">{zh ? "暂存并更换模型" : "Save and change model"}</button>
      <button type="button" disabled={saving} onClick={() => setDismissed(true)} className="rounded border px-3 py-2">{zh ? "留在当前页" : "Stay here"}</button>
    </div>
    {saving ? <p role="status">{zh ? "正在暂存…" : "Saving…"}</p> : null}
    {saveError ? <p className="mt-2 text-danger">{draftMessage(saveError, locale)}</p> : null}
  </div>;
}
