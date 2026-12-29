import type { MessageKey } from "@/i18n/messages";
import type { HistoryFacets, TagColor, TaskLite, TaskStatus } from "@/types";

export { formatSemesterLabel } from "@/lib/semesters";

import { TASK_STAGE_KEYS as HISTORY_STAGE_KEYS } from "@/lib/taskPresentation";
export { TASK_STAGE_KEYS as HISTORY_STAGE_KEYS, TASK_ACTION_KEYS as HISTORY_ACTION_KEYS, taskStatusTone as historyStatusTone } from "@/lib/taskPresentation";

// Size the tracks once from every visible header and row. Text columns can borrow
// unused width; the action track always has room for its two icon buttons.
export const TASK_LIST_COLUMNS = "grid grid-cols-[minmax(0,auto)_minmax(5rem,auto)_minmax(4.5rem,max-content)] md:grid-cols-[minmax(7rem,auto)_minmax(6rem,auto)_minmax(5rem,auto)_minmax(3.5rem,auto)_minmax(4.5rem,auto)_minmax(5rem,auto)_minmax(4.5rem,auto)_minmax(4.5rem,max-content)]";
export const COLLECTION_COLUMNS = "grid grid-cols-[minmax(0,auto)_minmax(5rem,auto)_minmax(4.5rem,max-content)] md:grid-cols-[minmax(7rem,auto)_minmax(6rem,auto)_minmax(5rem,auto)_minmax(3.5rem,auto)_minmax(4.5rem,auto)_minmax(5rem,auto)_minmax(4.5rem,auto)_4rem_minmax(4.5rem,max-content)]";

export function taskCourseAndTags(task: TaskLite, facets?: Pick<HistoryFacets, "courses" | "tags">) {
  const course = facets?.courses.find(item => item.id === task.course_id);
  const taskTags = (task.tag_ids ?? []).flatMap(id => facets?.tags.find(tag => tag.id === id) ?? []);
  return { course, taskTags, text: [course?.name, ...taskTags.map(tag => tag.name)].filter(Boolean).join(" · ") };
}

export const HISTORY_STATUS_OPTIONS = (Object.keys(HISTORY_STAGE_KEYS) as TaskStatus[]).map((status) => ({
  status,
  labelKey: HISTORY_STAGE_KEYS[status],
}));

export const TAG_COLORS: TagColor[] = ["slate", "blue", "teal", "green", "amber", "rose", "violet"];

export const TAG_COLOR_LABEL_KEYS: Record<TagColor, MessageKey> = {
  slate: "historyTagColorSlate",
  blue: "historyTagColorBlue",
  teal: "historyTagColorTeal",
  green: "historyTagColorGreen",
  amber: "historyTagColorAmber",
  rose: "historyTagColorRose",
  violet: "historyTagColorViolet",
};

export const TAG_TONE_CLASSES: Record<TagColor, string> = {
  slate: "border-slate-200 bg-slate-100 text-slate-600 dark:border-slate-600 dark:bg-slate-700/60 dark:text-slate-200",
  blue: "border-blue-200 bg-blue-50 text-blue-700 dark:border-blue-800 dark:bg-blue-950/60 dark:text-blue-200",
  teal: "border-teal-200 bg-teal-50 text-teal-700 dark:border-teal-800 dark:bg-teal-950/60 dark:text-teal-200",
  green: "border-green-200 bg-green-50 text-green-700 dark:border-green-800 dark:bg-green-950/60 dark:text-green-200",
  amber: "border-amber-200 bg-amber-50 text-amber-700 dark:border-amber-800 dark:bg-amber-950/60 dark:text-amber-200",
  rose: "border-rose-200 bg-rose-50 text-rose-700 dark:border-rose-800 dark:bg-rose-950/60 dark:text-rose-200",
  violet: "border-violet-200 bg-violet-50 text-violet-700 dark:border-violet-800 dark:bg-violet-950/60 dark:text-violet-200",
};

export function formatHistoryTime(timestamp: number | undefined, locale: string): string {
  if (!Number.isFinite(timestamp) || !timestamp || timestamp <= 0) return "—";
  const seconds = timestamp - Date.now() / 1_000;
  const absolute = Math.abs(seconds);
  const relative = new Intl.RelativeTimeFormat(locale, { numeric: "auto" });
  if (absolute < 60) return relative.format(Math.round(seconds), "second");
  if (absolute < 3_600) return relative.format(Math.round(seconds / 60), "minute");
  if (absolute < 86_400) return relative.format(Math.round(seconds / 3_600), "hour");
  if (absolute < 604_800) return relative.format(Math.round(seconds / 86_400), "day");
  return new Intl.DateTimeFormat(locale, { year: "numeric", month: "2-digit", day: "2-digit" })
    .format(new Date(timestamp * 1_000));
}

export function formatHistoryEta(seconds: number | null | undefined, locale: string): string {
  if (seconds == null || !Number.isFinite(seconds) || seconds < 0) return "—";
  const zh = locale === "zh-CN";
  if (seconds === 0) return zh ? "0 秒" : "0 s";
  if (seconds < 60) return zh ? `约 ${Math.ceil(seconds)} 秒` : `~${Math.ceil(seconds)} s`;
  if (seconds < 3600) return zh ? `约 ${Math.ceil(seconds / 60)} 分钟` : `~${Math.ceil(seconds / 60)} min`;
  return zh ? `约 ${Math.ceil(seconds / 3600)} 小时` : `~${Math.ceil(seconds / 3600)} h`;
}
