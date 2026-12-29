import type { AdminUser, UserRole } from "@/types/education";

export const roleLabels: Record<UserRole, string> = { teacher: "教师", admin: "管理员", student: "学生" };

export function accountDescription(user: AdminUser) {
  return `${roleLabels[user.role]} · ${user.email || "未设置邮箱"}`;
}
