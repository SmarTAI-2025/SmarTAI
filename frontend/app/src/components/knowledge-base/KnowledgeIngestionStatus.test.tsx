import { act, render, screen, waitFor } from "@testing-library/react";
import userEvent from "@testing-library/user-event";
import { beforeEach, expect, it, vi } from "vitest";
import { KnowledgeIngestionStatus } from "./KnowledgeIngestionStatus";

const api = vi.hoisted(() => ({ getJSON: vi.fn(), postJSON: vi.fn(), postMultipart: vi.fn() }));
const models = vi.hoisted(() => ({ listStageProviders: vi.fn() }));
vi.mock("@/api/experts", () => models);
vi.mock("@/api/hooks/byok", () => ({
  useByokConnections: () => ({ data: [] }),
  useBindByokModel: () => ({ mutateAsync: vi.fn() }),
  useRefreshByokConnection: () => ({ mutate: vi.fn() }),
}));
vi.mock("@/api/client", async (importOriginal) => ({ ...await importOriginal<typeof import("@/api/client")>(), ...api }));
beforeEach(() => { api.getJSON.mockReset(); api.postJSON.mockReset(); api.postMultipart.mockReset(); models.listStageProviders.mockReset().mockResolvedValue([]); });

it.each([true, false])("distinguishes a rejected request from a page processed locally only (zh=%s)", async (zh) => {
  const summary = { id: "run", status: "paused", total_pages: 3, processed_pages: 3, failed_pages: 2 };
  api.getJSON.mockResolvedValue({ summary, pages: [
    { page_number: 1, state: "failed", error_code: "provider_daily_quota_exceeded" },
    { page_number: 2, state: "failed", model_skipped_reason: "provider_daily_quota_exceeded" },
  ], next_offset: null });
  render(<KnowledgeIngestionStatus documentId="book" ingestion={summary} zh={zh} />);
  await userEvent.click(screen.getByText(zh ? "已暂停 · 3/3" : "Paused · 3/3"));
  const skipped = await screen.findByText(zh ? /未发送给模型/ : /Not sent to the model/);
  expect(skipped).toHaveTextContent(/^2:/);
  expect(screen.getByText(/^1:/)).not.toHaveTextContent(/未发送给模型|Not sent to the model/);
});

it("retries missing pages in one click, including requests with no confirmed result", async () => {
  const summary = { id: "run", status: "partial", total_pages: 1, processed_pages: 1, failed_pages: 1 };
  api.getJSON.mockResolvedValue({ summary, pages: [{ page_number: 1, state: "failed", error_code: "provider_submit_uncertain" }], next_offset: null });
  render(<KnowledgeIngestionStatus documentId="book" ingestion={summary} zh />);
  await userEvent.click(screen.getByText("部分可检索 · 1/1"));
  expect(await screen.findByText("未收到结果的请求会重新发出，可能重复计费。")).toBeInTheDocument();
  await waitFor(() => expect(screen.getByRole("button", { name: "重试缺页" })).not.toBeDisabled());
  await userEvent.click(screen.getByRole("button", { name: "重试缺页" }));
  expect(api.postMultipart).toHaveBeenCalledExactlyOnceWith("/knowledge/documents/book/retry-failed", null,
    { fields: { expected_ingestion_id: "run" } });
});

it("does not label a partial book as fully parsed, and loads coverage only on demand", async () => {
  const summary = { id: "run", status: "partial", total_pages: 25, processed_pages: 25, searchable_pages: 24, failed_pages: 1 };
  api.getJSON.mockResolvedValue({ summary, pages: [{ page_number: 25, state: "failed", error_code: "provider_submit_uncertain" }], next_offset: null });
  render(<KnowledgeIngestionStatus documentId="book" status="partial" ingestion={summary} zh />);
  expect(api.getJSON).not.toHaveBeenCalled();
  expect(screen.queryByText("已解析")).not.toBeInTheDocument();
  await userEvent.click(screen.getByText("部分可检索 · 25/25"));
  await screen.findByText("25: 内容不完整 · 未收到模型结果");
  expect(api.getJSON).toHaveBeenCalledWith("/knowledge/documents/book/coverage?offset=0&limit=20&issues_only=true");
});

it.each([null, "knowledge_wall_time_limit_reached"])("resumes paused/timed-out ingestion through an explicit command (%s)", async (error_code) => {
  const summary = { id: "run", status: "paused", total_pages: 1000, processed_pages: 24, error_code };
  api.getJSON.mockResolvedValue({ summary, pages: [], next_offset: null });
  api.postJSON.mockResolvedValue({ status: "queued" });
  render(<KnowledgeIngestionStatus documentId="book" status="partial" ingestion={summary} zh />);
  await userEvent.click(screen.getByText(error_code ? "已超时，已完成内容保留 · 24/1000" : "已暂停 · 24/1000"));
  await waitFor(() => expect(screen.getByRole("button", { name: "继续处理" })).not.toBeDisabled());
  expect(api.postJSON).not.toHaveBeenCalled();
  await userEvent.click(screen.getByRole("button", { name: "继续处理" }));
  expect(api.postJSON).toHaveBeenCalledWith("/knowledge/documents/book/resume", { expected_ingestion_id: "run" });
});

