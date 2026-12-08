import { render, screen } from "@testing-library/react";
import userEvent from "@testing-library/user-event";
import { describe, expect, it, vi } from "vitest";
import type { ExpertConfig } from "@/types";
import { StageProviderSelect } from "./StageProviderSelect";

vi.mock("@/api/hooks/byok", () => ({
  useByokConnections: () => ({ data: [{ id: "personal", enabled: true, display_name: "My key",
    provider_type: "openai", models: [], catalog_status: "empty" }] }),
  useBindByokModel: () => ({}),
  useRefreshByokConnection: () => ({}),
}));

const experts: ExpertConfig[] = [
  {
    provider_id: "provider-default",
    provider_type: "openai",
    model: "gpt-test",
    enabled: true,
    is_default: true,
    max_concurrent: 5,
    rpm: 0,
  },
  {
    provider_id: "provider-vision",
    provider_type: "gemini",
    model: "gemini-vision-test",
    enabled: true,
    is_default: false,
    max_concurrent: 5,
    rpm: 0,
  },
  {
    provider_id: "ocr:baidu_unlimited_ocr:record-1",
    provider_type: "baidu_unlimited_ocr",
    provider_kind: "ocr",
    credential_id: "record-1",
    model: "unlimited-ocr-parser",
    enabled: true,
    is_default: false,
    max_concurrent: 1,
    rpm: 0,
  },
];

