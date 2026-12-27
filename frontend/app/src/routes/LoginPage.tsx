import { useDraftProtection } from "@/hooks/useDraftProtection";
import { FileCheck2, Loader2 } from "lucide-react";
import { useRef, useState, type FormEvent } from "react";
import { Link, useLocation, useNavigate } from "react-router-dom";
import { useQueryClient } from "@tanstack/react-query";
import { clearAuthToken, normalizeAPIError } from "@/api/client";
import { useLogin } from "@/api/hooks";
import { authKeys } from "@/api/hooks/keys";
import {
  AuthCard,
  AuthError,
  AuthFrame,
  AuthPasswordInput,
} from "@/components/auth/AuthFrame";
import { Button } from "@/components/ui/Button";
import { Field } from "@/components/ui/Field";
import { Input } from "@/components/ui/Input";
import { useI18n } from "@/i18n/I18nProvider";
import { localizedAuthError } from "@/lib/authErrors";

export function LoginPage({ admin = false, student = false }: { admin?: boolean; student?: boolean }) {
  const navigate = useNavigate();
  const location = useLocation();
  const queryClient = useQueryClient();
  const { locale } = useI18n();
  const zh = locale === "zh-CN";
  const login = useLogin();
  const submitting = useRef(false);
  const [loginType, setLoginType] = useState<"username" | "email">("username");
  const [username, setUsername] = useState("");
  const [email, setEmail] = useState("");
  const [password, setPassword] = useState("");
  const [formError, setFormError] = useState<string | null>(null);
  const inputProtection = useDraftProtection({ scope: student ? "credential:StudentLoginPage" : "credential:LoginPage", value: { username, email, password }, baseline: { username: "", email: "", password: "" }, secret: true, onRestore: (draft) => { setUsername(draft.username); setEmail(draft.email); setPassword(draft.password); } });
  const [stateErrorDismissed, setStateErrorDismissed] = useState(false);
  const stateError = getAuthStateError(location.state);
  const visibleError =
    formError ??
    (!stateErrorDismissed && stateError ? localizedSessionError(stateError, locale) : null);

  async function handleSubmit(event: FormEvent<HTMLFormElement>) {
    event.preventDefault();
    if (submitting.current || login.isPending) return;
    setFormError(null);
    setStateErrorDismissed(true);
    const identity = (loginType === "email" ? email : username).trim();
    if (!identity || !password) {
      setFormError(
        loginType === "email"
          ? (zh ? "请输入邮箱和密码。" : "Enter your email and password.")
          : (zh ? "请输入用户名和密码。" : "Enter your username and password."),
      );
      return;
    }

    submitting.current = true;
    try {
      const user = await login.mutateAsync({
        ...(student && { account_type: "student" }),
        ...(loginType === "email" ? { login_type: "email", email: identity } : { username: identity }),
        password,
      });

      if (student ? user.role !== "student" : (admin && user.role !== "admin") || (user.role !== "teacher" && user.role !== "admin")) {
        clearAuthToken();
        queryClient.clear();
        setPassword("");
        setFormError(
          zh
            ? (admin ? "此入口仅供管理员使用，请更换账号。" : "当前工作台仅开放教师端，请使用教师账号登录。")
            : (admin ? "This entrance is for administrators. Sign in with an administrator account." : "This workspace is currently for teachers. Sign in with a teacher account."),
        );
        return;
      }

      if (user.role === "admin") {
        queryClient.removeQueries({ predicate: (query) => query.queryKey[0] !== authKeys.me[0] });
        const adminUrl = import.meta.env.VITE_SMARTAI_ADMIN_URL?.trim();
        if (!admin) {
          clearAuthToken(); queryClient.clear(); setPassword("");
          if (adminUrl) window.location.assign(adminUrl);
          else setFormError(zh ? "请通过私有管理站点登录；如需地址，请联系管理员。" : "Sign in through the private admin site. Contact your administrator for its address.");
        } else {
          const returned = safeReturnPath(location.state);
          navigate(returned === "/maintenance" || returned === "/admin" || returned.startsWith("/admin/") ? returned : "/admin", { replace: true });
        }
        return;
      }

      queryClient.removeQueries({
        predicate: (query) => query.queryKey[0] !== authKeys.me[0],
      });
      await inputProtection.clear();
      navigate(student ? "/student" : safeReturnPath(location.state), { replace: true });
    } catch (error) {
      setPassword("");
      setFormError(admin && normalizeAPIError(error).status === 403
        ? (zh ? "无法访问私有管理端，请使用启用的管理员账号。" : "Access to private administration was denied. Sign in with an active administrator account.")
        : localizedAuthError(error, locale, "login", loginType));
    } finally {
      submitting.current = false;
    }
  }

  return (
    <AuthFrame>
      <AuthCard>
        <div className="flex items-center gap-3">
          <span className="inline-flex h-10 w-10 items-center justify-center rounded-[10px] bg-blue-50 text-primary dark:bg-blue-950/50">
            <FileCheck2 aria-hidden="true" size={21} />
          </span>
          <div>
            <p className="text-xs font-semibold text-primary">
              {admin ? "管理员登录" : student ? (zh ? "学生端" : "Student") : zh ? "教师端" : "Teacher workspace"}
            </p>
            <p className="mt-0.5 text-xs text-muted-foreground">
              {admin ? "账号管理 · 运行监控 · 操作审计" : student ? (zh ? "查看题目 · 提交作答 · 查看反馈" : "Questions · Submissions · Feedback") : zh ? "题目 · 作答 · 复核 · 分析" : "Questions · Submissions · Review · Insights"}
            </p>
          </div>
          {!admin && <Link className="ml-auto shrink-0 rounded-md border px-3 py-2 text-sm font-medium text-primary hover:bg-muted"
            to={student ? "/login" : "/student/login"}>
            {student ? (zh ? "教师登录" : "Teacher sign-in") : (zh ? "学生登录" : "Student sign-in")}
          </Link>}
        </div>

        <h1 className="mt-5 text-[27px] font-semibold tracking-[-0.025em]">
          {admin ? "SmarTAI 管理端" : student ? (zh ? "SmarTAI 学生作业" : "SmarTAI Assignments") : zh ? "SmarTAI 智能批改工作台" : "SmarTAI Intelligent Grading Workspace"}
        </h1>
        <p className="mt-2 text-sm leading-6 text-muted-foreground">
          {admin ? "登录后处理必要的账号管理，查看平台运行与使用情况。" : student ? (zh ? "使用学生账号登录，输入老师提供的作业码。" : "Sign in as a student and enter the code from your teacher.") : zh
            ? "登录后继续处理批改任务、教师复核与结果分析。"
            : "Sign in to continue grading tasks, teacher review, and results analysis."}
        </p>

        <form className="mt-7 grid gap-4" onSubmit={handleSubmit}>
          <fieldset disabled={login.isPending} className="flex gap-1 rounded-md bg-muted p-1">
            <legend className="sr-only">{zh ? "登录方式" : "Sign-in method"}</legend>
            {(["username", "email"] as const).map((mode) => (
              <label key={mode} className={`flex-1 cursor-pointer rounded px-3 py-2 text-center text-sm font-medium focus-within:ring-2 focus-within:ring-ring ${loginType === mode ? "bg-card text-primary shadow-sm" : "text-muted-foreground"}`}>
                <input
                  className="sr-only"
                  type="radio"
                  name="login-type"
                  value={mode}
                  checked={loginType === mode}
                  onChange={() => {
                    if (submitting.current) return;
                    setLoginType(mode);
                    setPassword("");
                    setFormError(null);
                  }}
                />
                {mode === "username" ? (zh ? "用户名登录" : "Username") : (zh ? "邮箱登录" : "Email")}
              </label>
            ))}
          </fieldset>
          <Field label={loginType === "email" ? (zh ? "邮箱" : "Email") : (zh ? "用户名" : "Username")}>
            <Input
              key={loginType}
              aria-label={loginType === "email" ? (zh ? "邮箱" : "Email") : (zh ? "用户名" : "Username")}
              className="h-11 w-full"
              autoComplete="username"
              type={loginType === "email" ? "email" : "text"}
              maxLength={loginType === "email" ? 320 : 128}
              autoFocus
              disabled={login.isPending}
              onChange={(event) => loginType === "email" ? setEmail(event.target.value) : setUsername(event.target.value)}
              placeholder={loginType === "email" ? (zh ? "输入邮箱" : "Enter email") : (zh ? "输入用户名" : "Enter username")}
              required
              value={loginType === "email" ? email : username}
            />
          </Field>
          <Field label={zh ? "密码" : "Password"}>
            <AuthPasswordInput
              autoComplete="current-password"
              disabled={login.isPending}
              onChange={(event) => setPassword(event.target.value)}
              placeholder={zh ? "输入密码" : "Enter password"}
              value={password}
              showLabel={zh ? "显示密码" : "Show password"}
              hideLabel={zh ? "隐藏密码" : "Hide password"}
            />
          </Field>
          <div className="-mt-1 text-right text-sm">
            <Link className="font-semibold text-primary hover:underline" to={student ? "/forgot-password?as=student" : "/forgot-password"}>
              {zh ? "忘记密码" : "Forgot password"}
            </Link>
          </div>
          {visibleError ? <AuthError message={visibleError} /> : null}
          <Button type="submit" className="mt-1 h-11 w-full" disabled={login.isPending}>
            {login.isPending ? <Loader2 aria-hidden="true" className="animate-spin" size={16} /> : null}
            {login.isPending ? (zh ? "正在登录…" : "Signing in…") : zh ? "登录" : "Sign in"}
          </Button>
        </form>

        {!admin && <div className="mt-6 border-t pt-5 text-center text-sm text-muted-foreground">
          {zh ? "还没有账号？" : "Need an account?"}{" "}
          <Link
            className="font-semibold text-primary outline-none hover:underline focus-visible:rounded focus-visible:ring-2 focus-visible:ring-ring"
            to={student ? "/register?as=student" : "/register"}
          >
            {zh ? "邮箱验证注册" : "Register with email verification"}
          </Link>
        </div>}
      </AuthCard>
    </AuthFrame>
  );
}

function getAuthStateError(state: unknown): string | null {
  return state && typeof state === "object" && "authError" in state
    ? String(state.authError)
    : null;
}

function localizedSessionError(value: string, locale: "zh-CN" | "en-US") {
  if (locale === "zh-CN") return value;
  if (value.includes("过期")) return "Your session expired. Sign in again.";
  if (value.includes("教师")) return "This workspace is currently available to teachers only.";
  return "Sign in again to continue.";
}

function safeReturnPath(state: unknown): string {
  if (!state || typeof state !== "object" || !("from" in state)) return "/dashboard";
  const from = String(state.from);
  try {
    const parsed = new URL(from, window.location.origin);
    if (
      parsed.origin !== window.location.origin ||
      parsed.pathname === "/login" ||
      parsed.pathname === "/register" ||
      parsed.pathname === "/"
    ) {
      return "/dashboard";
    }
    return `${parsed.pathname}${parsed.search}${parsed.hash}`;
  } catch {
    return "/dashboard";
  }
}