it("pauses only the ingestion displayed for the document", async () => {
  const summary = { id: "active", status: "processing" };
  api.getJSON.mockResolvedValue({ summary, pages: [], next_offset: null });
  render(<KnowledgeIngestionStatus documentId="book" ingestion={summary} zh />);
  await userEvent.click(screen.getByText("后台处理中"));
  await userEvent.click(screen.getByRole("button", { name: "暂停处理" }));
  expect(api.postJSON).toHaveBeenCalledExactlyOnceWith("/knowledge/documents/book/cancel", { expected_ingestion_id: "active" });
});

it("refreshes an active retry and stops polling when its current summary is terminal", async () => {
  vi.useFakeTimers();
  try {
    const summary = { id: "retry", status: "queued", processed_pages: 0 };
    api.getJSON.mockResolvedValue({ summary: { ...summary, status: "partial", total_pages: 110,
      processed_pages: 110, searchable_pages: 110, partially_searchable_pages: 110, failed_pages: 110 }, pages: [], next_offset: null });
    const view = render(<KnowledgeIngestionStatus documentId="book" status="failed" ingestion={summary} zh />);
    expect(api.getJSON).not.toHaveBeenCalled();
    await act(async () => { await vi.advanceTimersByTimeAsync(5000); });
    expect(screen.getByText("部分可检索 · 110/110")).toBeInTheDocument();
    await act(async () => { await vi.advanceTimersByTimeAsync(15000); });
    expect(api.getJSON).toHaveBeenCalledTimes(1);
    expect(api.postJSON).not.toHaveBeenCalled();
    view.unmount();
  } finally { vi.useRealTimers(); }
});

it.each([true, false])("only lists gaps in a long book and sends the selected retry model (zh=%s)", async (zh) => {
  const summary = { id: "run", status: "partial", total_pages: 100, processed_pages: 100, searchable_pages: 99, failed_pages: 1 };
  models.listStageProviders.mockResolvedValue([
    { provider_id: "gemini", provider_type: "gemini", model: "gemini-test", enabled: true },
    { provider_id: "replacement", provider_type: "platform", model: "glm-test", enabled: true, is_shared: true },
    { provider_id: "disabled", provider_type: "openai", model: "disabled-model", enabled: false },
  ]);
  api.getJSON.mockResolvedValue({ summary, pages: [
    { page_number: 1, state: "searchable" }, { page_number: 2, state: "searchable_with_warning" },
    { page_number: 3, state: "blank_confirmed" }, { page_number: 99, state: "failed" },
  ], next_offset: null });
  render(<KnowledgeIngestionStatus documentId="book" ingestion={summary} zh={zh} />);
  expect(models.listStageProviders).not.toHaveBeenCalled();
  await userEvent.click(screen.getByText(zh ? "部分可检索 · 100/100" : "Partial coverage · 100/100"));
  const select = await screen.findByRole("combobox", { name: zh ? "配置名称" : "Preset name" });
  await screen.findByRole("option", { name: /glm-test/ });
  expect(screen.queryByRole("option", { name: /disabled-model/ })).not.toBeInTheDocument();
  expect(screen.queryByText(/^1:|^2:|^3:/)).not.toBeInTheDocument();
  expect(screen.getByText(zh ? "99: 内容不完整" : "99: Incomplete")).toBeInTheDocument();
  expect(api.getJSON).toHaveBeenCalledWith("/knowledge/documents/book/coverage?offset=0&limit=20&issues_only=true");
  await userEvent.selectOptions(select, "replacement");
  expect(api.postMultipart).not.toHaveBeenCalled();
  await userEvent.click(screen.getByRole("button", { name: zh ? "重试缺页" : "Retry gaps" }));
  expect(api.postMultipart).toHaveBeenCalledWith("/knowledge/documents/book/retry-failed", null,
    { fields: { expected_ingestion_id: "run", recognition_route_id: "replacement" } });
});

it.each(["complete", "complete_with_warning"])("does not expand a successfully processed document (%s)", async (status) => {
  const view = render(<KnowledgeIngestionStatus documentId="book" ingestion={{ id: "run", status,
    total_pages: 100, processed_pages: 100, searchable_pages: 100, warning_pages: status === "complete" ? 0 : 100 }} zh />);
  expect(view.container.querySelector("details")).toBeNull();
  expect(api.getJSON).not.toHaveBeenCalled();
  expect(models.listStageProviders).not.toHaveBeenCalled();
});

it("offers coverage details for an unsupported Word file without offering a retry", async () => {
  const summary = { id: "run", status: "failed", error_code: "source_docx_incomplete", failed_pages: 1 };
  api.getJSON.mockResolvedValue({ summary, pages: [], next_offset: null });
  render(<KnowledgeIngestionStatus documentId="book" ingestion={summary} zh />);
  await userEvent.click(screen.getByText("处理未完成"));
  await waitFor(() => expect(api.getJSON).toHaveBeenCalled());
  expect(screen.queryByRole("button", { name: "重试缺页" })).not.toBeInTheDocument();
  expect(models.listStageProviders).not.toHaveBeenCalled();
});

