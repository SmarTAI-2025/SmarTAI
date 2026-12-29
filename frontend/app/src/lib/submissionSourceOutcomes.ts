import type { Locale } from "@/i18n/messages";
import type { SubmissionPageError, SubmissionSourceOutcome, TaskStateSnapshot } from "@/types";
import type { WorkflowTimeoutMinutes } from "@/types/health";
import { workflowTimeoutNote } from "@/lib/workflowTimeouts";

export function hasUnstartedSubmissions(task: TaskStateSnapshot | undefined): boolean {
  return task?.status === "error" && (task.submission_source_summary?.pending ?? 0) > 0
    && (task.error === "submission_memory_busy" || task.error === "provider_submit_uncertain");
}

export function submissionRequiresReupload(sources: SubmissionSourceOutcome[] | undefined): boolean {
  const unfinished = (sources ?? []).filter(source => source.status === "failed" || source.status === "processing");
  return unfinished.length > 0 && unfinished.every(source => source.status === "failed" && source.requires_reupload === true);
}

export function submissionFailureSummary(sources: SubmissionSourceOutcome[], locale: Locale) {
  const counts = new Map<string, number>();
  for (const source of sources) {
    if (source.status !== "failed") continue;
    const title = getSubmissionSourceReasonCopy(source, locale).title;
    counts.set(title, (counts.get(title) ?? 0) + 1);
  }
  return [...counts].sort(([a, x], [b, y]) => y - x || a.localeCompare(b, locale))
    .map(([title, count]) => tx(locale, `${count} 份文件：${title}`, `${count} ${count === 1 ? "file" : "files"}: ${title}`))
    .join(" · ");
}

export function programmingArchiveGuidance(locale: Locale): string {
  return tx(locale, "用学号和姓名标记学生目录，每题一份独立源码，并在文件名中标明题号，例如 Q4.py、Q5.py。同一题的多文件工程请先整理成一个可独立运行的文件。",
    "Label each student folder with the student ID and name. Submit one self-contained source file per question, with the question number in its name (e.g. Q4.py and Q5.py). Combine files that form a single project before uploading.");
}

export interface SubmissionSourceReasonCopy {
  title: string;
  description: string;
  nextStep?: string;
}

export function getSubmissionSourceReasonCopy(
  source: SubmissionSourceOutcome,
  locale: Locale,
  limits?: WorkflowTimeoutMinutes,
): SubmissionSourceReasonCopy {
  if (source.resolution_status === "manual_resolved") return {
    title: tx(locale, "教师已完成处理", "Resolved by the teacher"),
    description: tx(locale, "原文件和识别记录已保留。", "Original files and recognition records are retained."),
  };
  if (source.status === "manual_review" && (source.reason_code === "submission_programming_multiple_files"
      || source.reason_code === "submission_source_empty")) {
    return REASON_COPY[source.reason_code](locale, source);
  }
  if (source.status === "manual_review") return {
    title: tx(locale, "识别未完成，等待人工处理", "Recognition incomplete; awaiting manual review"),
    description: tx(locale, "原文件和已完成识别已保留。请逐题补齐作答或确认未作答。", "Originals and completed recognition are preserved. Complete each answer or confirm it is blank."),
  };
  const code = source.reason_code ?? source.internal_status;
  const reason = REASON_COPY[code]?.(locale, source);
  if (reason) return {
    ...reason,
    description: reason.description + workflowTimeoutNote(code, locale, limits),
  };

  if (source.status === "processing") {
    return {
      title: tx(locale, "等待处理", "Waiting to be processed"),
      description: tx(locale, "原文件已保存，正在等待读取或识别。", "The original file is saved and waiting for extraction or recognition."),
    };
  }
  if (source.status === "parsed") {
    return parsedCopy(locale, source);
  }
  return {
    title: tx(locale, "这份作答未完成识别", "This submission was not recognized"),
    description: tx(
      locale,
      "未能识别作答，请重试。若仍失败，请联系管理员。",
      "Unable to recognize this submission. Try again or contact your administrator if it continues.",
    ),
  };
}

type ReasonFactory = (locale: Locale, source: SubmissionSourceOutcome) => SubmissionSourceReasonCopy;

export function failedSubmissionCopy(locale: Locale, source?: SubmissionSourceOutcome): SubmissionSourceReasonCopy {
  const pages = source?.page_diagnostics;
  const affected = source?.answer_diagnostics?.filter(answer => answer.has_content && answer.flag?.includes("unclear_text")
    && (answer.flag.includes("recognition_matching_advisory") || answer.flag.includes("recognition_incomplete")));
  if (pages && pages.total_pages > 0 && pages.processed_pages.length === pages.total_pages
      && !pages.failed_pages.length && !pages.unprocessed_pages.length && !pages.page_errors.length && affected?.length) {
    const numbers = affected.map(answer => answer.number || answer.q_id).join(", ");
    return {
      title: tx(locale, "页面已读完，部分作答仍需核对", "All pages were read, but some answers still need review"),
      description: tx(locale, `第 ${numbers} 题的转写仍有未辨清的文字。已识别的内容已保留。`,
        `The transcription for question(s) ${numbers} still contains unreadable text. The recognized text is saved.`),
      nextStep: tx(locale, "可更换识别模型后重试失败项，或对照原卷核对题号并补齐作答。",
        "Retry the failed items with another recognition model, or check the question numbers and complete the answers from the original."),
    };
  }
  return {
    title: tx(locale, "作答识别没有完成", "Submission recognition did not complete"),
    description: tx(locale, "请重试失败项。再次失败时，可更换识别模型或对照原卷人工处理。",
      "Retry the failed items. If recognition fails again, switch models or review the original manually."),
  };
}

export function invalidSubmissionCopy(locale: Locale, source?: SubmissionSourceOutcome): SubmissionSourceReasonCopy {
  const incomplete = source?.answer_diagnostics?.filter(answer => answer.flag?.includes("recognition_incomplete")
    && answer.flag.some(flag => flag.startsWith("recognition_invalid_fields:") && flag.split(":")[1].split(",").includes("content")));
  if (incomplete?.length) {
    const numbers = incomplete.slice(0, 3).map(answer => answer.number || answer.q_id).join(", ");
    const blanks = incomplete.filter(answer => answer.has_content === false);
    if (blanks.length) {
      const blankNumbers = blanks.slice(0, 3).map(answer => answer.number || answer.q_id).join(", ");
      const otherCount = incomplete.length - blanks.length;
      const other = otherCount ? tx(locale, `另有 ${otherCount} 题只识别到部分作答。`, `Another ${otherCount} answer(s) were only partially recognized.`) : "";
      return {
        title: tx(locale, "有题目暂未确认是否空白", "Some answers could not be verified as blank"),
        description: tx(locale, `请对照原件核对第 ${blankNumbers} 题是否有作答。${other}`, `Check the original for written work on question(s) ${blankNumbers}. ${other}`.trim()),
        nextStep: tx(locale, "可重试失败项，或逐题核对后补录作答、确认空白。", "Retry the failed items, or check each original and enter the answer or confirm it is blank."),
      };
    }
    return {
      title: tx(locale, "部分题目的作答内容未完整识别", "Some answers were not fully recognized"),
      description: tx(locale, `请对照原件核对第 ${numbers} 题。已识别的内容已保留。`, `Check the original for question(s) ${numbers}. Recognized text has been retained.`),
      nextStep: tx(locale, "可重试失败项，或人工补齐。", "Retry the failed items or complete them manually."),
    };
  }
  return {
    title: tx(locale, "作答识别结果未通过校验", "Submission recognition results failed validation"),
    description: tx(locale, "请查看失败文件的提示，重试未通过的部分。", "Check the failed file details and retry the affected items."),
    nextStep: tx(locale, "若再次失败，可更换模型或人工处理。", "If it fails again, switch models or continue manually."),
  };
}

export function truncatedTeacherPageCopy(locale: Locale, pages: number[] = []) {
  const affected = pages.length ? tx(locale, `第 ${pages.join("、")} 页`, `Pages ${pages.join(", ")}`) : tx(locale, "部分页面", "Some pages");
  return {
    title: tx(locale, "资料识别输出达到上限", "Source transcription reached its output limit"),
    description: tx(locale, `${affected}的识别结果不完整。已读完整的页面已保存，可重试未完成项。`, `${affected} could not be fully transcribed. Completed pages are saved. Retry the incomplete items.`),
  };
}

export function truncatedSubmissionPageCopy(locale: Locale) {
  return {
    title: tx(locale, "作答页面识别输出被截断", "Submission page transcription was cut off"),
    description: tx(locale, "模型达到输出上限，未能完整返回页面文字。", "The model reached its output limit before returning the full page."),
    nextStep: tx(locale, "可重试失败文件、更换识别模型，或对照原页人工补齐。", "Retry failed files, switch recognition models, or complete the transcription from the original page."),
  };
}

