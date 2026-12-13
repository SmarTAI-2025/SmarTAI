import { fireEvent, render, screen, waitFor } from "@testing-library/react";
import { MemoryRouter, Route, Routes } from "react-router-dom";
import { beforeEach, describe, expect, it, vi } from "vitest";
import { APIError } from "@/api/client";
import { QuestionMaterialImportPage } from "./QuestionMaterialImportPage";

vi.mock("@/api/hooks/byok", () => ({
  useByokConnections: () => ({ data: [] }),
  useBindByokModel: () => ({ mutateAsync: vi.fn() }),
  useRefreshByokConnection: () => ({ mutate: vi.fn() }),
}));

const preflight = vi.hoisted(() => vi.fn());
const start = vi.hoisted(() => vi.fn());
vi.mock("@/api/hooks", () => ({
  useTask: () => ({ isSuccess: true, data: { task_id: "task-1", status: "problems_ready", course_id: "course-1" } }),
  useExperts: () => ({ isSuccess: true, data: [{ provider_id: "fixture-text", provider_type: "openai", model: "fixture-text", enabled: true }] }),
  usePreflightMaterialImport: () => ({ mutateAsync: preflight, isPending: false }),
  useStartMaterialImport: () => ({ mutateAsync: start, isPending: false }),
  useProblemSourceLibrary: () => ({ data: { items: [] } }),
}));
vi.mock("@/i18n/I18nProvider", () => ({ useI18n: () => ({ locale: "zh-CN" }) }));
vi.mock("@/hooks/useDraftProtection", () => ({ useDraftProtection: () => ({ isCurrent: () => true, clear: vi.fn(), conflict: null }) }));
vi.mock("@/hooks/useProblemDraftReferences", () => ({ useProblemDraftReferences: () => ({ blocked: false }) }));
vi.mock("@/components/new-task/NewTaskStepper", () => ({ NewTaskStepper: () => null }));

function openUpload() {
  const rendered = render(<MemoryRouter initialEntries={["/tasks/task-1/questions/import"]}><Routes><Route path="/tasks/:taskId/questions/import" element={<QuestionMaterialImportPage />} /></Routes></MemoryRouter>);
  fireEvent.click(screen.getByRole("button", { name: "上传新文件" }));
  return rendered.container.querySelector<HTMLInputElement>('input[type="file"]')!;
}

beforeEach(() => { vi.clearAllMocks(); vi.spyOn(window, "alert").mockImplementation(() => {}); });

describe("bulk material upload contracts", () => {
  it.each(["json", "csv"])("updates %s acceptance by target and preserves a now-incompatible selection without submitting", extension => {
    const input = openUpload();
    expect(input.accept).not.toContain(`.${extension}`);
    expect(screen.getByText(/单个文件最大 20 MiB/)).toBeInTheDocument();
    fireEvent.click(screen.getByRole("button", { name: "编程题测试样例" }));
    expect(input.accept).toContain(`.${extension}`);
    fireEvent.change(input, { target: { files: [new File([extension === "json" ? "{}" : "input,expected\n1,2"], `cases.${extension}`)] } });
    expect(screen.getByText(new RegExp(`已选择：cases\\.${extension}`))).toBeInTheDocument();
    expect(screen.getByLabelText("同时保存到课程资料库")).toBeDisabled();
    fireEvent.click(screen.getByRole("button", { name: "编程题测试样例" }));
    expect(input.accept).not.toContain(`.${extension}`);
    expect(screen.getByText(new RegExp(`已选择：cases\\.${extension}`))).toBeInTheDocument();
    expect(screen.getByRole("alert")).toHaveTextContent("当前资料类型不支持");
    fireEvent.click(screen.getByRole("button", { name: "开始导入并匹配到题目" }));
    expect(preflight).not.toHaveBeenCalled();
    expect(start).not.toHaveBeenCalled();
  });
  it("discards an invalidated preflight token and keeps the file for the next click", async () => {
    const input = openUpload();
    const file = new File(["1. sample"], "answers.txt");
    fireEvent.change(input, { target: { files: [file] } });
    preflight.mockResolvedValueOnce({ source_token: "old" }).mockResolvedValueOnce({ source_token: "fresh" });
    start.mockRejectedValue(new APIError(409, "changed", { detail: { code: "recognition_route_changed" } }));
    const button = screen.getByRole("button", { name: "开始导入并匹配到题目" });
    fireEvent.click(button);
    fireEvent.click(button);
    await screen.findByText("模型配置已变化，未发送解析请求。请核对模型后重新提交。");
    expect(start).toHaveBeenCalledTimes(1);
    fireEvent.click(button);
    await waitFor(() => expect(start).toHaveBeenLastCalledWith({ taskId: "task-1", sourceToken: "fresh" }));
    expect(preflight).toHaveBeenLastCalledWith(expect.objectContaining({ file }));
  });
  it("rejects empty and oversized files before preflight", () => {
    const input = openUpload();
    fireEvent.change(input, { target: { files: [new File([], "empty.txt")] } });
    expect(screen.getByRole("alert")).toHaveTextContent("0 字节");
    const file = new File(["x"], "large.pdf");
    Object.defineProperty(file, "size", { value: 20 * 1024 * 1024 + 1 });
    fireEvent.change(input, { target: { files: [file] } });
    expect(screen.getByRole("alert")).toHaveTextContent("20 MiB");
    expect(preflight).not.toHaveBeenCalled();
  });
  it("allows images for every target and preserves the explicit save-to-library choice", () => {
    const input = openUpload();
    expect(input.accept).toContain(".png");
    fireEvent.click(screen.getByLabelText("同时保存到课程资料库"));
    fireEvent.change(input, { target: { files: [new File(["image"], "scan.png")] } });
    expect(screen.getByLabelText("同时保存到课程资料库")).not.toBeDisabled();
    expect(screen.getByLabelText("同时保存到课程资料库")).toBeChecked();
    expect(screen.getByText(/图片需视觉\/OCR 模型后台识别后才可检索/)).toBeInTheDocument();
  });
});
