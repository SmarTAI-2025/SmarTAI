import { Check, ClipboardCopy } from "lucide-react";
import { useState } from "react";
import { Button } from "@/components/ui/Button";
import { useI18n } from "@/i18n/I18nProvider";

export function CopyCode({ code, compact = false }: { code: string; compact?: boolean }) {
  const zh = useI18n().locale === "zh-CN";
  const [copied, setCopied] = useState(false);
  const label = copied ? (zh ? "已复制" : "Copied") : (zh ? "复制作业码" : "Copy code");
  return <Button variant={compact ? "ghost" : "primary"} className={compact ? "text-primary" : "h-10"} title={label} aria-label={label} onClick={async () => {
    try {
      await navigator.clipboard.writeText(code);
      setCopied(true);
      window.setTimeout(() => setCopied(false), 2000);
    } catch {
      window.prompt(zh ? "请手动复制作业码" : "Copy this code", code);
    }
  }}>
    {copied ? <Check size={17} /> : <ClipboardCopy size={17} />}{!compact && label}
  </Button>;
}