it("keeps a failed page visible when the model list is unavailable", async () => {
  const summary = { id: "run", status: "failed", failed_pages: 1 };
  api.getJSON.mockResolvedValue({ summary, pages: [{ page_number: 1, state: "failed" }], next_offset: null });
  models.listStageProviders.mockRejectedValue(new Error("offline"));
  render(<KnowledgeIngestionStatus documentId="book" ingestion={summary} zh />);
  await userEvent.click(screen.getByText("处理未完成"));
  await screen.findByText("模型列表暂不可用，请重新展开。");
  expect(screen.getByText("1: 内容不完整")).toBeInTheDocument();
  expect(screen.getByRole("button", { name: "重试缺页" })).not.toBeDisabled();
});

it("resumes the gaps with the selected model and deduplicates rapid clicks", async () => {
  const summary = { id: "paused", status: "paused", failed_pages: 1 };
  api.getJSON.mockResolvedValue({ summary, pages: [], next_offset: null });
  models.listStageProviders.mockResolvedValue([{provider_id: "new", provider_type: "openai", model: "new-model", enabled: true}]);
  render(<KnowledgeIngestionStatus documentId="book" ingestion={summary} zh />);
  await userEvent.click(screen.getByText("已暂停"));
  await screen.findByRole("option", { name: /new-model/ });
  await userEvent.selectOptions(screen.getByRole("combobox", { name: "配置名称" }), "new");
  const resume = screen.getByRole("button", {name: "继续处理"});
  act(() => { resume.click(); resume.click(); });
  await waitFor(() => expect(api.postJSON).toHaveBeenCalledExactlyOnceWith("/knowledge/documents/book/resume",
    { expected_ingestion_id: "paused", recognition_route_id: "new" }));
});

it.each(["failed", "paused"])("asks for a model only when a text-only read left a visual gap (%s)", async status => {
  const summary = { id: "previous", status, total_pages: 1, processed_pages: 1, failed_pages: 1 };
  api.getJSON.mockResolvedValue({ summary: { ...summary, native_only: true },
    pages: [{ page_number: 1, state: "failed", error_code: "visual_capability_unavailable" }], next_offset: null });
  models.listStageProviders.mockResolvedValue([{ provider_id: "new", provider_type: "openai", model: "new-model", enabled: true }]);
  render(<KnowledgeIngestionStatus documentId="book" ingestion={summary} zh />);
  await userEvent.click(screen.getByText(status === "paused" ? "已暂停 · 1/1" : "处理未完成 · 1/1"));
  await screen.findByText(/未发送给模型/);
  if (status === "paused") expect(screen.getByRole("button", {name: "继续处理"})).toBeDisabled();
  const retry = screen.getByRole("button", { name: "重试缺页" });
  expect(retry).toBeDisabled();
  await userEvent.selectOptions(screen.getByRole("combobox", { name: "配置名称" }), "new");
  expect(api.postMultipart).not.toHaveBeenCalled();
  await userEvent.click(retry);
  expect(api.postMultipart).toHaveBeenCalledExactlyOnceWith("/knowledge/documents/book/retry-failed", null,
    { fields: { expected_ingestion_id: "previous", recognition_route_id: "new" } });
});

it("allows a text-only resume when a visual gap precedes unprocessed pages", async () => {
  const summary = { id: "run", status: "paused", total_pages: 2, processed_pages: 1, failed_pages: 1, native_only: true };
  api.getJSON.mockResolvedValue({ summary, pages: [
    { page_number: 1, state: "failed", error_code: "visual_capability_unavailable" },
    { page_number: 2, state: "unprocessed" },
  ], next_offset: null });
  render(<KnowledgeIngestionStatus documentId="book" ingestion={summary} zh />);
  await userEvent.click(screen.getByText("已暂停 · 1/2"));
  await screen.findByText("2: 待处理");
  await userEvent.click(screen.getByRole("button", { name: "继续处理" }));
  expect(api.postJSON).toHaveBeenCalledExactlyOnceWith("/knowledge/documents/book/resume", { expected_ingestion_id: "run" });
});

it("distinguishes resuming from authorizing a possibly billed second request", async () => {
  const summary = { id: "run", status: "paused", failed_pages: 1 };
  api.getJSON.mockResolvedValue({ summary, pages: [{ page_number: 1, state: "failed", error_code: "provider_submit_uncertain" }], next_offset: null });
  render(<KnowledgeIngestionStatus documentId="book" ingestion={summary} zh />);
  await userEvent.click(screen.getByText("已暂停"));
  expect(await screen.findByText(/继续处理会跳过.*重试缺页.*重复计费/)).toBeVisible();
  expect(api.postMultipart).not.toHaveBeenCalled();
  expect(api.postJSON).not.toHaveBeenCalled();
});
