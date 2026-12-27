import React from "react";
import ReactDOM from "react-dom/client";
import { createBrowserRouter, Navigate, Outlet, RouterProvider, useLocation, useNavigationType } from "react-router-dom";
import { WorkspaceSession } from "@/components/auth/WorkspaceSession";
import { AppShell } from "@/components/layout/AppShell";
import { useI18n } from "@/i18n/I18nProvider";
import { Providers } from "@/providers/Providers";
import { WorkflowTimeoutsProvider } from "@/providers/WorkflowTimeouts";
import { RequireWorkspaceSession } from "@/components/auth/RequireTeacherSession";
const SubmissionCodePage = React.lazy(() => import("@/components/tasks/CollectionSetup").then(m => ({ default: m.SubmissionCodePage })));
const CollectionRoute = React.lazy(() => import("@/routes/tasks/TeacherCollection").then(m => ({ default: m.CollectionRoute })));
const StudentHome = React.lazy(() => import("@/routes/StudentHome"));
import { RouteRecoveryPage } from "@/routes/RouteRecoveryPage";
import "@/styles/globals.css";

const DashboardPage = React.lazy(() =>
  import("@/routes/DashboardPage").then((module) => ({ default: module.DashboardPage })),
);
const ExpertsPage = React.lazy(() => import("@/routes/ExpertsPage").then((module) => ({ default: module.ExpertsPage })));
const HistoryPage = React.lazy(() => import("@/routes/HistoryPage").then((module) => ({ default: module.HistoryPage })));
const KnowledgeBasePage = React.lazy(() =>
  import("@/routes/KnowledgeBasePage").then((module) => ({ default: module.KnowledgeBasePage })),
);
const LoginPage = React.lazy(() => import("@/routes/LoginPage").then((module) => ({ default: module.LoginPage })));
const FrontierLandingPage = React.lazy(() => import("@/routes/frontier/FrontierLandingPage").then((module) => ({ default: module.FrontierLandingPage })));
const FrontierDemoEntryPage = React.lazy(() => import("@/routes/frontier/FrontierDemoEntryPage").then((module) => ({ default: module.FrontierDemoEntryPage })));
const FrontierLiveDemoPage = React.lazy(() => import("@/routes/frontier/FrontierLiveDemoPage").then((module) => ({ default: module.FrontierLiveDemoPage })));
const NewTaskPage = React.lazy(() => import("@/routes/NewTaskPage").then((module) => ({ default: module.NewTaskPage })));
const NotFoundPage = React.lazy(() =>
  import("@/routes/NotFoundPage").then((module) => ({ default: module.NotFoundPage })),
);
const RegisterPage = React.lazy(() => import("@/routes/RegisterPage").then((module) => ({ default: module.RegisterPage })));
const RegisterCheckEmailPage = React.lazy(() => import("@/routes/RegisterCheckEmailPage").then((module) => ({ default: module.RegisterCheckEmailPage })));
const RegisterVerifyPage = React.lazy(() => import("@/routes/RegisterVerifyPage").then((module) => ({ default: module.RegisterVerifyPage })));
const ForgotPasswordPage = React.lazy(() => import("@/routes/ForgotPasswordPage").then((module) => ({ default: module.ForgotPasswordPage })));
const PasswordResetCheckEmailPage = React.lazy(() => import("@/routes/PasswordResetCheckEmailPage").then((module) => ({ default: module.PasswordResetCheckEmailPage })));
const ResetPasswordPage = React.lazy(() => import("@/routes/ResetPasswordPage").then((module) => ({ default: module.ResetPasswordPage })));
const SettingsPage = React.lazy(() =>
  import("@/routes/SettingsPage").then((module) => ({ default: module.SettingsPage })),
);
const FinalResultsWorkspacePage = React.lazy(() =>
  import("@/routes/tasks/FinalResultsWorkspacePage").then((module) => ({ default: module.FinalResultsWorkspacePage })),
);
const TaskEntryRedirect = React.lazy(() =>
  import("@/routes/tasks/TaskEntryRedirect").then((module) => ({ default: module.TaskEntryRedirect })),
);
const AddProblemsPage = React.lazy(() =>
  import("@/routes/tasks/AddProblemsPage").then((module) => ({ default: module.AddProblemsPage })),
);
const AddSubmissionsPage = React.lazy(() =>
  import("@/routes/tasks/AddSubmissionsPage").then((module) => ({ default: module.AddSubmissionsPage })),
);
const SubmissionRecognitionProgressPage = React.lazy(() =>
  import("@/routes/tasks/SubmissionRecognitionProgressPage").then((module) => ({ default: module.SubmissionRecognitionProgressPage })),
);
const SubmissionReviewOverviewPage = React.lazy(() =>
  import("@/routes/tasks/SubmissionReviewOverviewPage").then((module) => ({ default: module.SubmissionReviewOverviewPage })),
);
const StudentAnswerReviewPage = React.lazy(() =>
  import("@/routes/tasks/StudentAnswerReviewPage").then((module) => ({ default: module.StudentAnswerReviewPage })),
);
const ProblemRecognitionProgressPage = React.lazy(() =>
  import("@/routes/tasks/ProblemRecognitionProgressPage").then((module) => ({ default: module.ProblemRecognitionProgressPage })),
);
const QuestionPreparationOverviewPage = React.lazy(() =>
  import("@/routes/tasks/QuestionPreparationOverviewPage").then((module) => ({ default: module.QuestionPreparationOverviewPage })),
);
const QuestionPreparationDetailPage = React.lazy(() =>
  import("@/routes/tasks/QuestionPreparationDetailPage").then((module) => ({ default: module.QuestionPreparationDetailPage })),
);
const QuestionMaterialImportPage = React.lazy(() =>
  import("@/routes/tasks/QuestionMaterialImportPage").then((module) => ({ default: module.QuestionMaterialImportPage })),
);
const QuestionMaterialImportProgressPage = React.lazy(() =>
  import("@/routes/tasks/QuestionMaterialImportProgressPage").then((module) => ({ default: module.QuestionMaterialImportProgressPage })),
);
const QuestionMaterialImportReviewPage = React.lazy(() =>
  import("@/routes/tasks/QuestionMaterialImportReviewPage").then((module) => ({ default: module.QuestionMaterialImportReviewPage })),
);
const GradingSetupPage = React.lazy(() =>
  import("@/routes/tasks/GradingSetupPage").then((module) => ({ default: module.GradingSetupPage })),
);
const GradingPreflightPage = React.lazy(() =>
  import("@/routes/tasks/GradingPreflightPage").then((module) => ({ default: module.GradingPreflightPage })),
);
const GradingProgressPage = React.lazy(() =>
  import("@/routes/tasks/GradingProgressPage").then((module) => ({ default: module.GradingProgressPage })),
);
const ReviewOverviewPage = React.lazy(() =>
  import("@/routes/tasks/ReviewOverviewPage").then((module) => ({ default: module.ReviewOverviewPage })),
);
const ReviewDetailPage = React.lazy(() =>
  import("@/routes/tasks/ReviewDetailPage").then((module) => ({ default: module.ReviewDetailPage })),
);

