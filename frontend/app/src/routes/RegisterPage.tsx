import { useDraftProtection } from "@/hooks/useDraftProtection";
import { Loader2, MailCheck } from "lucide-react";
import { useEffect, useLayoutEffect, useRef, useState, type FormEvent } from "react";
import { Link, useNavigate } from "react-router-dom";
import { useRequestRegistration } from "@/api/hooks";
import { checkRegistrationUsername } from "@/api/auth";
import { getAPIErrorCode, getJSON } from "@/api/client";
import { RegistrationDomainDialog } from "@/components/auth/RegistrationDomainDialog";
import { AuthFlowHeader } from "@/components/auth/AuthFlowHeader";
import { AuthCard, AuthError, AuthFrame, AuthPasswordInput } from "@/components/auth/AuthFrame";
import { Button } from "@/components/ui/Button";
import { Field } from "@/components/ui/Field";
import { Input } from "@/components/ui/Input";
import { useI18n } from "@/i18n/I18nProvider";
import { formatCooldown, rateLimitDelay, useRetryCooldown } from "@/hooks/useRetryCooldown";
import { localizedRegistrationRequestError } from "@/lib/authErrors";
import { accountLinks, useStudentEntry } from "@/lib/authNavigation";
import { SUPPORT_EMAIL } from "@/lib/supportContact";
import { createPendingRegistrationFlow, getPendingRegistrationFlowRequestId, savePendingRegistrationFlow } from "@/lib/registrationFlow";

const EMAIL_PATTERN = /^[^\s@]+@[^\s@]+\.[^\s@]+$/;