export function truncatedLocatorCopy(locale: Locale) {
  return {
    title: tx(locale, "查找题号所在页时，模型输出被截断", "Model output was cut off while locating questions"),
    description: tx(locale, "模型达到本次输出上限，未能返回完整的候选页码。原资料已保留。", "The model reached its output limit before returning a complete set of candidate pages. Your source file is saved."),
    nextStep: tx(locale, "知道页码时，可返回修改配置并填写页码范围。也可更换识别模型后重试，或人工继续处理。", "If you know the pages, enter the page range in settings. You can also switch recognition models and retry, or continue manually."),
  };
}

export function getSubmissionPageErrorLabel(source: SubmissionSourceOutcome, error: SubmissionPageError, locale: Locale): string {
  const reason = REASON_COPY[error.error_code]?.(locale, source).title
    ?? tx(locale, "该页尚未成功识别，请重试或查看诊断信息", "This page was not recognized; retry or inspect the diagnostic details");
  const status = typeof error.status_code === "number" && Number.isInteger(error.status_code)
    && error.status_code >= 100 && error.status_code <= 599 ? ` (HTTP ${error.status_code})` : "";
  return tx(locale, `第 ${error.page} 页：${reason}${status}`, `Page ${error.page}: ${reason}${status}`);
}

export const imagePreparationLimitCopy = (locale: Locale) => ({
  title: tx(locale, "图片无损处理后过大", "Image too large after lossless processing"),
  description: tx(locale, "图片无损转换后的识别数据超过 8 MiB 安全上限。请裁去无关背景或重新扫描，保留完整作答后再上传。", "The lossless image preparation result exceeds the 8 MiB safety limit. Crop unnecessary background or rescan, keeping all answers visible, then upload again."),
});

export const pdfLocalLimitCopy = {
  pdf_render_limit_exceeded: (locale: Locale) => ({
    title: tx(locale, "PDF 页面转图超出限制", "PDF page rendering exceeded its limit"),
    description: tx(locale, "本地生成页面图像时触发了尺寸限制，模型没有收到该图像。", "The local renderer hit an image size limit before it could send the page image to the model."),
    nextStep: tx(locale, "请将受影响的页面按标准纸张大小重新导出，或选择人工继续处理。", "Export the affected pages at a standard paper size, or continue manually."),
  }),
  pdf_structure_limit_exceeded: (locale: Locale) => ({
    title: tx(locale, "PDF 页面结构无法完整读取", "The PDF page structure could not be read"),
    description: tx(locale, "本地解析 PDF 页面结构时触发了保护限制。更换模型仍需经过这一步。", "Local PDF structure analysis reached a safety limit. Switching models still requires this step."),
    nextStep: tx(locale, "请将受影响的页面扁平化后重新导出，或选择人工继续处理。", "Flatten and re-export the affected pages, or continue manually."),
  }),
};

