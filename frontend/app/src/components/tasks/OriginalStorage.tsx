import { useMutation, useQuery, useQueryClient } from "@tanstack/react-query";
import { HardDrive, Trash2, X } from "lucide-react";
import { useRef, useState } from "react";
import { deleteJSON, getAPIErrorCode, getJSON } from "@/api/client";
import { Button } from "@/components/ui/Button";
import { useI18n } from "@/i18n/I18nProvider";

const path = "/tasks/source-storage/originals";
type Files = { usage: { used_bytes: number; limit_bytes: number }; files: { id: string; name: string; bytes: number; created_at: number }[] };
const size = (bytes: number) => bytes < 1024 ** 2 ? Math.ceil(bytes / 1024) + " KB" : (bytes / 1024 ** 2).toFixed(1) + " MB";

export function OriginalStorage({ compact = false }: { compact?: boolean }) {
  const zh = useI18n().locale === "zh-CN";
  const client = useQueryClient();
  const dialog = useRef<HTMLDialogElement>(null);
  const [open, setOpen] = useState(false);
  const { data, isError } = useQuery({ queryKey: ["source-storage", "originals"], queryFn: () => getJSON<Files>(path), enabled: open });
  const clean = useMutation({
    mutationFn: (id: string) => deleteJSON(path + "/" + encodeURIComponent(id)),
    onSuccess: () => client.invalidateQueries({ queryKey: ["source-storage"] }),
  });
  const label = zh ? "管理原件" : "Manage originals";
  return <>
    <Button variant="secondary" className={compact ? "max-sm:px-2" : undefined} aria-label={label} title={label} onClick={() => { setOpen(true); dialog.current?.showModal(); }}>
      <HardDrive size={16} />{!compact && label}
    </Button>
    <dialog ref={dialog} aria-label={label} onClose={() => setOpen(false)} className="m-auto max-h-[80vh] w-[calc(100%-2rem)] max-w-xl rounded-xl border bg-card p-6 text-foreground shadow-xl backdrop:bg-slate-950/35">
      <div className="flex items-center justify-between"><h2 className="text-lg font-semibold">{label}</h2>
        <Button aria-label={zh ? "关闭" : "Close"} variant="ghost" onClick={() => dialog.current?.close()}><X size={18} /></Button></div>
      {data && <p className="mt-2 text-sm font-semibold">{size(data.usage.used_bytes)} / {size(data.usage.limit_bytes)}</p>}
      <p className="my-3 text-sm leading-6 text-muted-foreground">{zh ? "批改完成后保留原件。空间不足时，请清理自己上传的文件。清理后师生双方都无法再查看原件，已保存的作答和成绩不受影响。" : "Originals are kept after grading. Remove your own uploads to free space. Both sides lose access to removed originals. Saved answers and scores remain."}</p>
      {(isError || clean.isError) && <p className="text-sm text-danger" role="alert">{getAPIErrorCode(clean.error) === "submission_in_progress" ? (zh ? "提交前需要保留原件。" : "Keep the original until submission.") : (zh ? "暂时无法完成，请稍后再试。" : "Please try again later.")}</p>}
      {data?.files.length === 0 && <p className="border-t pt-4 text-sm">{zh ? "暂无原件" : "No originals"}</p>}
      {data?.files.map(file => <div key={file.id} className="flex items-center justify-between gap-3 border-t py-3 text-sm">
        <div className="min-w-0"><p className="break-all">{file.name}</p><p className="text-xs text-muted-foreground">{new Date(file.created_at * 1000).toLocaleString()} · {size(file.bytes)}</p></div>
        <Button variant="ghost" disabled={clean.isPending} className="shrink-0 text-danger" onClick={() => {
          if (window.confirm((zh ? "永久清理这份原件？所有引用此文件的页面都将无法查看，且无法恢复。\n" : "Permanently remove this original from all linked pages?\n") + file.name)) clean.mutate(file.id);
        }}><Trash2 size={14} />{zh ? "清理" : "Remove"}</Button>
      </div>)}
    </dialog>
  </>;
}
