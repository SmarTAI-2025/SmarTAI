import { Check, Inbox } from "lucide-react";
import { useEffect, useState } from "react";
import { Link, Navigate } from "react-router-dom";
import { AuthCard, AuthFrame } from "@/components/auth/AuthFrame";
import { useI18n } from "@/i18n/I18nProvider";
import {
  clearPasswordResetRequestMarker,
  readPasswordResetRequestMarker,
} from "@/lib/passwordResetRequestFlow";

export function PasswordResetCheckEmailPage() {
  const { locale } = useI18n();
  const zh = locale === "zh-CN";
  const [now, setNow] = useState(Date.now());
  const marker = readPasswordResetRequestMarker(now);
  const expiresAt = marker?.expiresAt;
  useEffect(() => {
    if (!expiresAt) return undefined;
    const timer = window.setTimeout(
      () => setNow(Date.now()),
      Math.max(0, expiresAt - Date.now()),
    );
    return () => window.clearTimeout(timer);
  }, [expiresAt]);
  if (!marker) return <Navigate to={new URLSearchParams(window.location.search).get("as") === "student" ? "/forgot-password?as=student" : "/forgot-password"} replace />;
  return (
    <AuthFrame>
      <AuthCard>
        <div className="flex items-center gap-3">
          <span className="inline-flex h-10 w-10 items-center justify-center rounded-[10px] bg-blue-50 text-primary dark:bg-blue-950/50">
            <Inbox aria-hidden="true" size={21} />
          </span>
          <div>
            <p className="text-xs font-semibold text-primary">{zh ? "检查邮箱" : "Check your email"}</p>
            <p className="mt-0.5 text-xs text-muted-foreground">{zh ? "检查你的邮箱" : "Check your email"}</p>
          </div>
        </div>
        <h1 className="mt-5 text-[27px] font-semibold">{zh ? "重置请求已受理" : "Reset request accepted"}</h1>
        <p className="mt-2 text-sm leading-6 text-muted-foreground">
          {zh
            ? "如果该邮箱符合条件，你会收到重置邮件。请检查收件箱和垃圾邮件。"
            : "If the address is eligible, you will receive a reset email. Check your inbox and spam folder."}
        </p>
        <div className="mt-5 rounded-[10px] border bg-muted/30 p-4">
          <ol className="grid gap-3 text-sm leading-6">
            {[
              zh ? "请在链接到期前完成重置。" : "Reset your password before the link expires.",
              zh ? "只使用最新一封邮件中的链接。" : "Use only the link in the newest email.",
              zh ? "没有看到时，请检查垃圾邮件和推广分类。" : "Check spam and promotions if it is missing.",
            ].map((item) => (
              <li key={item} className="flex gap-2.5">
                <span className="mt-0.5 inline-flex h-5 w-5 shrink-0 items-center justify-center rounded-full bg-primary/10 text-primary">
                  <Check aria-hidden="true" size={12} strokeWidth={3} />
                </span>
                <span>{item}</span>
              </li>
            ))}
          </ol>
        </div>
        <div className="mt-6 grid gap-3">
          <Link
            className="inline-flex h-11 w-full items-center justify-center rounded-md border bg-card px-3 text-sm font-medium text-foreground hover:bg-muted"
            to={new URLSearchParams(window.location.search).get("as") === "student" ? "/forgot-password?as=student" : "/forgot-password"}
            onClick={clearPasswordResetRequestMarker}
          >
            {zh ? "重新申请" : "Request again"}
          </Link>
          <Link
            className="text-center text-sm font-semibold text-primary hover:underline"
            to={new URLSearchParams(window.location.search).get("as") === "student" ? "/student/login" : "/login"}
            onClick={clearPasswordResetRequestMarker}
          >
            {zh ? "返回登录" : "Back to sign in"}
          </Link>
        </div>
      </AuthCard>
    </AuthFrame>
  );
}