describe("StageProviderSelect", () => {
  it.each([true, false])("applies the empty preset on return only when it is a valid choice (allowEmpty=%s)", async (allowEmpty) => {
    const onChange = vi.fn();
    const onApplyingChange = vi.fn();
    render(<StageProviderSelect id="retry" label="Retry model" hint="" locale="en-US" allowByok
      experts={experts} value="provider-default" allowEmpty={allowEmpty}
      onChange={onChange} onApplyingChange={onApplyingChange} />);
    const mode = screen.getByLabelText("Select by");
    await userEvent.selectOptions(mode, "key");
    await userEvent.selectOptions(screen.getByLabelText("Key name"), "personal");
    expect(onApplyingChange).toHaveBeenLastCalledWith(true);
    expect(onChange).not.toHaveBeenCalled();
    await userEvent.selectOptions(mode, "preset");
    expect(screen.getByLabelText("Preset name")).toHaveValue("");
    expect(onApplyingChange).toHaveBeenLastCalledWith(!allowEmpty);
    if (allowEmpty) expect(onChange).toHaveBeenCalledExactlyOnceWith("");
    else expect(onChange).not.toHaveBeenCalled();
  });

  it("preserves a teacher's in-progress key selection when the shared model list arrives", async () => {
    const props = { id: "picker", label: "Model", hint: "", locale: "en-US" as const,
      value: "", allowByok: true, onChange: vi.fn() };
    const view = render(<StageProviderSelect {...props} experts={[]} />);
    await userEvent.selectOptions(screen.getByLabelText("Key name"), "personal");
    view.rerender(<StageProviderSelect {...props} experts={[{ ...experts[0]!, is_shared: true }]} />);
    expect(screen.getByLabelText("Select by")).toHaveValue("key");
    expect(screen.getByLabelText("Key name")).toHaveValue("personal");
    expect(props.onChange).not.toHaveBeenCalled();
  });
  it("uses the same preset and API key fields for platform models without duplicating their names", async () => {
    const shared: ExpertConfig = { ...experts[0]!, provider_id: "shared-reading", model: "Reading",
      shared_model_group_id: "shared-reading", provider_type: "platform", is_shared: true };
    const high: ExpertConfig = { ...shared, provider_id: "shared-high", reasoning_effort: "high" };
    const fixed: ExpertConfig = { ...shared, provider_id: "shared-fixed", shared_model_group_id: "shared-fixed", model: "Fixed" };
    const onChange = vi.fn();
    render(<StageProviderSelect id="shared-model" label="Reading model" hint="" locale="en-US" allowByok
      value={shared.provider_id} experts={[shared, high, fixed, experts[0]!]} onChange={onChange} />);
    const preset = screen.getByLabelText("Preset name");
    expect(preset).toHaveDisplayValue("Platform shared · Reading");
    expect(screen.getAllByRole("option", { name: "Platform shared · Reading" })).toHaveLength(1);
    expect(screen.getByLabelText("Model ID")).toHaveValue("Reading");
    await userEvent.selectOptions(screen.getByLabelText("Reasoning effort"), high.provider_id);
    expect(onChange).toHaveBeenLastCalledWith(high.provider_id);
    expect(preset).toHaveValue(shared.provider_id);

    await userEvent.selectOptions(screen.getByLabelText("Select by"), "key");
    await userEvent.selectOptions(screen.getByLabelText("Key name"), "platform-shared");
    expect(screen.getByLabelText("Key name")).toHaveDisplayValue("Platform shared");
    const model = screen.getByLabelText("Model ID");
    expect(screen.getAllByRole("option", { name: "Reading" })).toHaveLength(1);
    await userEvent.selectOptions(model, fixed.provider_id);
    expect(onChange).toHaveBeenLastCalledWith(fixed.provider_id);
    expect(screen.getByLabelText("Reasoning effort")).toBeDisabled();
    expect(screen.getByLabelText("Reasoning effort")).toHaveDisplayValue("Default");
    await userEvent.selectOptions(model, shared.provider_id);
    await userEvent.selectOptions(screen.getByLabelText("Reasoning effort"), high.provider_id);
    expect(onChange).toHaveBeenLastCalledWith(high.provider_id);
  });

  it("uses short shared names in stage options while preserving the selected provider ID", async () => {
    const shared = ["Reading", "Grading"].map((model, index) => ({
      ...experts[0]!, provider_id: "sm_" + String(index).padStart(24, "0"), provider_type: "platform",
      model, is_shared: true, resolved_display_name: "Private upstream", endpoint_descriptor: "relay.example",
    }));
    const onChange = vi.fn();
    render(<StageProviderSelect id="shared-stage" label="题目准备模型" hint="" experts={shared}
      value={shared[0]!.provider_id} locale="zh-CN" onChange={onChange} />);
    for (const expert of shared) {
      const option = screen.getByRole("option", { name: new RegExp(`^${expert.model}`) });
      expect(option).not.toHaveTextContent("relay.example");
      expect(option).not.toHaveTextContent("Private upstream");
      expect(option).toHaveTextContent(`${expert.model} · 默认`);
    }
    const select = screen.getByRole("combobox", { name: "题目准备模型" });
    expect(select).toHaveValue(shared[0]!.provider_id);
    await userEvent.selectOptions(select, shared[1]!.provider_id);
    expect(onChange).toHaveBeenCalledWith(shared[1]!.provider_id);
  });
  it("retains endpoint disambiguation for personal BYOK", () => {
    render(<StageProviderSelect id="personal-stage" label="识别模型" hint="" experts={[{
      ...experts[0]!, is_shared: false, endpoint_descriptor: "relay.example/v1 · OpenAI Chat Completions",
    }]} value="provider-default" locale="en-US" onChange={vi.fn()} />);
    expect(screen.getByRole("option")).toHaveTextContent("relay.example/v1 · OpenAI Chat Completions");
  });
  it("shows the automatic default and lets the teacher explicitly switch stages", async () => {
    const onChange = vi.fn();
    render(
      <StageProviderSelect
        id="recognition-provider"
        label="题目准备模型"
        hint="默认已选，可改选"
        experts={experts}
        value="provider-default"
        locale="zh-CN"
        onChange={onChange}
      />,
    );

    const select = screen.getByRole("combobox", { name: "题目准备模型" });
    expect(select).toHaveValue("provider-default");
    expect(screen.getByRole("option", { name: /默认/ })).toBeInTheDocument();
    await userEvent.selectOptions(select, "provider-vision");
    expect(onChange).toHaveBeenCalledWith("provider-vision");
  });

  it("keeps all three stages independent and does not disable the OCR record", async () => {
    const onQuestionChange = vi.fn();
    const onSubmissionChange = vi.fn();
    const onGradingChange = vi.fn();
    render(
      <>
        <StageProviderSelect
          id="question-provider"
          label="题目准备模型"
          hint=""
          experts={experts}
          value="provider-default"
          locale="zh-CN"
          onChange={onQuestionChange}
        />
        <StageProviderSelect
          id="submission-provider"
          label="作答识别模型"
          hint=""
          experts={experts}
          value="provider-vision"
          locale="zh-CN"
          onChange={onSubmissionChange}
        />
        <StageProviderSelect
          id="grading-provider"
          label="批改模型"
          hint=""
          experts={experts}
          value="ocr:baidu_unlimited_ocr:record-1"
          locale="zh-CN"
          onChange={onGradingChange}
        />
      </>,
    );

    expect(screen.getByRole("combobox", { name: "题目准备模型" })).toHaveValue("provider-default");
    expect(screen.getByRole("combobox", { name: "作答识别模型" })).toHaveValue("provider-vision");
    const grading = screen.getByRole("combobox", { name: "批改模型" });
    expect(grading).toHaveValue("ocr:baidu_unlimited_ocr:record-1");
    expect(screen.getAllByRole("option", { name: /OCR/ }).length).toBe(3);
    expect(grading).toBeEnabled();
    await userEvent.selectOptions(grading, "provider-default");
    expect(onGradingChange).toHaveBeenCalledWith("provider-default");
  });
});