const REASON_COPY: Record<string, ReasonFactory> = {
  question_preparation_time_limit_reached: (locale) => ({
    title: tx(locale, "本次题目处理已达到有效处理时限", "This question preparation run reached its active processing limit"),
    description: tx(locale, "本次已达到有效处理时限，排队不计时；已保存的题干、参考答案和评分标准会保留。", "This run reached its active processing limit, excluding queue time. Saved question text, reference answers, and rubrics are retained."),
    nextStep: tx(locale, "可重试未完成部分，或人工核对并补齐。", "Retry unfinished work, or review and complete it manually."),
  }),
  question_preparation_wall_time_limit_reached: (locale) => ({
    title: tx(locale, "本次题目处理已达到总时限", "This question preparation run reached its total time limit"),
    description: tx(locale, "本次题目处理已达到总时限，从开始执行起，包含等待、重试及保存时间；已保存的题干、参考答案和评分标准会保留。", "This question preparation run reached its total time limit, measured from the start of execution, including waits, retries and saving. Saved question text, reference answers, and rubrics are retained."),
    nextStep: tx(locale, "可重试未完成部分，或人工核对并补齐。", "Retry unfinished work, or review and complete it manually."),
  }),
  submission_time_limit_reached: (locale) => ({
    title: tx(locale, "本次识别已达到处理时限", "This recognition run reached its processing limit"),
    description: tx(locale, "本次已达到有效处理时限，排队不计时；已完成的识别和结构化作答已保留。", "This run reached its active processing limit, excluding queue time. Completed recognition and structured answers are retained."),
    nextStep: tx(locale, "重试失败项可继续补充未完成内容；也可选择人工继续处理，核对已有作答并补齐其余内容。", "Retry failed files to complete unfinished content, or continue manually to review saved answers and fill the gaps."),
  }),
  submission_wall_time_limit_reached: (locale) => ({
    title: tx(locale, "本次识别已达到总时限", "This recognition run reached its total time limit"),
    description: tx(locale, "本次作答识别已达到总时限，从开始执行起，包含等待、重试及保存时间；已完成的识别和结构化作答已保留。", "This submission recognition run reached its total time limit, measured from the start of execution, including waits, retries and saving. Completed recognition and structured answers are retained."),
    nextStep: tx(locale, "重试失败项可继续补充未完成内容；也可选择人工继续处理，核对已有作答并补齐其余内容。", "Retry failed files to complete unfinished content, or continue manually to review saved answers and fill the gaps."),
  }),
  grading_time_limit_reached: (locale) => ({
    title: tx(locale, "本次批改已达到有效处理时限", "This grading run reached its active processing limit"),
    description: tx(locale, "本次已达到有效处理时限，排队不计时；已保存的批改结果会保留。", "This run reached its active processing limit, excluding queue time. Saved grading results are retained."),
    nextStep: tx(locale, "可重试失败项，或人工核对并补齐分数。", "Retry failed items, or review and complete the scores manually."),
  }),
  grading_wall_time_limit_reached: (locale) => ({
    title: tx(locale, "本次批改已达到总时限", "This grading run reached its total time limit"),
    description: tx(locale, "本次批改已达到总时限，从开始执行起，包含等待、重试及保存时间；已保存的批改结果会保留。", "This grading run reached its total time limit, measured from the start of execution, including waits, retries and saving. Saved grading results are retained."),
    nextStep: tx(locale, "可重试失败项，或人工核对并补齐分数。", "Retry failed items, or review and complete the scores manually."),
  }),
  knowledge_wall_time_limit_reached: (locale) => ({
    title: tx(locale, "资料库处理超时", "Course-library processing timed out"),
    description: tx(locale, "已达到总时限，从开始执行起，包含等待、重试及保存时间。已完成内容会保留。", "This run reached its total time limit, measured from the start of execution, including waits, retries and saving. Completed content is retained."),
  }),
  operation_cancelled: (locale) => ({
    title: tx(locale, "已手动暂停，尚未完成识别", "Manually paused before recognition completed"),
    description: tx(locale, "原文件和已完成识别已保留。可以继续识别未完成部分，也可以人工继续处理。", "Originals and completed recognition are preserved. Resume the unfinished work or continue manually."),
  }),
  invalid_source_role: (locale) => ({
    title: tx(locale, "资料角色无法识别", "The source role is not recognized"),
    description: tx(locale, "无法确定这份资料的用途，系统没有按更宽的文件权限读取。", "The source purpose is unknown; broader file permissions were not used."),
    nextStep: tx(locale, "选择正确的资料用途后重新上传；若仍出现，请联系管理员核对上传入口。", "Choose the correct source purpose and upload again. If this persists, ask an administrator to check the upload entry point."),
  }),
  material_ocr_not_allowed_for_role: (locale) => ({
    title: tx(locale, "此类资料不允许 OCR", "OCR is not allowed for this material role"),
    description: tx(locale, "评分标准与编程测试资料只允许非视觉读取；本次没有进行 OCR。", "Rubrics and programming tests only allow non-visual reading; no OCR was performed for this attempt."),
    nextStep: tx(locale, "请上传可复制文字的原生 PDF、TXT 或 MD；编程测试也可使用合法 JSON。", "Upload a native text-based PDF, TXT or MD file. Programming tests may also use valid JSON."),
  }),
  programming_tests_json_invalid: (locale) => ({
    title: tx(locale, "编程测试 JSON 无效", "Programming-test JSON is invalid"),
    description: tx(locale, "测试资料未通过严格 JSON 数据校验，不会被当作代码执行。", "The test material failed strict JSON data validation and is not treated as executable code."),
    nextStep: tx(locale, "保存为合法 UTF-8 JSON，修正语法并移除 NaN、Infinity 等非有限数字后重新上传。", "Save valid UTF-8 JSON, fix syntax errors and remove non-finite numbers such as NaN or Infinity, then upload again."),
  }),
  source_docx_limit_exceeded: (locale) => fileCopy(locale, "DOCX 超过读取上限", "The DOCX exceeds reading limits", "拆分文档或缩小内嵌资源后重新上传。", "Split the document or reduce embedded resources, then upload again."),
  source_docx_invalid: (locale) => ({
    title: tx(locale, "DOCX 文件结构无效", "The DOCX structure is invalid"),
    description: tx(locale, "文件未通过 Office 容器结构检查；普通 ZIP 改名不能成为 DOCX。", "The file failed Office container checks; renaming an ordinary ZIP does not make it a DOCX."),
    nextStep: tx(locale, "从原应用重新导出完整、未损坏的文件；也可改用当前用途支持的文字 PDF 或 TXT。", "Export an intact file again from its source application, or use a text-based PDF or TXT supported for this purpose."),
  }),
  source_docx_incomplete: (locale) => ({
    title: tx(locale, "DOCX 内容尚未完整读取", "DOCX reading is incomplete"),
    description: tx(locale, "原件已保存，但包含当前原生读取无法完整处理的内容；这不是学生答错。", "The original is saved, but some content cannot be read completely by the native reader; this is not a student mistake."),
    nextStep: tx(locale, "保留完整原件，改用可核对的 PDF／图片或人工复核；不要把缺失编号、图片、域或批注的部分文本当作完整作答。", "Keep the complete original and use a verifiable PDF/image or manual review. Do not treat text missing numbering, images, fields or comments as a complete answer."),
  }),
  source_docx_busy: (locale) => ({
    title: tx(locale, "DOCX 读取正忙", "DOCX extraction is busy"),
    description: tx(locale, "本次 DOCX 尚未完成读取；这不是学生答错。", "This DOCX has not finished reading; this is not a student mistake."),
    nextStep: tx(locale, "稍后通过现有重试入口继续读取，不需要为此开启学生代码执行。", "Retry reading later through the existing retry action; student-code execution does not need to be enabled."),
  }),
  source_docx_unavailable: (locale) => ({
    title: tx(locale, "DOCX 读取服务暂时不可用", "The DOCX reader is temporarily unavailable"),
    description: tx(locale, "服务器未完成原生文档读取。", "The server could not finish reading the document."),
    nextStep: tx(locale, "稍后重试同一份文件。", "Retry the same file shortly."),
  }),
  source_docx_timeout: (locale) => ({
    title: tx(locale, "DOCX 读取超时", "DOCX extraction timed out"),
    description: tx(locale, "DOCX 未在读取时限内完成处理；这不是学生答错。", "DOCX reading did not finish within its time limit; this is not a student mistake."),
    nextStep: tx(locale, "可重试读取；持续失败时保留原件，改用文字 PDF／TXT 或联系管理员。", "Retry reading. If it keeps failing, preserve the original and use a text-based PDF/TXT or contact an administrator."),
  }),
  source_empty: (locale) => ({
    title: tx(locale, "文件为空", "The file is empty"),
    description: tx(locale, "上传原件没有内容，无法开始读取。", "The uploaded original has no content, so reading cannot start."),
    nextStep: tx(locale, "检查原文件大小，重新保存有内容的文件后上传。", "Check the original file size, save a file with content and upload again."),
  }),
  source_filename_too_long: (locale) => ({
    title: tx(locale, "文件名过长", "The filename is too long"),
    description: tx(locale, "文件名超过当前上传入口的长度限制。", "The filename exceeds the length limit for this upload entry point."),
    nextStep: tx(locale, "缩短文件名并保留正确扩展名，再重新上传。", "Shorten the filename while keeping the correct extension, then upload again."),
  }),
  source_text_too_large: (locale) => fileCopy(locale, "正文超过读取上限", "Extracted text exceeds the limit", "请将原文拆分或缩短后重新上传。", "Split or shorten the document and upload it again."),
  source_too_large: (locale) => ({
    title: tx(locale, "文件超过上传上限", "The file exceeds the upload limit"),
    description: tx(locale, "原件大小超过当前资料用途或入口的生效上限。", "The original exceeds the effective size limit for this source purpose or entry point."),
    nextStep: tx(locale, "按当前入口显示的限制缩小或拆分文件，再重新上传。", "Reduce or split the file to fit the limit shown for this entry point, then upload again."),
  }),
  source_type_not_allowed: (locale) => ({
    title: tx(locale, "此角色不允许该文件类型", "This file type is not allowed for this role"),
    description: tx(locale, "文件扩展名不在所选资料用途的允许范围内。", "The extension is not allowed for the selected source purpose."),
    nextStep: tx(locale, "按当前用途的允许格式重新导出；不要仅修改后缀或更换资料分类来绕过限制。", "Export to a format allowed for this purpose; do not merely rename the extension or change its category to bypass the restriction."),
  }),
  submission_source_type_not_allowed: (locale) => ({
    title: tx(locale, "学生作答不允许该文件类型", "This file type is not allowed for student submissions"),
    description: tx(locale, "这份学生源文件未通过格式检查，不是学生答错或得到零分。", "This student source failed the format check; it is not an incorrect answer or a zero grade."),
    nextStep: tx(locale, "按学生作答入口的允许格式重新导出；ZIP 内的每份作答也须符合该限制。名单请使用独立名单入口。", "Export to a format allowed by the student-submission entry point. Each answer inside a ZIP must also comply. Use the separate roster entry point for rosters."),
  }),
  image_format_mismatch: recognitionFileCopy,
  image_input_too_large: recognitionLimitCopy,
  image_invalid: recognitionFileCopy,
  image_mode_unsupported: recognitionFileCopy,
  image_multiframe_unsupported: recognitionFileCopy,
  image_orientation_invalid: recognitionFileCopy,
  image_pixel_limit_exceeded: (locale) => ({
    title: tx(locale, "图片尺寸超过上限", "Image dimensions exceed the limit"),
    description: tx(locale, "请缩小图片尺寸后重新上传。", "Resize the image to smaller dimensions, then upload it again."),
  }),
  image_processing_failed: recognitionProcessingCopy,
  image_response_too_large: imagePreparationLimitCopy,
  material_ocr_confirmation_required: recognitionOptInCopy,
  material_parser_provider_required: recognitionProviderCopy,
  material_recognition_review_required: recognitionReviewCopy,
  pdf_encrypted: recognitionFileCopy,
  pdf_evidence_busy: (locale) => ({
    title: tx(locale, "PDF 读取队列繁忙", "The PDF reading queue is busy"),
    description: tx(locale, "服务器尚未取得本次 PDF 读取所需的处理名额，不是模型服务报错。", "The server could not obtain a local PDF processing slot. This is not a model-service error."),
    nextStep: tx(locale, "稍后点击重试失败项；已保存结果会保留，无需重新上传或打包。", "Retry failed files later. Saved results are retained; no re-uploading or repacking is needed."),
  }),
  pdf_evidence_protocol_invalid: recognitionProcessingCopy,
  pdf_evidence_timeout: (locale) => ({
    title: tx(locale, "文件读取超时", "File reading timed out"),
    description: tx(locale, "请重试。", "Please try again."),
  }),
  pdf_input_too_large: recognitionLimitCopy,
  pdf_invalid: recognitionFileCopy,
  pdf_invalid_request: recognitionFileCopy,
  pdf_page_out_of_range: recognitionFileCopy,
  pdf_processing_failed: recognitionProcessingCopy,
  pdf_render_limit_exceeded: pdfLocalLimitCopy.pdf_render_limit_exceeded,
  pdf_response_too_large: recognitionLimitCopy,
  pdf_structure_limit_exceeded: pdfLocalLimitCopy.pdf_structure_limit_exceeded,
  provider_credentials_required: recognitionProviderCopy,
  shared_pool_weekly_limit_reached: (locale) => ({
    title: tx(locale, "本期共享额度不足。", "Insufficient shared allowance."),
    description: tx(locale, "已开放的共享模型共用你本期的额度。", "Available shared models use your allowance for the current period."),
    nextStep: tx(locale, "请选择自己的 BYOK 模型继续，或等待共享额度重置。", "Use your own BYOK model, or wait until the shared allowance resets."),
  }),
  shared_pool_budget_pending: (locale) => ({
    title: tx(locale, "共享调用结算中。", "Shared calls are settling."),
    description: tx(locale, "其他调用暂时占用预留金额。", "Other calls temporarily hold reservations."),
    nextStep: tx(locale, "请稍后重试。", "Retry shortly."),
  }),
  shared_pool_usage_unavailable: (locale) => ({
    title: tx(locale, "调用用量待确认。", "Usage is unconfirmed."),
    description: tx(locale, "预留金额暂未释放。", "The reservation remains held."),
    nextStep: tx(locale, "请联系管理员或使用自己的 BYOK 模型。", "Contact an administrator or use your own BYOK model."),
  }),
  shared_pool_billing_unavailable: (locale) => ({
    title: tx(locale, "共享计费暂不可用。", "Shared billing is unavailable."),
    description: tx(locale, "当前无法确认共享调用费用。", "Shared call costs cannot currently be confirmed."),
    nextStep: tx(locale, "请联系管理员或使用自己的 BYOK 模型。", "Contact an administrator or use your own BYOK model."),
  }),
  shared_pool_request_too_large: (locale) => ({
    title: tx(locale, "输入超出共享模型单次限制。", "Input exceeds the shared request limit."),
    description: tx(locale, "本次请求未发送。", "This request was not sent."),
    nextStep: tx(locale, "请减少内容或使用自己的 BYOK 模型。", "Reduce input or use your own BYOK model."),
  }),
  shared_pool_sol_daily_limit_reached: (locale) => ({
    title: tx(locale, "Sol 今日半额已用完。", "Sol's daily half-allowance is exhausted."),
    description: tx(locale, "本次识别请求未发送。Sol 和其他共享模型共用总日额度。", "This recognition request was not sent. Sol and the other shared models use the same daily allowance."),
    nextStep: tx(locale, "请选择 Luna、Terra 或自己的模型继续，或等待 UTC 00:00 重置。", "Choose Luna, Terra or your own model, or wait for UTC midnight."),
  }),
  shared_pool_daily_limit_reached: (locale) => ({
    title: tx(locale, "共享模型日额度已用完。", "Shared model daily allowance exhausted."),
    description: tx(locale, "共享模型今日额度不足，本次识别请求未发送。", "The shared model daily allowance is insufficient. This recognition request was not sent."),
    nextStep: tx(locale, "请等待 UTC 00:00 重置、联系管理员调整，或在模型与 BYOK 页面配置自己的模型。", "Wait for UTC midnight, contact an administrator, or use your own BYOK model."),
  }),
  shared_pool_disabled: (locale) => ({
    title: tx(locale, "平台共享模型当前关闭。", "The shared model pool is disabled."),
    description: tx(locale, "平台共享模型当前不可用，本次识别请求未发送。", "The shared model pool is currently unavailable. This recognition request was not sent."),
    nextStep: tx(locale, "请在模型与 BYOK 页面配置自己的模型。", "Configure your own BYOK model."),
  }),
  provider_capacity_unavailable: (locale) => ({
    title: tx(locale, "等待调用资源超时", "Timed out waiting for model capacity"),
    description: tx(locale,
      "SmarTAI 未能在限定时间内取得调用名额，尚未向模型发送本次请求。任务资料已保留。",
      "SmarTAI could not obtain capacity before the deadline; this request was not sent to the model. Your task data is preserved."),
    nextStep: tx(locale,
      "请稍后重试；持续出现时请联系管理员检查服务器资源。",
      "Retry later; if this persists, ask an administrator to check server resources."),
  }),
  question_source_pages_out_of_range: (locale) => ({
    title: tx(locale, "请调整识别范围", "Adjust the recognition scope"),
    description: tx(locale, "填写的页码超出了 PDF 总页数，这份资料尚未调用识别模型。", "A selected page is outside this PDF. No recognition model was called for this source."),
    nextStep: tx(locale, "使用文件中的页序号，而非书上印刷的页码；页码留空则读取全部页面。", "Use file page positions rather than printed page numbers, or leave pages blank to read the full document."),
  }),
  question_source_incomplete: (locale) => ({
    title: tx(locale, "资料尚未完整读取", "Source reading is incomplete"),
    description: tx(locale, "部分页面尚未读完，已识别内容已保留。", "Some pages could not be read. Recognized content is retained."),
    nextStep: tx(locale, "检查资料识别状态后继续；文件与模型设置未变时会复用可用结果，结果未知的模型请求需要确认后才能重新提交。", "Check the source recognition status before continuing. Eligible results are reused if the file and model settings are unchanged; model requests with unknown outcomes need confirmation before resubmission."),
  }),
  recognition_already_running: recognitionStateCopy,
  submission_memory_busy: (locale) => fileCopy(locale, "服务器暂时没有足够的可用内存", "Not enough server memory available", "原文件已保留，请稍后重试。", "The original file is retained. Retry shortly."),
  recognition_artifact_invalid: recognitionStorageCopy,
  recognition_artifact_limit: recognitionLimitCopy,
  recognition_assembly_limit: recognitionLimitCopy,
  recognition_artifact_scope_unsupported: recognitionStateCopy,
  recognition_artifact_unavailable: recognitionStorageCopy,
  recognition_budget_exhausted: recognitionLimitCopy,
  recognition_cache_corrupt: recognitionStorageCopy,
  recognition_cache_not_success: recognitionStateCopy,
  recognition_cache_source_unavailable: recognitionStorageCopy,
  recognition_cache_unavailable: recognitionStorageCopy,
  recognition_input_unsupported: recognitionFileCopy,
  recognition_plan_changed: recognitionStateCopy,
  recognition_request_invalid: recognitionStateCopy,
  recognition_response_invalid: (locale) => ({
    title: tx(locale, "识别结果无法使用", "The recognition response could not be used"),
    description: tx(locale, "本次返回的识别结果未通过有效性检查，不表示学生答错。", "The recognition response failed validation. This does not mean the student's answer is wrong."),
    nextStep: tx(locale, "先重试失败项；若反复出现，可更换识别模型，并对照原文件核对已读取内容。", "Retry failed files. If it recurs, try another recognition model and check the recovered text against the original."),
  }),
  source_extent_unavailable: (locale) => ({
    title: tx(locale, "PDF 页面范围未读取完成", "The PDF page range could not be read"),
    description: tx(locale, "未能取得本次读取所需的页数信息，文件尚未完整识别。", "The page-count information needed for this read was unavailable, so recognition is incomplete."),
    nextStep: tx(locale, "先重试失败项；原文件和已保存结果会保留。若持续失败，请尝试重新导出 PDF。", "Retry failed files first; originals and saved results are retained. If it persists, try exporting the PDF again."),
  }),
  recognition_response_too_large: recognitionLimitCopy,
  recognition_route_changed: recognitionStateCopy,
  recognition_source_mismatch: recognitionStorageCopy,
  recognition_source_unavailable: recognitionStorageCopy,
  recognition_timeout: (locale) => ({
    title: tx(locale, "识别超时", "Recognition timed out"),
    description: tx(locale, "请查看识别结果，重试未完成的部分。", "Check the recognition results and retry the unfinished parts."),
  }),
  target_location_needs_hint: recognitionScopeCopy,
  scan_response_truncated: truncatedLocatorCopy,
  teacher_page_output_truncated: (locale) => truncatedTeacherPageCopy(locale),
  submission_page_output_truncated: truncatedSubmissionPageCopy,
  target_selection_limit_exceeded: recognitionScopeCopy,
  visual_capability_unavailable: recognitionProviderCopy,
  workflow_failed: (locale) => ({
    title: tx(locale, "识别任务意外终止", "The recognition task stopped unexpectedly"),
    description: tx(locale, "原文件和已完成的识别结果已保留。", "Your originals and completed recognition results are saved."),
    nextStep: tx(locale, "先重试一次；若再次出现，请携带任务编号让管理员查看服务端日志。", "Retry once. If it happens again, share the job ID with an administrator to inspect server logs."),
  }),
  no_provider_configured: (locale) => ({
    title: tx(locale, "尚未配置作答识别模型", "No submission-recognition model is configured"),
    description: tx(locale, "请先选择已启用的识别模型。", "Select an enabled recognition model."),
    nextStep: tx(locale, "先在模型设置中启用并选择一个识别模型，再重试这批原文件。", "Enable and select a recognition model in model settings, then retry these originals."),
  }),
  provider_not_enabled: (locale) => ({
    title: tx(locale, "所选模型已停用", "The selected model is disabled"),
    description: tx(locale, "识别未完成，原文件已保留。", "Recognition is incomplete. Your originals are saved."),
    nextStep: tx(locale, "重新启用该模型，或改选另一个已启用模型后重试。", "Re-enable this model or select another enabled model, then retry."),
  }),
  recognition_provider_not_enabled: (locale) => ({
    title: tx(locale, "作答识别模型已停用", "The submission-recognition model is disabled"),
    description: tx(locale, "识别未完成，原文件已保留。", "Recognition is incomplete. Your originals are saved."),
    nextStep: tx(locale, "在任务设置中改选已启用且与文件类型匹配的模型后重试。", "Choose an enabled model that supports the file type in task settings, then retry."),
  }),
  vision_provider_required: (locale) => ({
    title: tx(locale, "尚未选择可用的视觉模型", "No usable vision model is selected"),
    description: tx(
      locale,
      "原文件已保存，请选择支持图片识别的模型。",
      "The original file is saved. Select a model that supports image recognition.",
    ),
    nextStep: tx(locale, "添加或启用支持图片输入的视觉模型后重试，或上传可复制文字版 PDF/TXT。", "Add or enable a vision-capable model and retry, or upload a text-based PDF/TXT file."),
  }),
  provider_vision_not_supported: (locale, source) => {
    const pages = source?.page_diagnostics;
    const covered = !!pages && pages.total_pages > 0 && new Set(pages.processed_pages).size === pages.total_pages
      && !pages.failed_pages.length && !pages.unprocessed_pages.length;
    return {
      title: tx(locale, "图片读取未完成", "Image reading did not finish"),
      description: covered
        ? tx(locale, "文件的每一页均有识别结果，后续图片读取中止。已保存的作答可供核对。", "Every page has a recognition result. A subsequent image read stopped. Saved answers are available for review.")
        : tx(locale, "图片读取中止，原文件和已完成的结果已保留。", "Image reading stopped. The original and completed results are retained."),
      nextStep: tx(locale, "可在模型设置中验证图片能力，或改选模型继续。", "Verify image support in model settings or select another model to continue."),
    };
  },
  recognition_result_save_unavailable: (locale) => ({
    title: tx(locale, "识别结果暂时无法保存", "Recognition results could not be saved"),
    description: tx(locale, "恢复时优先使用已保存的页面和回执。", "Recovery uses saved pages and receipts first."),
  }),
  recognition_result_save_timeout: (locale) => ({
    title: tx(locale, "识别结果保存超时", "Saving recognition results timed out"),
    description: tx(locale, "恢复时优先使用已保存的页面和回执。", "Recovery uses saved pages and receipts first."),
  }),
  image_recognition_unconfirmed: (locale) => ({
    title: tx(locale, "图片识别尚未得到可靠内容", "Image recognition did not yield reliable content"),
    nextStep: tx(locale, "返回上传页换清晰文件或换模型后继续。", "Return to upload and try a clearer file or another model."),
    description: tx(locale, "文件模糊或模型识别效果可能导致低质量；不能据此判定不支持图片。请换清晰文件或换模型；图片能力未知时可主动验证。", "Blurry input or model accuracy can cause poor results; this does not prove lack of image support. Try a clearer file or another model, or verify image capability if unknown."),
  }),
  ocr_empty_result: (locale) => ({
    title: tx(locale, "OCR 没有读到可用文字", "OCR found no usable text"),
    description: tx(
      locale,
      "模型完成了图片读取，但返回内容为空。常见原因是照片模糊、方向错误、反光、裁切不全或页面本身空白。",
      "The image request completed, but OCR returned no text. Common causes include blur, wrong orientation, glare, cropping, or a blank page.",
    ),
    nextStep: tx(locale, "检查清晰度和方向后重新拍摄；也可以换一个视觉模型重试。", "Check clarity and orientation, rescan the page, or retry with another vision model."),
  }),
  provider_timeout: (locale, source) => providerCopy(locale, source, "模型响应超时", "The model timed out", "请稍后重试。", "Please try again later."),
  provider_unreachable: (locale, source) => providerCopy(locale, source, "暂时无法连接模型服务", "The model service is unreachable", "检查网络或模型服务状态后重试。", "Check network and provider status, then retry."),
  provider_rate_limited: (locale, source) => providerCopy(locale, source, "模型服务仍返回限流", "The model service still reports a limit", "无法确定是分钟限制还是日额度；多次等待仍失败时请查看官网用量。使用上方“重试失败项”，也可先切换模型。", "The response does not identify a minute or daily limit. Check official usage if waiting repeatedly fails. Use Retry failed items above, or switch models first."),
  provider_zero_quota: (locale, source) => providerCopy(locale, source, "该模型当前无可用配额", "No quota is currently available for this model", "服务商明确返回配额为0。请检查项目与模型权限，调整后主动重试或更换模型。", "The provider reported a zero quota limit. Check project and model access, then retry after updating them or choose another model."),
  provider_daily_quota_exceeded: (locale, source) => providerCopy(locale, source, "模型日额度已用完", "The model's daily quota is exhausted", "本轮已停止。请查看服务商用量，额度恢复后重试失败项，或更换模型后重试；已成功识别的结果会保留。", "This run has stopped. Check provider usage, then retry failed items after the quota recovers, or change models and retry. Successfully recognized results are retained."),
  provider_overloaded: (locale, source) => providerCopy(locale, source, "模型服务当前拥堵", "The model service is busy", "原文件已保留。请稍后重试或选择另一个已启用模型。", "Your file is retained. Retry later or select another enabled model."),
  provider_auth_failed: (locale, source) => providerCopy(locale, source, "模型凭据无效或无权限", "The model credentials were rejected", "到 BYOK 检查 API Key、模型权限和余额后重试。", "Check the API key, model permission, and balance in BYOK, then retry."),
  provider_region_unsupported: (locale, source) => providerCopy(locale, source, "模型服务不支持当前网络地区", "The model service does not support the current network region", "请使用供应商支持的接入环境或另选已获授权的模型。", "Use a provider-supported access environment or another authorized model."),
  ocr_credential_not_found: (locale, source) => providerCopy(locale, source, "所选 OCR 凭据已不存在", "The selected OCR credential no longer exists", "请在「模型与 BYOK」展开「百度 Unlimited-OCR」，保存 API Key 和 Secret Key，再重新选择识别服务。", "In Models & BYOK, open Baidu Unlimited-OCR and save the API Key and Secret Key. Then select the recognition service again."),
  provider_permission_denied: (locale, source) => providerCopy(locale, source, "模型账号没有服务权限", "The model account lacks service permission", "在对应服务商控制台检查模型或识别服务权限，或更换有权限的凭据后重试。", "Check model or recognition service access in the provider console, or switch to authorized credentials and retry."),
  provider_quota_exceeded: (locale, source) => providerCopy(locale, source, "服务商余额或额度已用完", "Provider credits or quota exhausted", "在对应服务商控制台检查余额与额度；恢复后重试，或切换模型。", "Check credits and quota in the provider console, then retry after recovery or switch models."),
  provider_unavailable: (locale, source) => providerCopy(locale, source, "OCR 服务暂时不可用", "The OCR service is temporarily unavailable", "请稍后重试。", "Please try again later."),
  provider_submit_uncertain: (locale, source) => providerCopy(locale, source, "尚未收到识别结果", "No recognition result received", "已保留原文件和已完成的识别结果。", "The source and completed recognition results are retained."),
  provider_task_failed: (locale, source) => providerCopy(locale, source, "OCR 服务端任务失败", "The provider-side OCR task failed", "检查文件格式和百度服务状态后重试。", "Check the file format and Baidu service status, then retry."),
  provider_request_failed: (locale, source) => providerCopy(locale, source, "OCR 请求失败", "The OCR request failed", "检查 BYOK、网络与服务状态后重试；系统没有改用其他模型。", "Check BYOK, network, and provider status, then retry. No alternate model was used."),
  provider_download_url_rejected: (locale, source) => providerCopy(locale, source, "OCR 结果下载地址未通过安全校验", "The OCR result URL failed security validation", "暂时无法获取识别结果，请联系管理员。", "Unable to retrieve recognition results. Contact your administrator."),
  provider_result_unavailable: (locale, source) => providerCopy(locale, source, "OCR 结果暂时不可用", "The OCR result is unavailable", "暂时无法获取识别结果，请稍后查看。", "Recognition results are not available yet. Please check again later."),
  provider_result_too_large: (locale, source) => providerCopy(locale, source, "OCR 结果超过安全上限", "The OCR result exceeds the safety limit", "识别结果过大，请拆分文件后重试。", "The recognition result is too large. Split the file and try again."),
  provider_model_not_found: (locale, source) => providerCopy(locale, source, "模型名称不存在或无权限", "The model was not found or is unavailable", "核对模型名称，或改选另一个已启用模型后重试。", "Check the model name or retry with another enabled model."),
  provider_credentials_unavailable: (locale, source) => providerCopy(locale, source, "无法读取已保存的模型凭据", "Saved model credentials could not be loaded", "重新保存 BYOK 凭据后重试。", "Save the BYOK credentials again, then retry."),
  provider_model_or_endpoint_not_found: (locale, source) => providerCopy(locale, source, "模型名称或接口路径不存在", "The model or endpoint was not found", "请在「模型与 BYOK」核对模型名称和 API Base URL。使用中转服务时，填写服务商提供的基础地址，调用路径由系统添加。", "In Models & BYOK, check the model name and API Base URL. For a relay service, use the base URL supplied by the provider. SmarTAI adds the request path."),
  provider_request_rejected: (locale, source) => providerCopy(locale, source, "模型接口未接受本次请求", "The model API did not accept this request", "服务商未接受请求参数或格式，具体参数尚不明确。这不能证明模型不支持图片。核对模型名称、接口地址和 API 协议，或换模型重试。", "The provider rejected the request parameters or format. This does not establish a lack of image support. Check the model name, endpoint and API protocol, or try another model."),
  provider_recitation_blocked: (locale, source) => providerCopy(locale, source, "模型停止了原文转写", "The model stopped transcribing this content", "服务商判定输出可能复述受版权保护的原文（RECITATION），没有返回识别结果。这不代表模型缺少图片能力。请更换识别模型后重试，原文件仍保留。", "The provider blocked possible recitation of copyrighted text (RECITATION). This does not mean the model lacks image support. Change the recognition model and retry; the original file is preserved."),
  provider_content_blocked: (locale, source) => providerCopy(locale, source, "模型限制了这次内容输出", "The model blocked this content output", "服务商因内容策略停止输出。这不代表图片测试失败。请更换模型后重试，原文件仍保留。", "The provider stopped output under its content policy. This is not an image-test failure. Change models and retry; the original file is preserved."),
  provider_upstream_unavailable: (locale, source) => providerCopy(locale, source, "模型服务暂时不可用", "The model service is temporarily unavailable", "稍后重试，或换用另一个已启用模型。", "Retry later or choose another enabled model."),
  provider_response_invalid: (locale, source) => providerCopy(locale, source, "模型返回格式无法解析", "The model returned an invalid structure", "重试本次识别，或更换模型；原文件已保留。", "Retry recognition or change models; the original file is preserved."),
  provider_image_payload_invalid: (locale, source) => providerCopy(locale, source, "图片无法读取", "The image could not be read", "重新上传清晰的 JPG、PNG 或 WebP；若持续出现，请携带任务编号联系管理员。", "Upload a clear JPG, PNG, or WebP again. If it persists, share the job ID with an administrator."),
  provider_message_payload_not_supported: (locale, source) => providerCopy(locale, source, "当前协议无法发送这类输入", "The selected protocol cannot encode this input", "核对高级 API 协议，或改用支持当前文件类型的模型。", "Check the Advanced API protocol or choose a model that supports this file type."),
  provider_endpoint_dns_failed: (locale, source) => providerCopy(locale, source, "中转站域名无法解析", "The relay hostname could not be resolved", "检查 Base URL 拼写和中转站服务状态后重试。", "Check the base URL spelling and relay status, then retry."),
  provider_endpoint_non_public_address: (locale, source) => providerCopy(locale, source, "中转站域名解析到非公网地址", "The relay hostname resolved to a non-public address", "检查中转站 DNS 配置后重试；系统已阻止访问内网或特殊地址。", "Check the relay DNS configuration, then retry. Access to private or special addresses was blocked."),
  provider_endpoint_tls_failed: (locale, source) => providerCopy(locale, source, "中转站 HTTPS 证书校验失败", "The relay HTTPS certificate could not be verified", "请让服务提供方修复证书后重试。", "Ask the service provider to fix its certificate before retrying."),
  provider_endpoint_redirect_blocked: (locale, source) => providerCopy(locale, source, "中转站返回了重定向", "The relay returned a redirect", "请将 Base URL 改为最终的 HTTPS 服务地址。", "Set the Base URL to the final HTTPS service address."),
  provider_endpoint_protocol_mismatch: (locale, source) => providerCopy(locale, source, "中转站响应与所选 API 协议不一致", "The relay response does not match the selected API protocol", "在 BYOK 的高级设置中核对 OpenAI、Anthropic 或 Gemini 协议。", "Check the OpenAI, Anthropic, or Gemini protocol in BYOK Advanced settings."),
  provider_endpoint_response_too_large: (locale, source) => providerCopy(locale, source, "中转站响应超过安全大小上限", "The relay response exceeded the safety limit", "缩小输入或输出范围后重试；若持续出现，请联系管理员评估限制。", "Reduce the input or requested output and retry. If it persists, ask an administrator to review the limit."),
  submission_parse_invalid: invalidSubmissionCopy,
  submission_parse_failed: failedSubmissionCopy,
  submission_model_field_too_long: (locale) => ({
    title: tx(locale, "识别结果格式有误", "The recognition result has an invalid format"),
    description: tx(
      locale,
      "本份文件的识别结果格式有误，请重试或更换模型。",
      "This file’s recognition result has an invalid format. Retry or choose another model.",
    ),
    nextStep: tx(locale, "请重试；若仍失败，请更换模型并检查文件排版。", "Retry; if it continues, change models and check the file layout."),
  }),
  submission_source_persistence_failed: (locale) => ({
    title: tx(locale, "原文件保存未完成", "The original file was not saved"),
    description: tx(
      locale,
      "原文件未能保存，请重新上传。",
      "The original file could not be saved. Please upload it again.",
    ),
    nextStep: tx(locale, "先重试上传；若重复出现，请携带任务编号让管理员检查文件存储和数据库。", "Retry the upload. If it repeats, share the job ID with an administrator to check file storage and the database."),
  }),
  submission_persistence_failed: (locale) => ({
    title: tx(locale, "识别结果写入任务失败", "Recognized results could not be saved to the task"),
    description: tx(
      locale,
      "作答结果未能保存，请联系管理员。",
      "The recognized answers could not be saved. Contact your administrator.",
    ),
    nextStep: tx(locale, "请携带任务编号让管理员检查数据库冲突或存储状态，然后重试。", "Share the job ID with an administrator to check database conflicts or storage state, then retry."),
  }),
  submission_outcome_persistence_failed: (locale) => ({
    title: tx(locale, "逐文件识别结果保存未完成", "Per-file outcomes were not fully saved"),
    description: tx(
      locale,
      "系统未能完整保存逐文件识别结果，原文件仍保留。这不表示文件内容有误或模型服务报错。",
      "The system could not save all per-file recognition results. Originals are retained. This does not indicate incorrect file contents or a model-service error.",
    ),
    nextStep: tx(locale, "先重试失败项；若再次保存失败，请提供任务编号联系管理员排查。无需重新整理原始文件。", "Retry failed files first. If saving fails again, contact an administrator with the task ID. The originals do not need to be rebuilt."),
  }),
  no_answer_content_detected: (locale) => ({
    title: tx(locale, "没有提取到任何作答内容", "No answer content was detected"),
    description: tx(
      locale,
      "未找到作答内容。请检查是否上传了空白页、封面或不完整的答案区域。",
      "No answers were found. Check for blank pages, cover pages, or cropped answer areas.",
    ),
    nextStep: tx(locale, "打开原文件确认答案区域存在且完整；必要时重新拍摄，或换一个识别模型重试。", "Open the original and confirm the answer area is present and complete; rescan or retry with another recognition model if needed."),
  }),
  no_matching_answer: (locale, source) => ({
    title: tx(locale, "没有作答能对应当前任务题目", "No answers match this task's questions"),
    description: tx(
      locale,
      "已识别作答，但题号与当前任务不匹配。请核对文件和题号。",
      "Answers were recognized, but their question numbers do not match this task. Check the file and question numbers.",
    ),
    nextStep: source.unknown_question_ids.length
      ? tx(locale, `识别到的未匹配题号：${source.unknown_question_ids.join("、")}。请核对原文件与当前题目。`, `Unmatched IDs found: ${source.unknown_question_ids.join(", ")}. Compare the original file with the current questions.`)
      : tx(locale, "打开原文件核对是否属于本次作业，并检查题号是否清晰。", "Open the original and verify that it belongs to this assignment and has readable question labels."),
  }),
  duplicate_student_identity: (locale, source) => ({
    title: tx(locale, "多份文件识别成同一位学生", "Multiple files resolve to the same student"),
    description: tx(
      locale,
      `至少两份原文件都识别为${source.student_candidate ? `“${source.student_candidate}”` : "同一身份"}。系统保留了每一份文件，没有用后一份覆盖前一份。`,
      `At least two originals resolved to ${source.student_candidate ? `“${source.student_candidate}”` : "the same identity"}. Every file was preserved; later files did not overwrite earlier ones.`,
    ),
    nextStep: tx(locale, "逐份核对姓名/学号，为错误的一份修正身份后再继续。", "Review each file and correct the student identity before continuing."),
  }),
  identity_needs_review: (locale, source) => ({
    title: tx(locale, "学生身份需要教师确认", "Student identity needs teacher review"),
    description: tx(
      locale,
      source.student_candidate
        ? `系统提取到候选身份“${source.student_candidate}”，但无法唯一确认。作答内容已保留。`
        : "系统读取到了作答，但无法从文件名、正文或名单中唯一确认学生身份。",
      source.student_candidate
        ? `The system found candidate “${source.student_candidate}” but could not confirm it uniquely. The answers are preserved.`
        : "The answers were read, but the student could not be uniquely confirmed from the filename, content, or roster.",
    ),
    nextStep: tx(locale, "核对原文件并确认或修正学号和姓名。", "Compare the original and confirm or correct the student ID and name."),
  }),
  student_identity_conflict: (locale, source) => ({
    title: tx(locale, "学生身份发生冲突", "The student identity conflicts"),
    description: tx(
      locale,
      source.student_candidate
        ? `候选身份“${source.student_candidate}”与当前任务中的其他身份记录冲突，作答和原文件均已保留。`
        : "系统读取到了作答，但身份记录与当前任务中的其他记录冲突。",
      source.student_candidate
        ? `Candidate “${source.student_candidate}” conflicts with another identity in this task. The answers and original are preserved.`
        : "The answers were read, but the identity conflicts with another record in this task.",
    ),
    nextStep: tx(locale, "逐份核对原文件并确认正确学号和姓名。", "Review the originals and confirm the correct student ID and name."),
  }),
  source_decode_failed: (locale) => fileCopy(locale, "文本编码无法读取", "The text encoding could not be read", "请把文本另存为 UTF-8，或上传 PDF/图片版本。", "Save the text as UTF-8, or upload a PDF/image version."),
  submission_source_content_type_mismatch: (locale) => fileCopy(locale, "文件内容与扩展名或类型不一致", "The file contents do not match its name or declared type", "不要只修改扩展名；请从原应用重新导出为受支持的 PDF、TXT、JPG、PNG 或 WebP 后上传。", "Do not only rename the extension. Export the file again as a supported PDF, TXT, JPG, PNG, or WebP, then upload it."),
  submission_source_empty: (locale, source) => source?.size_bytes === 0
    ? fileCopy(locale, "文件为空，待补交", "The file is empty. A replacement is needed.", "请补交含有作答内容的文件。", "Submit a replacement file containing the answer.")
    : fileCopy(locale, "文件没有可识别内容", "The file contains no recognizable content", "检查是否为空白页、空文件或只包含不可见字符。", "Check for a blank page, empty file, or invisible-only content."),
  submission_source_unsupported: (locale) => fileCopy(locale, "文件类型暂不支持", "This file type is not supported", "请重新上传单文件源码（.py、.c、.cc、.cpp），或支持的 DOCX、PDF、文本、Markdown 或图片。旧版 .doc 请另存为 .docx。", "Upload single-file source (.py, .c, .cc, .cpp), or a supported DOCX, PDF, text, Markdown or image file. Save legacy .doc files as .docx."),
  submission_source_too_large: (locale) => fileCopy(locale, "文件超过处理上限", "The file exceeds the processing limit", "压缩图片，或拆分 PDF/压缩包后重新上传。", "Compress the image or split the PDF/archive, then upload again."),
  ocr_input_invalid: (locale) => fileCopy(locale, "文件内容不是有效的 OCR 输入", "The file is not valid OCR input", "从原应用重新导出文件，不要只修改扩展名。", "Export the file again from its source application; do not only rename the extension."),
  ocr_unsupported_file: (locale) => fileCopy(locale, "百度 OCR 不支持该文件格式", "Baidu OCR does not support this file format", "转换为 PDF、JPG、PNG、BMP 或 TIFF，或更换识别模型。", "Convert it to PDF, JPG, PNG, BMP, or TIFF, or choose another recognition model."),
  ocr_file_too_large: (locale) => fileCopy(locale, "文件超过百度 OCR 上传上限", "The file exceeds the Baidu OCR upload limit", "压缩图片或拆分文档后重新上传。", "Compress the image or split the document, then upload again."),
  ocr_image_dimension_limit_exceeded: (locale) => fileCopy(locale, "图片边长超过 8192 像素", "An image edge exceeds 8192 pixels", "缩小图片尺寸并保持文字清晰后重新上传。", "Resize the image while keeping the text clear, then upload it again."),
  media_inspection_unavailable: (locale) => fileCopy(locale, "文件安全检查暂时不可用", "Media safety inspection is unavailable", "请稍后重试，或联系管理员。", "Try again later or contact your administrator."),
  media_inspection_busy: (locale) => fileCopy(locale, "文件安全检查正忙", "Media safety inspection is busy", "稍等片刻后重试；文件尚未发送给百度。", "Wait briefly and retry. The file has not been sent to Baidu."),
  media_inspection_timeout: (locale) => fileCopy(locale, "文件安全检查超时", "Media safety inspection timed out", "优化或拆分文件后重试；文件尚未发送给百度。", "Optimize or split the file, then retry. The file was not sent to Baidu."),
  media_inspection_resource_limit: (locale) => fileCopy(locale, "文件解码超过安全资源上限", "File decoding exceeds the safe resource limit", "缩小图片或拆分 PDF 后重试，持续失败时联系管理员。", "Reduce the image or split the PDF, then retry. Contact an administrator if it persists."),
  media_inspection_failed: (locale) => fileCopy(locale, "文件未通过安全检查", "Media safety inspection failed", "检查文件是否损坏或加密，并重新导出。", "Check whether the file is damaged or encrypted, then export it again."),
  pdf_processing_unavailable: (locale) => fileCopy(locale, "服务器暂时不能处理 PDF", "PDF processing is unavailable on the server", "请稍后重试，或将文件转为图片或 TXT 后上传。", "Try again later, or upload the content as images or TXT."),
  pdf_extraction_busy: (locale) => fileCopy(locale, "PDF 读取服务正忙", "PDF extraction is busy", "稍等片刻后直接重试；原文件已经保存。", "Wait briefly and retry; the original file is already saved."),
  pdf_extraction_timeout: (locale) => fileCopy(locale, "PDF 读取超时", "PDF extraction timed out", "拆分或优化 PDF 后重试。", "Split or optimize the PDF, then retry."),
  pdf_page_limit_exceeded: (locale) => fileCopy(locale, "PDF 页数超过上限", "The PDF exceeds the page limit", "拆分 PDF 后重新上传。", "Split the PDF and upload again."),
  pdf_character_limit_exceeded: (locale) => fileCopy(locale, "PDF 文字量超过上限", "The PDF exceeds the text limit", "拆分 PDF 后重新上传。", "Split the PDF and upload again."),
  pdf_extraction_failed: (locale) => fileCopy(locale, "PDF 内容无法读取", "The PDF could not be read", "检查文件是否损坏或加密，并尝试重新导出。", "Check whether the file is damaged or encrypted, and export it again."),
  pdf_ocr_render_failed: (locale) => fileCopy(locale, "扫描 PDF 无法转成 OCR 页面", "The scanned PDF could not be rendered for OCR", "尝试重新导出 PDF，或逐页转为清晰图片。", "Export the PDF again, or convert each page to a clear image."),
  submission_result_unavailable: (locale) => ({
    title: tx(locale, "未取得这份文件的处理结果", "No recorded result for this file"),
    description: tx(locale, "无法确认这份文件是否已处理。", "We could not verify whether this file was processed."),
    nextStep: tx(locale, "请重试未完成的文件。", "Retry the unfinished files."),
  }),
  submission_retry_source_unavailable: (locale) => ({
    title: tx(locale, "这份原件无法读取", "This original file is unavailable"),
    description: tx(locale, "未将这份文件发送给模型。", "This file was not sent to the model."),
    nextStep: tx(locale, "请重新选择原件。", "Select the original file again."),
  }),
  submission_archive_processing_unavailable: (locale, source) => ({
    title: tx(locale, "压缩包内文件暂时无法处理", "Archive member processing is temporarily unavailable"),
    description: source.failure_phase === "archive"
      ? tx(locale, "这份文件未能从压缩包中取出，本轮尚未进入作答识别。原文件已保留。", "This file could not be extracted. Recognition did not start for it on this attempt. The original is preserved.")
      : tx(locale, "服务器未能解压或读取这份文件。原文件已保留。", "The server could not extract or read this file. The original is preserved."),
    nextStep: tx(locale, "请稍后重试。如果仍然失败，请联系管理员。", "Retry later. Contact your administrator if the problem persists."),
  }),
  submission_archive_empty: (locale) => archiveCopy(locale, "压缩包中没有学生文件", "The archive contains no student files", "确认压缩包不是空的，且文件没有全部放在系统隐藏目录中。", "Make sure the archive is not empty and files are not all in hidden system folders."),
  submission_programming_multiple_files: (locale) => ({
    title: tx(locale, "多份源码的学生归属需要核对", "Check which source files belong to each student"),
    description: programmingArchiveGuidance(locale),
  }),
  submission_archive_directories_only: (locale) => archiveCopy(locale, "压缩包中只找到目录，没有学生文件", "The archive contains folders but no student files", "普通多层文件夹可以读取；请确认文件夹中包含 PDF 等受支持文件后重新打包上传。", "Ordinary nested folders are supported. Include supported files such as PDFs inside the folders, then repack and upload."),
  submission_archive_nested_unsupported: (locale) => archiveMemberCopy(locale, "压缩包内仍是压缩包，暂不支持继续解压", "This archive member is another archive and cannot be unpacked", "请先解压内层压缩包，再将其中的 PDF 等受支持文件重新打包上传；可以保留普通文件夹。", "Unpack the inner archive first, then repack its supported files, such as PDFs, and upload again. Ordinary folders can be retained."),
  submission_archive_invalid: (locale) => archiveCopy(locale, "压缩包损坏或结构不安全", "The archive is damaged or unsafe", "请重新打包为未加密的 ZIP 后上传。", "Create a new, unencrypted ZIP and upload it again."),
  submission_archive_limit_exceeded: (locale) => archiveCopy(locale, "压缩包超过安全上限", "The archive exceeds a safety limit", "减少文件数量、单文件大小或解压后总体积，再重新上传。", "Reduce file count, member size, or total expanded size, then upload again."),
  submission_archive_member_too_large: (locale) => archiveMemberCopy(locale, "压缩包中的这份文件过大", "This archive member is too large", "每份作答最多 20 MiB。只压缩或拆分这份文件后重新打包；同包其他健康文件已经继续处理。", "Each answer can be up to 20 MiB. Compress or split only this member, then rebuild the archive. Other healthy members continued processing."),
  submission_archive_member_unreadable: (locale) => archiveMemberCopy(locale, "压缩包中的这份文件无法读取", "This archive member could not be read", "重新导出这份文件并重新打包；系统保留了整个原始压缩包供核对。", "Export this member again and rebuild the archive. The original container was preserved for review."),
  submission_archive_member_unsafe_path: (locale) => archiveMemberCopy(locale, "压缩包成员路径不安全", "This archive member has an unsafe path", "压缩包无法读取，请将学生文件重新打包为 ZIP 后上传。", "The archive could not be read. Repack the student files as a ZIP and upload it again."),
};

