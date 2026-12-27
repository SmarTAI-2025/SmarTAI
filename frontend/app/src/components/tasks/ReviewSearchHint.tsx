import { Keyboard } from "lucide-react";
import { useI18n } from "@/i18n/I18nProvider";
import { useCollection } from "./CollectionContext";

export function ReviewSearchHint() {
  const { locale, t } = useI18n();
  const personal = useCollection()?.student;
  const label = personal
    ? locale === "zh-CN" ? "搜索本次作业的题目。" : "Search the questions in this work."
    : locale === "zh-CN" ? "搜索当前学生的题目。" : "Search this student’s questions.";
  return <div className="mt-1.5 grid gap-0.5 px-1 text-[11px] leading-5 text-muted-foreground">
    <span>{label}</span>
    <span className="flex items-center gap-1.5 font-medium text-foreground/70">
      <Keyboard aria-hidden="true" className="h-3.5 w-3.5" />
      {t(personal ? "studentReviewKeyboardHint" : "answerReviewKeyboardHint")}
    </span>
  </div>;
}
