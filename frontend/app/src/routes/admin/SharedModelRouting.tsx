import { useEffect, useRef, useState } from "react";
import { ArrowDown, ArrowUp } from "lucide-react";
import type { PublishedModel } from "@/api/adminSharedKeys";
import { Button } from "@/components/ui/Button";
import { Card } from "@/components/ui/Card";

export function SharedModelRouting({ models, locked, edit, demo = false }: {
  models: PublishedModel[];
  locked: boolean;
  edit: (model: PublishedModel) => void;
  demo?: boolean;
}) {
  const title = demo ? "Demo 可见共享模型" : "用户可见共享模型";
  return <Card className="overflow-hidden p-0" role="region" aria-label={title}>
    <h2 className="p-4 font-semibold">{title}</h2>
    {models.length ? <table className="w-full table-fixed border-t text-left text-sm">
      <thead className="bg-muted text-muted-foreground">
        <tr>
          <th scope="col" className="w-2/5 px-4 py-2 font-medium">模型名称</th>
          <th scope="col" className="px-2 py-2 font-medium">开放状态</th>
          <th scope="col" className="w-[105px] px-2 py-2 font-medium sm:w-[155px]">调度顺序</th>
        </tr>
      </thead>
      <tbody>
        {models.map(model => <tr key={model.id} className="border-t">
          <th scope="row" className="break-all px-4 py-3 font-semibold">{model.public_name}</th>
          <td className="px-2 py-3">
            <span className={model.visible ? "text-emerald-700 dark:text-emerald-400" : "text-muted-foreground"}>
              {model.visible ? "已开放" : "未显示"}
            </span>
            <p className="text-xs text-muted-foreground">{model.sources.filter(source => source.available).length} 个可用来源</p>
          </td>
          <td className="px-2 py-3">
            <Button variant="ghost" className="h-auto px-1 text-sm" disabled={locked}
              aria-label={`设置 ${model.public_name} 的来源顺序`} onClick={() => edit(model)}>调整顺序</Button>
            <p className="text-xs text-muted-foreground">{model.custom_order ? "此模型独立排序" : "沿用全局设置"}</p>
          </td>
        </tr>)}
      </tbody>
    </table> : <p className="px-4 pb-4 text-sm text-muted-foreground">尚未配置共享模型。</p>}
  </Card>;
}

export function ModelOrderEditor({ model, busy, save, cancel }: {
  model: PublishedModel;
  busy: boolean;
  save: (ids: string[] | null) => void;
  cancel: () => void;
}) {
  const [sources, setSources] = useState(model.sources);
  const heading = useRef<HTMLHeadingElement>(null);
  useEffect(() => { heading.current?.focus(); }, []);
  const changed = sources.some((source, index) => source.key_id !== model.sources[index]?.key_id);
  function move(index: number, delta: number) {
    const ordered = [...sources];
    [ordered[index], ordered[index + delta]] = [ordered[index + delta]!, ordered[index]!];
    setSources(ordered);
  }
  return <Card role="region" aria-label={`来源顺序 · ${model.public_name}`} className="grid gap-3">
    <h2 ref={heading} tabIndex={-1} className="break-all font-semibold">{model.public_name} 的来源顺序</h2>
    <p className="text-sm text-muted-foreground">先按用户选择的推理强度筛选，再按此顺序调用可用来源。</p>
    <ol className="divide-y rounded-md border">
      {sources.map((source, index) => <li key={source.key_id} className="flex flex-wrap items-center justify-between gap-2 p-3">
        <div className="min-w-0 break-all text-sm">
          <p className="font-semibold">{index + 1}. {source.label}</p>
          <p className="text-muted-foreground">{source.connection_label} · {source.models.join("、")}</p>
          <p className="text-xs text-muted-foreground">
            {source.available ? (source.efforts.length ? "教师可选推理强度" : "教师使用默认强度") : "当前不可用"}
          </p>
        </div>
        <div className="flex gap-1">
          <Button variant="secondary" disabled={busy || index === 0} aria-label={`上移第 ${index + 1} 个来源`} onClick={() => move(index, -1)}>
            <ArrowUp aria-hidden="true" className="h-4 w-4" /> 上移
          </Button>
          <Button variant="secondary" disabled={busy || index === sources.length - 1} aria-label={`下移第 ${index + 1} 个来源`} onClick={() => move(index, 1)}>
            <ArrowDown aria-hidden="true" className="h-4 w-4" /> 下移
          </Button>
        </div>
      </li>)}
    </ol>
    <div className="flex flex-wrap gap-2">
      <Button disabled={busy || (!changed && model.custom_order)} onClick={() => save(sources.map(source => source.key_id))}>保存此模型顺序</Button>
      {model.custom_order && <Button variant="secondary" disabled={busy} onClick={() => save(null)}>恢复全局设置</Button>}
      <Button variant="ghost" disabled={busy} onClick={cancel}>取消</Button>
    </div>
  </Card>;
}