function parsedCopy(locale: Locale, source: SubmissionSourceOutcome): SubmissionSourceReasonCopy {
  return {
    title: source.unknown_question_ids.length
      ? tx(locale, "已识别，部分题号未匹配", "Recognized with some unmatched question IDs")
      : tx(locale, "识别成功", "Recognized"),
    description: tx(
      locale,
      `已对应 ${source.matched_answer_count} 道当前任务题目。`,
      `${source.matched_answer_count} answer(s) matched the current task.`,
    ),
    nextStep: source.unknown_question_ids.length
      ? tx(locale, `未匹配题号：${source.unknown_question_ids.join("、")}。`, `Unmatched IDs: ${source.unknown_question_ids.join(", ")}.`)
      : undefined,
  };
}

function providerCopy(locale: Locale, source: SubmissionSourceOutcome, zhTitle: string, enTitle: string, zhStep: string, enStep: string): SubmissionSourceReasonCopy {
  const isOcr = source.failure_phase === "ocr";
  return {
    title: tx(locale, isOcr ? `OCR：${zhTitle}` : zhTitle, isOcr ? `OCR: ${enTitle}` : enTitle),
    description: tx(locale, isOcr ? "原文件已保存，但本次 OCR 模型调用没有得到可用结果。" : "原文件已保存，但本次模型调用没有得到可用结果。", isOcr ? "The original is saved, but this OCR model call produced no usable result." : "The original file is saved, but this model call produced no usable result."),
    nextStep: tx(locale, zhStep, enStep),
  };
}