function RouteFallback() {
  const { t } = useI18n();

  return (
    <div className="flex min-h-[50vh] items-center justify-center text-sm font-medium text-slate-500">
      {t("loading")}
    </div>
  );
}

function routeElement(element: React.ReactNode) {
  return <React.Suspense fallback={<RouteFallback />}>{element}</React.Suspense>;
}

import { LocalizedDraftLeaveProvider as DraftLeaveProvider } from "@/hooks/useDraftLeave";

function PublicRouteLayout() {
  const { pathname, state } = useLocation();
  const previousPath = React.useRef<string | null>(null);
  const preserveScroll = useNavigationType() === "REPLACE" && state?.preserveScroll === true;
  React.useLayoutEffect(() => {
    const previous = window.history.scrollRestoration;
    window.history.scrollRestoration = "manual";
    return () => { window.history.scrollRestoration = previous; };
  }, []);
  React.useLayoutEffect(() => {
    if (previousPath.current === pathname) return;
    previousPath.current = pathname;
    if (!preserveScroll && !window.location.hash) window.scrollTo({ top: 0, left: 0, behavior: "instant" });
  }, [pathname, preserveScroll]);
  return <DraftLeaveProvider><Outlet /></DraftLeaveProvider>;
}

const router = createBrowserRouter([{ element: <PublicRouteLayout />, children: [
  { path: "/", element: routeElement(<FrontierLandingPage />), errorElement: <RouteRecoveryPage /> },
  { path: "/frontier", element: <Navigate to="/" replace /> },
  { path: "/frontier/enter", element: routeElement(<FrontierDemoEntryPage />), errorElement: <RouteRecoveryPage /> },
  { path: "/login", element: routeElement(<LoginPage />) },
  { path: "/register", element: routeElement(<RegisterPage />) },
  { path: "/register/check-email", element: routeElement(<RegisterCheckEmailPage />) },
  { path: "/register/verify", element: routeElement(<RegisterVerifyPage />) },
  { path: "/forgot-password", element: routeElement(<ForgotPasswordPage />) },
  { path: "/forgot-password/check-email", element: routeElement(<PasswordResetCheckEmailPage />) },
  { path: "/reset-password", element: routeElement(<ResetPasswordPage />) },
  { path: "/student/login", element: routeElement(<LoginPage key="student" student />) },
  { path: "/student", element: <RequireWorkspaceSession student><DraftLeaveProvider>{routeElement(<StudentHome />)}</DraftLeaveProvider></RequireWorkspaceSession> },
  {
    errorElement: <RouteRecoveryPage />,
    element: (
      <WorkspaceSession>
        <AppShell />
      </WorkspaceSession>
    ),
    children: [
      { path: "dashboard", element: routeElement(<DashboardPage />) },
      { path: "frontier/live", element: routeElement(<FrontierLiveDemoPage />) },
      { path: "history", element: routeElement(<HistoryPage />) },
      { path: "knowledge-base", element: routeElement(<KnowledgeBasePage />) },
      { path: "tasks/new", element: routeElement(<NewTaskPage />) },
      { path: "tasks/:taskId/edit", element: routeElement(<NewTaskPage />) },
      { path: "tasks/:taskId", element: routeElement(<TaskEntryRedirect />) },
      { path: "tasks/:taskId/upload/problems", element: routeElement(<AddProblemsPage />) },
      { path: "tasks/:taskId/submission-code", element: routeElement(<SubmissionCodePage />) },
      { path: "tasks/:taskId/submissions/upload", element: routeElement(<AddSubmissionsPage />) },
      { path: "tasks/:taskId/submissions/progress", element: routeElement(<SubmissionRecognitionProgressPage />) },
      { path: "tasks/:taskId/submissions", element: routeElement(<CollectionRoute step={4}><SubmissionReviewOverviewPage /></CollectionRoute>) },
      { path: "tasks/:taskId/students/:studentId", element: routeElement(<CollectionRoute step={4}><StudentAnswerReviewPage /></CollectionRoute>) },
      { path: "tasks/:taskId/problems/progress", element: routeElement(<ProblemRecognitionProgressPage />) },
      { path: "tasks/:taskId/questions", element: routeElement(<QuestionPreparationOverviewPage />) },
      { path: "tasks/:taskId/questions/import", element: routeElement(<QuestionMaterialImportPage />) },
      { path: "tasks/:taskId/questions/import/progress/:jobId", element: routeElement(<QuestionMaterialImportProgressPage />) },
      { path: "tasks/:taskId/questions/import/review/:jobId", element: routeElement(<QuestionMaterialImportReviewPage />) },
      // Reserve the retired path so it cannot fall through as a question ID.
      { path: "tasks/:taskId/questions/ai-complete/*", element: routeElement(<NotFoundPage />) },
      { path: "tasks/:taskId/questions/:questionId", element: <Navigate to="content" replace /> },
      { path: "tasks/:taskId/questions/:questionId/:section", element: routeElement(<QuestionPreparationDetailPage />) },
      { path: "tasks/:taskId/grading-setup", element: routeElement(<CollectionRoute step={5}><GradingSetupPage /></CollectionRoute>) },
      { path: "tasks/:taskId/grading/preflight", element: routeElement(<CollectionRoute step={5}><GradingPreflightPage /></CollectionRoute>) },
      { path: "tasks/:taskId/grading/progress", element: routeElement(<CollectionRoute step={6}><GradingProgressPage /></CollectionRoute>) },
      { path: "tasks/:taskId/review", element: routeElement(<CollectionRoute step={6}><ReviewOverviewPage /></CollectionRoute>) },
      { path: "tasks/:taskId/review/:studentId/:questionId", element: routeElement(<CollectionRoute step={6}><ReviewDetailPage /></CollectionRoute>) },
      { path: "tasks/:taskId/results", element: routeElement(<FinalResultsWorkspacePage />) },
      { path: "tasks/:taskId/results/questions", element: routeElement(<FinalResultsWorkspacePage />) },
      { path: "tasks/:taskId/results/students", element: routeElement(<FinalResultsWorkspacePage />) },
      { path: "tasks/:taskId/results/visualizations", element: routeElement(<FinalResultsWorkspacePage />) },
      { path: "tasks/:taskId/results/reports", element: routeElement(<FinalResultsWorkspacePage />) },
      { path: "tasks/:taskId/results/students/:studentId", element: routeElement(<FinalResultsWorkspacePage />) },
      { path: "tasks/:taskId/results/questions/:questionId", element: routeElement(<FinalResultsWorkspacePage />) },
      { path: "settings/account", element: routeElement(<SettingsPage />) },
      { path: "settings/byok", element: routeElement(<ExpertsPage />) },
      { path: "experts", element: <Navigate to="/settings/byok" replace /> },
      { path: "settings", element: <Navigate to="/settings/account" replace /> },
      { path: "*", element: routeElement(<NotFoundPage />) },
    ],
  },
]}]);

ReactDOM.createRoot(document.getElementById("root")!).render(
  <React.StrictMode>
    <Providers>
      <WorkflowTimeoutsProvider>
        <RouterProvider router={router} />
      </WorkflowTimeoutsProvider>
    </Providers>
  </React.StrictMode>,
);
