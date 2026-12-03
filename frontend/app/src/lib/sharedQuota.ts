export const sharedQuotaPeriods = {
  daily: { zh: "每日", unitZh: "日", en: "Daily", resetZh: "每日 UTC+8 00:00", resetEn: "every day at 00:00 UTC+8" },
  weekly: { zh: "每周", unitZh: "周", en: "Weekly", resetZh: "每周一 UTC+8 00:00", resetEn: "Monday at 00:00 UTC+8" },
  monthly: { zh: "每月", unitZh: "月", en: "Monthly", resetZh: "每月 1 日 UTC+8 00:00", resetEn: "the first of each month at 00:00 UTC+8" },
} as const;

export type SharedQuotaPeriod = keyof typeof sharedQuotaPeriods;

export function sharedQuotaPeriod(value: unknown) {
  return value === "daily" || value === "monthly" ? sharedQuotaPeriods[value] : sharedQuotaPeriods.weekly;
}
