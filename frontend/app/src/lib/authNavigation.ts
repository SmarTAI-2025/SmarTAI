import { useLocation } from "react-router-dom";

/** Navigation before verification only. Successful actions use the account returned by the server. */
export function useStudentEntry() {
  return new URLSearchParams(useLocation().search).get("as") === "student";
}

export function accountLinks(student: boolean) {
  const query = student ? "?as=student" : "";
  return {
    login: student ? "/student/login" : "/login",
    register: "/register" + query,
    registerCheckEmail: "/register/check-email" + query,
    forgotPassword: "/forgot-password" + query,
    resetCheckEmail: "/forgot-password/check-email" + query,
  };
}

export function workspaceLoginPrompt(student: boolean, locale: "zh-CN" | "en-US") {
  if (student) return locale === "zh-CN" ? "请使用学生账号登录后查看此页面。" : "Sign in with a student account to access this page.";
  return locale === "zh-CN" ? "请使用教师账号登录后查看此页面。" : "Sign in with a teacher account to access this page.";
}