function fileCopy(locale: Locale, zhTitle: string, enTitle: string, zhStep: string, enStep: string): SubmissionSourceReasonCopy {
  return {
    title: tx(locale, zhTitle, enTitle),
    description: tx(locale, "原文件已保存，但读取阶段没有得到可供识别的正文。", "The original is saved, but the read stage produced no usable text."),
    nextStep: tx(locale, zhStep, enStep),
  };
}

function archiveCopy(locale: Locale, zhTitle: string, enTitle: string, zhStep: string, enStep: string): SubmissionSourceReasonCopy {
  return {
    title: tx(locale, zhTitle, enTitle),
    description: tx(locale, "压缩包未处理完成，原文件已保留。", "The archive could not be fully processed. The original is saved."),
    nextStep: tx(locale, zhStep, enStep),
  };
}

function archiveMemberCopy(locale: Locale, zhTitle: string, enTitle: string, zhStep: string, enStep: string): SubmissionSourceReasonCopy {
  return {
    title: tx(locale, zhTitle, enTitle),
    description: tx(locale, "这份文件未能处理，原始压缩包和其他文件已保留。", "This file could not be processed. The original archive and other files are retained."),
    nextStep: tx(locale, zhStep, enStep),
  };
}

function tx(locale: Locale, zh: string, en: string): string {
  return locale === "en-US" ? en : zh;
}

