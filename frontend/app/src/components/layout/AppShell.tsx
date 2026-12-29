import { modelChoices } from "@/lib/modelPresentation";
import { DraftActions, useDraftLeave } from "@/hooks/useDraftLeave";
import { Menu, X } from "lucide-react";
import { useEffect, useRef, useState } from "react";
import { Link, Outlet, useNavigate } from "react-router-dom";
import { useCurrentUser, useExperts, useLogout } from "@/api/hooks";
import {
  SmarTAINavigationBrand,
  SmarTAIWordmark,
} from "@/components/brand/SmarTAIBrand";
import { AccountMenu } from "@/components/layout/AccountMenu";
import { LanguageToggle } from "@/components/layout/LanguageToggle";
import { ModelStatusMenu } from "@/components/layout/ModelStatusMenu";
import { PrimaryNavigation } from "@/components/layout/PrimaryNavigation";
import { useI18n } from "@/i18n/I18nProvider";
import { useFrontierWorkspace } from "@/lib/frontierContext";
import { FrontierExitLink } from "@/components/auth/FrontierExitLink";

export function AppShell({ studentActions, children }: { studentActions?: React.ReactNode; children?: React.ReactNode } = {}) {
  const personal = !!studentActions;
  const [mobileOpen, setMobileOpen] = useState(false);
  const mobileTriggerRef = useRef<HTMLButtonElement>(null);
  const mobileCloseRef = useRef<HTMLButtonElement>(null);
  const mobilePanelRef = useRef<HTMLElement>(null);
  const { t, locale } = useI18n();
  const currentUser = useCurrentUser();
  const frontier = useFrontierWorkspace();
  const HomeLink = frontier ? FrontierExitLink : Link;
  const expertsQuery = useExperts(!frontier);
  const logout = useLogout();
  const draftLeave = useDraftLeave();
  const navigate = useNavigate();

  useEffect(() => {
    const desktop = window.matchMedia("(min-width: 1024px)");
    const closeOnDesktop = (event: MediaQueryListEvent) => {
      if (event.matches) {
        setMobileOpen(false);
      }
    };

    desktop.addEventListener("change", closeOnDesktop);
    return () => desktop.removeEventListener("change", closeOnDesktop);
  }, []);

  useEffect(() => {
    if (!mobileOpen) {
      return;
    }

    const previousOverflow = document.body.style.overflow;
    document.body.style.overflow = "hidden";
    window.requestAnimationFrame(() => mobileCloseRef.current?.focus());

    function handleKeyDown(event: KeyboardEvent) {
      if (event.key === "Escape") {
        setMobileOpen(false);
        window.requestAnimationFrame(() => mobileTriggerRef.current?.focus());
        return;
      }

      if (event.key === "Tab") {
        const focusable = mobilePanelRef.current?.querySelectorAll<HTMLElement>(
          "a[href], button:not([disabled]), [tabindex]:not([tabindex='-1'])",
        );
        if (!focusable?.length) {
          return;
        }

        const first = focusable[0];
        const last = focusable[focusable.length - 1];
        if (event.shiftKey && document.activeElement === first) {
          event.preventDefault();
          last.focus();
        } else if (!event.shiftKey && document.activeElement === last) {
          event.preventDefault();
          first.focus();
        }
      }
    }

    document.addEventListener("keydown", handleKeyDown);
    return () => {
      document.body.style.overflow = previousOverflow;
      document.removeEventListener("keydown", handleKeyDown);
    };
  }, [mobileOpen]);

  function handleLogout() { draftLeave.request(() => { void performLogout(); }); }

  async function performLogout() {
    try {
      await logout.mutateAsync();
    } finally {
      navigate(personal ? "/student/login" : "/login", { replace: true });
    }
  }

  const experts = modelChoices(expertsQuery.data ?? []);
  const enabledCount = experts.reduce(
    (count, expert) => count + (expert.enabled ? 1 : 0),
    0,
  );

  function closeMobileAndRestoreFocus() {
    setMobileOpen(false);
    window.requestAnimationFrame(() => mobileTriggerRef.current?.focus());
  }

  return (
    <div className="min-h-screen bg-background text-foreground">
      <a
        href="#main-content"
        className="sr-only left-4 top-3 z-[70] rounded-md bg-primary px-3 py-2 text-sm font-semibold text-primary-foreground focus:fixed focus:not-sr-only"
      >
        {t("skipToContent")}
      </a>

      <header className="sticky top-0 z-40 h-[70px] border-b bg-card">
        <div className="mx-auto flex h-full w-full max-w-[1440px] items-center px-5 sm:px-8 xl:px-[42px]">
          <button
            ref={mobileTriggerRef}
            type="button"
            className="mr-3 inline-flex h-9 w-9 shrink-0 items-center justify-center rounded-lg text-muted-foreground outline-none transition-colors hover:bg-muted hover:text-foreground focus-visible:ring-2 focus-visible:ring-ring lg:hidden"
            onClick={() => setMobileOpen(true)}
            aria-label={t("openNavigation")}
            aria-expanded={mobileOpen}
          >
            <Menu aria-hidden="true" size={20} />
          </button>

          <HomeLink
            to={personal ? "/student" : frontier ? "/" : "/dashboard"}
            aria-label={t("appName")}
            className="shrink-0 outline-none focus-visible:rounded focus-visible:ring-2 focus-visible:ring-ring"
          >
            <SmarTAINavigationBrand compact={personal} />
          </HomeLink>

          <PrimaryNavigation personal={personal} className="ml-7 hidden lg:flex" />

          <div className="ml-auto flex min-w-0 items-center gap-1 sm:gap-2">
            {studentActions}
            <LanguageToggle className={personal ? "max-sm:px-1.5" : undefined}/>
            {!frontier && <ModelStatusMenu personal={personal}
              experts={experts}
              enabledCount={enabledCount}
              isLoading={expertsQuery.isLoading}
              isError={expertsQuery.isError}
              isFetching={expertsQuery.isFetching}
              onRetry={() => void expertsQuery.refetch()}
            />}
            {frontier ? <FrontierExitLink to="/login" className="rounded-lg px-3 py-2 text-sm font-semibold text-primary">{locale === "zh-CN" ? "注册/登录" : "Register / Sign in"}</FrontierExitLink> : null}
            {!frontier && currentUser.data ? (
              <AccountMenu
                user={currentUser.data}
                isSigningOut={logout.isPending}
                onSignOut={() => void handleLogout()}
              />
            ) : null}
          </div>
        </div>
      </header>

      {mobileOpen ? (
        <div className="fixed inset-0 z-50 lg:hidden">
          <button
            type="button"
            className="absolute inset-0 bg-slate-950/35"
            aria-label={t("closeNavigation")}
            onClick={closeMobileAndRestoreFocus}
          />
          <aside
            ref={mobilePanelRef}
            role="dialog"
            aria-modal="true"
            aria-label={t("mobileNavigation")}
            className="relative flex h-full w-[min(86vw,320px)] flex-col border-r bg-card shadow-2xl"
          >
            <div className="flex h-[70px] items-center justify-between border-b px-5">
              <HomeLink
                to={personal ? "/student" : frontier ? "/" : "/dashboard"}
                aria-label={t("appName")}
                className="outline-none focus-visible:rounded focus-visible:ring-2 focus-visible:ring-ring"
                onClick={() => setMobileOpen(false)}
              >
                <SmarTAIWordmark alt="" className="w-[138px]" />
              </HomeLink>
              <button
                ref={mobileCloseRef}
                type="button"
                className="inline-flex h-9 w-9 items-center justify-center rounded-lg text-muted-foreground outline-none transition-colors hover:bg-muted hover:text-foreground focus-visible:ring-2 focus-visible:ring-ring"
                onClick={closeMobileAndRestoreFocus}
                aria-label={t("closeNavigation")}
              >
                <X aria-hidden="true" size={20} />
              </button>
            </div>
            <PrimaryNavigation personal={personal}
              mobile
              className="grid gap-1 p-3"
              onNavigate={() => setMobileOpen(false)}
            />
          </aside>
        </div>
      ) : null}

      <main
        id="main-content"
        tabIndex={-1}
        className="w-full px-5 py-[35px] outline-none sm:px-8"
      >
        <div className="mx-auto w-full max-w-[1300px] [&:has([role=dialog])>[data-page-draft-footer]]:hidden [&:has([data-draft-width='940'])>[data-page-draft-footer]]:max-w-[940px] [&:has([data-draft-width='900'])>[data-page-draft-footer]]:max-w-[900px] [&:has([data-draft-width='1190'])>[data-page-draft-footer]]:max-w-[1190px]">
          {currentUser.data?.is_read_only && <div role="status" className="mb-5 rounded-lg border border-amber-200 bg-amber-50 p-4 text-sm text-amber-900">{locale === "zh-CN" ? "账号当前为只读：可以浏览历史批改任务与结果，暂不能新建、上传、识别、批改或修改。如有疑问，请联系管理员。" : "Your account is read-only. You can browse past grading tasks and results, but cannot create, upload, recognize, grade or edit. Contact an administrator for help."}</div>}
          {children ?? <Outlet />}
          <div data-page-draft-footer className="mx-auto w-full"><DraftActions locale={locale} /></div>
        </div>
      </main>
    </div>
  );
}
