import { getAuthToken } from "@/api/client";
import { useQueryClient } from "@tanstack/react-query";
import { Loader2 } from "lucide-react";
import type { ReactNode } from "react";
import { useEffect, useRef } from "react";
import { Navigate, useLocation } from "react-router-dom";
import { clearAuthToken, normalizeAPIError } from "@/api/client";
import { useCurrentUser } from "@/api/hooks";
import { AuthCard, AuthFrame } from "@/components/auth/AuthFrame";
import { useI18n } from "@/i18n/I18nProvider";
import { useSessionExpired } from "@/lib/sessionExpiry";
import { SessionRestoreError } from "./SessionRestoreError";
import { PageDraftSession } from "@/hooks/usePageDraft";
import { useSessionActivity } from "@/hooks/useSessionActivity";

export function RequireTeacherSession({ children }: { children: ReactNode }) {
  return <RequireWorkspaceSession>{children}</RequireWorkspaceSession>;
}

export function RequireWorkspaceSession({ children, student = false }: { children: ReactNode; student?: boolean }) {
  const currentUser = useCurrentUser();
  const expired = useSessionExpired();
  useSessionActivity(Boolean(currentUser.data) && !expired);
  const location = useLocation();
  const { locale } = useI18n();
  const hadSession = useRef(Boolean(currentUser.data || getAuthToken()));
  useEffect(() => {
    if (currentUser.data) hadSession.current = true;
  }, [currentUser.data]);
  const zh = locale === "zh-CN";
  const returnTo = `${location.pathname}${location.search}${location.hash}`;

  if (!expired && currentUser.isLoading) {
    return (
      <AuthFrame>
        <AuthCard>
          <div
            role="status"
            className="flex items-center justify-center gap-2 py-8 text-sm font-medium text-muted-foreground"
          >
            <Loader2 aria-hidden="true" className="animate-spin text-primary" size={17} />
            {zh ? "正在恢复登录状态…" : "Restoring your session…"}
          </div>
        </AuthCard>
      </AuthFrame>
    );
  }

  if (!expired && currentUser.isError && normalizeAPIError(currentUser.error).status !== 401) {
    return <SessionRestoreError retry={() => void currentUser.refetch()} busy={currentUser.isFetching} />;
  }

  if (expired || currentUser.isError || !currentUser.data) {
    return (
      <ResetSessionAndRedirect
        message={hadSession.current
          ? (zh ? "登录状态已过期，请重新登录。" : "Your session expired. Sign in again.")
          : (zh ? "请登录后继续。" : "Sign in to continue.")}
        returnTo={returnTo}
      />
    );
  }

  if (student && currentUser.data.role !== "student") return <Navigate to="/student/login" replace />;
  if (!student && currentUser.data.role !== "teacher" && currentUser.data.role !== "admin") {
    return (
      <ResetSessionAndRedirect
        message={
          zh
            ? "当前 React 前端仅开放教师端流程，请使用教师账号登录。"
            : "This workspace is currently available to teachers only. Sign in with a teacher account."
        }
        returnTo={returnTo}
      />
    );
  }

  return <PageDraftSession ownerId={currentUser.data.id}>{children}</PageDraftSession>;
}

function ResetSessionAndRedirect({ message, returnTo }: { message: string; returnTo: string }) {
  const queryClient = useQueryClient();

  useEffect(() => {
    clearAuthToken();
    queryClient.clear();
  }, [queryClient]);

  return <Navigate to={returnTo.startsWith("/student") ? "/student/login" : "/login"} replace state={{ authError: message, from: returnTo }} />;
}