function recognitionFileCopy(locale: Locale): SubmissionSourceReasonCopy {
  return fileCopy(locale, "原文件格式或页码需要检查", "Check source format or page range", "核对文件是否损坏、加密或含多帧图片；重新导出 PDF/PNG，或修正页码后再上传。", "Check for damage, encryption or multi-frame images. Export PDF/PNG or correct the page range before uploading again.");
}

function recognitionLimitCopy(locale: Locale): SubmissionSourceReasonCopy {
  return { title: tx(locale, "达到本次识别资源上限", "Recognition resource limit reached"), description: tx(locale, "已达到处理上限，请缩小范围后重试。已识别内容已保留。", "The processing limit was reached. Reduce the scope and try again. Recognized content is retained."), nextStep: tx(locale, "缩小题目或页码范围，重试未完成部分。", "Narrow the question or page range and retry the unfinished parts.") };
}

function recognitionProcessingCopy(locale: Locale): SubmissionSourceReasonCopy {
  return fileCopy(locale, "本次文件处理未完成", "File processing did not complete", "请稍后重试读取；若仍失败，请核对原件或联系管理员。", "Please try reading the file again later. If it still fails, check the original or contact an administrator.");
}

function recognitionOptInCopy(locale: Locale): SubmissionSourceReasonCopy {
  return { title: tx(locale, "此资料尚未启用图像识别", "Image recognition is not enabled for this material"), description: tx(locale, "当前资料需要视觉读取，尚未提交模型调用。", "This material needs visual reading; no model request was submitted."), nextStep: tx(locale, "请重新提交资料或改用纯文本。", "Submit the material again or use plain text.") };
}

