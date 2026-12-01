import { useId, useState } from "react";
import { ChevronDown } from "lucide-react";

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
  return <div className="grid gap-1 text-xs font-semibold text-muted-foreground">
    <label htmlFor={id}>{zh ? "样例序号" : "Case number"}</label>
    <div className="relative flex h-9 w-24 items-center rounded-md border bg-card text-sm text-foreground focus-within:ring-2 focus-within:ring-ring">
      <input id={id} type="text" inputMode="numeric" autoComplete="off"
        className="h-full min-w-0 flex-1 rounded-l-md bg-transparent pl-3 outline-none"
        value={draft ?? String(value)} onFocus={event => event.currentTarget.select()} onBlur={() => setDraft(null)}
        onChange={event => {
          const text = event.target.value;
          setDraft(text);
          const option = options.find(item => String(item.number) === text.trim());
          if (option) onChange(option.number);
        }} onKeyDown={event => {
          if (event.key === "Enter" || event.key === "Escape") {
            event.preventDefault();
            event.currentTarget.blur();
          }
        }} />
      <span className="relative flex h-full w-8 shrink-0 items-center justify-center">
        <ChevronDown aria-hidden="true" className="size-4" />
        <select aria-label={zh ? "选择样例" : "Select case"} value={value}
          className="absolute inset-0 h-full w-full cursor-pointer opacity-0"
          onChange={event => { setDraft(null); onChange(Number(event.target.value)); }}>
          {options.map(option => <option key={option.number} value={option.number}>
            {option.number}{option.label ? ` · ${option.label}` : ""}
          </option>)}
        </select>
      </span>
    </div>
  </div>;
}
