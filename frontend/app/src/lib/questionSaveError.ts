import { getAPIErrorCode } from "@/api/client";
const tx = (locale: string, zh: string, en: string) => locale === "zh-CN" ? zh : en;

export function questionSaveError(error: unknown, locale: string, action: "save" | "confirm" = "save") {
  const code = getAPIErrorCode(error);
  if (action === "confirm" && code === "invalid_structured_rubric") {
    return tx(locale, "模型未能整理出可用的评分规则。可重新确认再试一次，或修改评分标准后保存。",
      "The model could not turn this into usable scoring rules. Confirm again to retry, or edit and save the rubric.");
  }
  return questionSaveErrorCode(code, locale);
}

export function questionSaveErrorCode(code: string | null | undefined, locale: string) {
  switch (code) {
    case "question_stem_required":
      return tx(locale, "请输入题干后再保存。", "Enter the question before saving.");
    case "question_rubric_review_failed":
      return tx(locale, "新评分标准未通过复核。可继续修改或重试保存。", "The revised rubric did not pass review. Resume editing or try saving again.");
    case "provider_response_invalid":
      return tx(locale, "模型返回的材料未通过校验。可继续修改或重试保存。", "The materials returned by the model did not pass validation. Resume editing or try saving again.");
    case "question_stem_has_other_edits":
      return tx(locale, "请先处理本题其他未保存的修改，再保存。", "Resolve other unsaved edits to this question before saving.");
    case "programming_execution_unavailable":
      return tx(locale, "参考代码暂时无法运行，请保留修改并重试。", "The reference code could not run. Keep your edits and retry.");
    case "code_output_unavailable":
      return tx(locale, "无法核实当前程序的标答，请核对程序、输入和题目要求后重试。", "The reference answer could not be verified. Check the program, input, and question requirements, then retry.");
    case "programming_cases_unavailable":
    case "programming_case_configuration_invalid":
    case "invalid_programming_test_cases":
      return tx(locale, "请核对测试输入、期望结果与当前参考代码。", "Check the test input and expected result against the current reference code.");
    case "programming_reference_conflict":
      return tx(locale, "当前参考代码的运行结果与样例不符，请核对后保存。", "The current reference code produced a different result. Check the example before saving.");
    case "question_preparation_wall_time_limit_reached":
    case "provider_timeout":
      return tx(locale, "更新标答和评分标准超时，请重试保存。", "Updating the answer and rubric timed out. Try saving again.");
    case "no_provider_configured":
    case "recognition_provider_not_enabled":
      return tx(locale, "请先在「模型与 BYOK」启用一个模型，再重新保存。", "Enable a model in Models & BYOK, then try saving again.");
    case "provider_submit_uncertain":
      return tx(locale, "未收到本次保存所需的模型结果。", "No model result was received for this save.");
    case "provider_auth_failed":
    case "provider_permission_denied":
    case "provider_credentials_unavailable":
    case "provider_credentials_required":
      return tx(locale, "请在「模型与 BYOK」检查模型密钥和调用权限，再重新保存。", "Check the model's API key and permissions in Models & BYOK, then try saving again.");
    case "provider_quota_exceeded":
    case "provider_zero_quota":
    case "provider_daily_quota_exceeded":
    case "shared_pool_daily_limit_reached":
    case "shared_pool_sol_daily_limit_reached":
    case "shared_pool_weekly_limit_reached":
      return tx(locale, "请更换可用模型，或等模型额度恢复后再保存。", "Choose another available model, or save again once the model's quota is restored.");
    case "shared_pool_budget_pending":
      return tx(locale, "共享调用正在结算，请稍后再保存。", "Shared calls are settling. Please save again shortly.");
    case "shared_pool_usage_unavailable":
    case "shared_pool_billing_unavailable":
      return tx(locale, "共享模型计费暂不可用，请联系管理员或选择自己的 BYOK 模型。", "Shared billing is unavailable. Contact an administrator or select your own BYOK model.");
    case "shared_pool_request_too_large":
      return tx(locale, "输入超出共享模型单次限制，请减少内容或选择自己的 BYOK 模型。", "Input exceeds the shared request limit. Reduce it or select your own BYOK model.");
    case "provider_model_not_found":
    case "provider_model_or_endpoint_not_found":
      return tx(locale, "请在「模型与 BYOK」核对模型名称和 API Base URL，再重新保存。", "Check the model name and API Base URL in Models & BYOK, then try saving again.");
    case "invalid_alternative_rule":
      return tx(locale, "请核对其他解法的上下限与扣分规则；分数须在 0 与该小问满分之间。", "Check the alternative-method limits and deductions. Scores must be between 0 and this part's maximum.");
    case "programming_test_award_required":
      return tx(locale, "请先在「测试配分」填写分值。填 0 表示测试不单独计分。", "Fill in Test points first. Enter 0 for no separate test award.");
    case "invalid_programming_test_award":
      return tx(locale, "请在「测试配分」填写测试分，并在代码评分规则中分配其余分数。", "Enter Test points separately and allocate the remaining points in the code rubric.");
    case "rubric_placeholder":
      return tx(locale, "请填写实际给分条件和分值，再保存评分标准。", "Enter the scoring criteria and points, then save the rubric.");
    case "invalid_structured_rubric":
      return tx(locale, "模型未能整理出可用的评分规则。可核对分值和给分条件后再试，也可直接重试保存。", "The model could not turn this into usable scoring rules. Check the points and scoring criteria, or try saving again.");
    case "rubric_subpart_points_mismatch":
    case "rubric_subpart_points_missing":
      return tx(locale, "请补全各小问配分，并使合计等于本题满分。", "Complete the points for each part and make their sum equal this question's maximum.");
    case "version_conflict":
    case "workflow_revision_conflict":
    case "stale_revision":
      return tx(locale, "题目已有新版本。请先复制当前修改，刷新核对后再保存。", "A newer version is available. Copy your edits, refresh to review it, then save again.");
    default:
      return tx(locale, "请稍后重试保存。", "Please try saving again shortly.");
  }
}
