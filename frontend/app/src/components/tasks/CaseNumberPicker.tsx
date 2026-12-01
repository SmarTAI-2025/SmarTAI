import { useId, useState } from "react";

interface CaseOption {
  number: number;
  label: string;
}

export function CaseNumberPicker({ locale, options, value, onChange }: {
  locale: string;
  options: CaseOption[];
  value: number;
  onChange: (number: number) => void;
}) {
  const id = useId();
  const [draft, setDraft] = useState<string | null>(null);
  const zh = locale === "zh-CN";
  return <label className="grid gap-1 text-xs font-semibold text-muted-foreground">
    {zh ? "样例序号" : "Case number"}
    <input list={id} inputMode="numeric" autoComplete="off"
      className="h-9 w-32 rounded-md border bg-card px-3 text-sm text-foreground focus-visible:outline-primary"
      value={draft ?? String(value)} placeholder={String(value)}
      onFocus={() => setDraft("")} onBlur={() => setDraft(null)}
      onChange={event => {
        const text = event.target.value;
        setDraft(text);
        const option = options.find(item => String(item.number) === text.trim());
        if (option) onChange(option.number);
      }} onKeyDown={event => {
        if (event.key === "Escape") event.currentTarget.blur();
      }} />
    <datalist id={id}>{options.map(item =>
      <option key={item.number} value={item.number} label={item.label} />
    )}</datalist>
  </label>;
}