function recognitionProviderCopy(locale: Locale): SubmissionSourceReasonCopy {
  return { title: tx(locale, "需要匹配的识别或解析模型", "A compatible recognition or parsing model is required"), description: tx(locale, "请选择可用的识别模型后重试。", "Select an available recognition model and try again."), nextStep: tx(locale, "核对本阶段已选模型及凭据；专用 OCR 的结果需要另行选择结构化解析模型。", "Check the selected stage model and credentials. Dedicated OCR output needs a separately selected structured parser.") };
}

function recognitionReviewCopy(locale: Locale): SubmissionSourceReasonCopy {
  return { title: tx(locale, "识别结果需要核对", "Recognition needs review"), description: tx(locale, "内容仍有疑点或结构不完整，不表示学生答错。", "The content is uncertain or incomplete; this is not a student mistake."), nextStep: tx(locale, "请对照原文件核对作答，并修正或确认。", "Compare the answers with the original, then correct or confirm them.") };
}

function recognitionStateCopy(locale: Locale): SubmissionSourceReasonCopy {
  return { title: tx(locale, "识别状态需要核实", "Verify recognition state"), description: tx(locale, "任务仍在处理，或来源、模型及执行状态已变化。系统没有自动重提不确定调用。", "The job is still running, or its source, model or execution state changed. Uncertain calls were not resubmitted automatically."), nextStep: tx(locale, "先刷新任务状态；如持续停滞，携带任务编号核对已提交调用后再决定是否重试。", "Refresh the job first. If it remains stuck, verify submitted calls using the job ID before retrying.") };
}

function recognitionStorageCopy(locale: Locale): SubmissionSourceReasonCopy {
  return { title: tx(locale, "已保存的识别资料暂不可用", "Saved recognition data is unavailable"), description: tx(locale, "原件或缓存证据的可用性与版本校验未通过，没有使用不匹配内容。", "Source or cached-evidence availability/version validation failed; mismatched content was not used."), nextStep: tx(locale, "刷新后核对原件状态；携带任务编号排查存储，不要反复调用模型。", "Refresh and check the original's status. Diagnose storage using the job ID instead of repeating model calls.") };
}

function recognitionScopeCopy(locale: Locale): SubmissionSourceReasonCopy {
  return { title: tx(locale, "请缩小或明确识别范围", "Narrow or clarify the recognition scope"), description: tx(locale, "目标题未能可靠定位，或所选范围超过本次上限。", "Target questions were not reliably located or the selected scope exceeded this request's limit."), nextStep: tx(locale, "补充题号及页码，再识别需要的范围；未找到不等于原文不存在。", "Provide question IDs and page hints, then recognize the needed scope. Not located does not mean absent.") };
}