export function RegisterPage() {
  const navigate = useNavigate();
  const { locale } = useI18n();
  const zh = locale === "zh-CN";
  const [student, setStudent] = useState(useStudentEntry());
  const links = accountLinks(student);
  const requestRegistration = useRequestRegistration();
  const cooldown = useRetryCooldown();
  const submitting = useRef(false);
  const active = useRef(false);
  const [username, setUsername] = useState("");
  const [email, setEmail] = useState("");
  const [password, setPassword] = useState("");
  const [confirmation, setConfirmation] = useState("");
  const [inviteCode, setInviteCode] = useState("");
  const [inviteRequired, setInviteRequired] = useState(true);
  useEffect(() => {
    const abort = new AbortController();
    void getJSON<{ invite_required: boolean }>("/auth/registration-policy", { signal: abort.signal })
      .then(policy => { if (!abort.signal.aborted) setInviteRequired(policy.invite_required !== false); })
      .catch(() => {}); // Keep the verification requirement if the policy is unavailable.
    return () => abort.abort();
  }, []);
  const [formError, setFormError] = useState<string | null>(null);
  const inputProtection = useDraftProtection({ scope: "credential:RegisterPage", value: { username, email, password, confirmation }, baseline: { username: "", email: "", password: "", confirmation: "" }, secret: true, onRestore: (draft) => { setUsername(draft.username); setEmail(draft.email); setPassword(draft.password); setConfirmation(draft.confirmation); } });
  const [domainRejected, setDomainRejected] = useState(false);
  const [usernameCheck, setUsernameCheck] = useState<"idle" | "checking" | "available" | "taken" | "failed">("idle");
  const checkVersion = useRef(0);
  const checkAbort = useRef<AbortController | null>(null);
  const checkedUsername = useRef("");
  const checkRetryAt = useRef(0);
  useLayoutEffect(() => {
    active.current = true;
    return () => { active.current = false; };
  }, []);
  useEffect(() => () => {
    checkVersion.current += 1;
    checkAbort.current?.abort();
  }, []);
  const steps = zh ? ["填写信息", "验证邮箱", "登录使用"] : ["Account details", "Verify email", "Sign in"];

  async function checkUsername() {
    const value = username.trim();
    if (value.length < 3 || value.length > 64 || submitting.current || value === checkedUsername.current || Date.now() < checkRetryAt.current) return;
    checkedUsername.current = value;
    checkAbort.current?.abort();
    const controller = new AbortController();
    checkAbort.current = controller;
    const version = ++checkVersion.current;
    setUsernameCheck("checking");
    try {
      const available = await checkRegistrationUsername(value, controller.signal, student);
      if (version === checkVersion.current) setUsernameCheck(available ? "available" : "taken");
    } catch (error) {
      if (version !== checkVersion.current) return;
      checkedUsername.current = "";
      checkRetryAt.current = Date.now() + rateLimitDelay(error, "registration_rate_limited") * 1000;
      setUsernameCheck("failed");
    }
  }

  async function handleSubmit(event: FormEvent<HTMLFormElement>) {
    event.preventDefault();
    if (!active.current || submitting.current || requestRegistration.isPending || cooldown.active) return;
    setFormError(null);

    const normalizedUsername = username.trim();
    const normalizedEmail = email.trim().toLowerCase();
    const validationError = validateRegistration(
      { username: normalizedUsername, email: normalizedEmail, password, confirmation },
      zh,
    );
    if (validationError) {
      setFormError(validationError);
      return;
    }
    if (inviteRequired && !inviteCode.trim()) {
      setFormError(zh ? "请输入邀请码。" : "Enter an invitation code.");
      return;
    }

    submitting.current = true;
    checkVersion.current += 1;
    checkAbort.current?.abort();
    setUsernameCheck("idle");
    try {
      const response = await requestRegistration.mutateAsync({
        username: normalizedUsername,
        email: normalizedEmail,
        password,
        invite_code: inviteRequired ? inviteCode.trim() : "",
        ...(student && { account_type: "student" }),
      });
      if (!active.current) return;
      const flow = createPendingRegistrationFlow(normalizedEmail, response);
      requestRegistration.reset();
      setPassword("");
      setConfirmation("");
      setUsername("");
      setEmail("");
      setInviteCode("");
      savePendingRegistrationFlow(flow);
      const pendingRequestId = getPendingRegistrationFlowRequestId();
      await inputProtection.clear();
      if (!active.current || getPendingRegistrationFlowRequestId() !== pendingRequestId) return;
      navigate(links.registerCheckEmail, { replace: true });
    } catch (error) {
      if (!active.current) return;
      requestRegistration.reset();
      cooldown.start(rateLimitDelay(error, "registration_rate_limited"));
      setPassword("");
      setConfirmation("");
      const code = getAPIErrorCode(error);
      if (code === "registration_invite_required") setInviteRequired(true);
      if (code === "registration_email_domain_not_allowed") {
        setDomainRejected(true);
      } else {
        setFormError(localizedRegistrationRequestError(error, locale));
        if (code === "registration_username_taken") setUsernameCheck("taken");
      }
    } finally {
      submitting.current = false;
    }
  }

  return (
    <AuthFrame>
      <AuthCard>
        <AuthFlowHeader
          icon={MailCheck}
          eyebrow={zh ? "学校邮箱验证" : "School email verification"}
          title={student ? (zh ? "创建学生账号" : "Create student account") : zh ? "创建教师账号" : "Create teacher account"}
          description={zh
            ? "填写信息后，通过学校邮箱完成验证。"
            : "Complete the form, then verify your university email."}
          steps={steps}
          stepsLabel={zh ? "注册进度" : "Registration progress"}
          currentStep={1}
        />

        <form className="mt-6 grid gap-3.5" onSubmit={handleSubmit}>
          <fieldset disabled={requestRegistration.isPending} className="grid grid-cols-2 gap-1 rounded-md bg-muted p-1">
            <legend className="sr-only">{zh ? "注册身份" : "Account type"}</legend>
            {[false, true].map((asStudent) => (
              <label key={String(asStudent)} className={"cursor-pointer rounded px-3 py-2 text-center text-sm font-medium focus-within:ring-2 focus-within:ring-ring " + (student === asStudent ? "bg-card text-primary shadow-sm" : "text-muted-foreground")}>
                <input className="sr-only" type="radio" name="account-type" checked={student === asStudent}
                  onChange={() => {
                    checkVersion.current++;
                    checkAbort.current?.abort();
                    checkedUsername.current = "";
                    setUsernameCheck("idle");
                    setFormError(null);
                    // The same form stays open. Changing roles must not trigger its draft-leave dialog.
                    window.history.replaceState(window.history.state, "", accountLinks(asStudent).register);
                    setStudent(asStudent);
                  }} />
                {asStudent ? (zh ? "学生" : "Student") : (zh ? "教师" : "Teacher")}
              </label>
            ))}
          </fieldset>
          <p className="-mt-1 text-xs text-muted-foreground">{zh ? "教师和学生账号相互独立，可以使用同一个邮箱分别注册。" : "Teacher and student accounts are separate. You may use the same email for both."}</p>
          <Field label={zh ? "用户名" : "Username"}>
            <Input
              aria-label={zh ? "用户名" : "Username"}
              className="h-11 w-full"
              autoComplete="username"
              disabled={requestRegistration.isPending}
              minLength={3}
              maxLength={64}
              placeholder={zh ? "至少 3 个字符" : "At least 3 characters"}
              required
              value={username}
              aria-describedby="registration-username-status"
              aria-invalid={usernameCheck === "taken" || undefined}
              onBlur={() => void checkUsername()}
              onChange={(event) => {
                checkVersion.current += 1;
                checkAbort.current?.abort();
                checkedUsername.current = "";
                setUsernameCheck("idle");
                setFormError(null);
                setUsername(event.target.value);
              }}
            />
            <p id="registration-username-status" aria-live="polite" className={`mt-1 text-xs leading-5 ${usernameCheck === "taken" ? "text-danger" : "text-muted-foreground"}`}>
              {usernameCheck === "checking" ? (zh ? "正在检查用户名…" : "Checking username…")
                : usernameCheck === "taken" ? (zh ? "该用户名已被使用，请更换" : "This username is already in use. Choose another.")
                  : usernameCheck === "available" ? (zh ? "当前用户名可用，提交时将再次确认。" : "Currently available; checked again on submission.")
                    : usernameCheck === "failed" ? (zh ? "暂时无法检查用户名，可继续填写并提交重试。" : "Unable to check now. Continue and retry on submission.") : null}
            </p>
          </Field>
          <div className="space-y-1.5">
            <Field label={zh ? "学校邮箱" : "School email"}>
              <Input
                aria-label={zh ? "学校邮箱" : "School email"}
                aria-describedby="registration-email-help"
                className="h-11 w-full"
                autoComplete="email"
                disabled={requestRegistration.isPending}
                maxLength={254}
                placeholder={zh ? "输入学校邮箱" : "Enter school email"}
                required
                type="email"
                value={email}
                onChange={(event) => setEmail(event.target.value)}
              />
            </Field>
            <p id="registration-email-help" className="text-xs leading-5 text-muted-foreground">
              {zh ? "学校邮箱暂未开放？请用该邮箱" : "University email restricted? "}
              <a className="text-primary underline underline-offset-2" href={`mailto:${SUPPORT_EMAIL}`}>{zh ? "申请开通" : "Request access"}</a>
              {zh ? "。" : " from that address."}
            </p>
          </div>
          {inviteRequired && <Field label={zh ? "邀请码" : "Invitation code"}>
            <Input
              aria-label={zh ? "邀请码" : "Invitation code"}
              className="h-11 w-full"
              autoComplete="off"
              spellCheck={false}
              disabled={requestRegistration.isPending}
              maxLength={128}
              placeholder={zh ? "输入收到的邀请码" : "Enter your invitation code"}
              required
              value={inviteCode}
              onChange={(event) => setInviteCode(event.target.value)}
            />
          </Field>}
          <div className="grid gap-3.5 sm:grid-cols-2">
            <Field label={zh ? "设置密码" : "Password"}>
              <AuthPasswordInput
                autoComplete="new-password"
                disabled={requestRegistration.isPending}
                minLength={8}
                maxLength={128}
                required
                value={password}
                onChange={(event) => setPassword(event.target.value)}
                showLabel={zh ? "显示密码" : "Show password"}
                hideLabel={zh ? "隐藏密码" : "Hide password"}
              />
            </Field>
            <Field label={zh ? "确认密码" : "Confirm password"}>
              <AuthPasswordInput
                autoComplete="new-password"
                disabled={requestRegistration.isPending}
                minLength={8}
                maxLength={128}
                required
                value={confirmation}
                onChange={(event) => setConfirmation(event.target.value)}
                showLabel={zh ? "显示确认密码" : "Show confirmation password"}
                hideLabel={zh ? "隐藏确认密码" : "Hide confirmation password"}
              />
            </Field>
          </div>
          <p className="text-xs leading-5 text-muted-foreground">
            {zh ? "密码需 8–128 个字符。" : "Use 8–128 characters."}
          </p>
          {formError ? <AuthError message={formError} /> : null}
          <Button type="submit" className="mt-1 h-11 w-full" disabled={requestRegistration.isPending || cooldown.active}>
            {requestRegistration.isPending ? <Loader2 aria-hidden="true" className="animate-spin" size={16} /> : null}
            {requestRegistration.isPending
              ? (zh ? "正在发送…" : "Sending…")
              : cooldown.active
                ? (zh ? `${formatCooldown(cooldown.seconds)} 后可重试` : `Retry in ${formatCooldown(cooldown.seconds)}`)
                : (zh ? "发送验证链接" : "Send verification link")}
          </Button>
        </form>

        <div className="mt-5 border-t pt-5 text-center text-sm text-muted-foreground">
          {zh ? "已有账号？" : "Already have an account?"}{" "}
          <Link className="font-semibold text-primary hover:underline" to={links.login}>
            {zh ? "返回登录" : "Back to sign in"}
          </Link>
        </div>
      </AuthCard>
      {domainRejected ? <RegistrationDomainDialog zh={zh} onClose={() => setDomainRejected(false)} /> : null}
    </AuthFrame>
  );
}

function validateRegistration(
  values: { username: string; email: string; password: string; confirmation: string },
  zh: boolean,
): string | null {
  if (values.username.length < 3) return zh ? "用户名至少需要 3 个字符。" : "Username must contain at least 3 characters.";
  if (values.username.length > 64) return zh ? "用户名不能超过 64 个字符。" : "Username cannot exceed 64 characters.";
  if (!EMAIL_PATTERN.test(values.email) || values.email.length > 254) return zh ? "请输入有效的学校邮箱地址。" : "Enter a valid school email address.";
  if (values.password.length < 8) return zh ? "密码至少需要 8 个字符。" : "Password must contain at least 8 characters.";
  if (values.password.length > 128) return zh ? "密码不能超过 128 个字符。" : "Password cannot exceed 128 characters.";
  if (values.password !== values.confirmation) return zh ? "两次输入的密码不一致。" : "The passwords do not match.";
  return null;
}
