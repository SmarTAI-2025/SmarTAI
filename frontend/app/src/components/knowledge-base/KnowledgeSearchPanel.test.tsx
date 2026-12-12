import { act, render, screen } from "@testing-library/react";
import userEvent from "@testing-library/user-event";
import { beforeEach, expect, it, vi } from "vitest";
import { KnowledgeSearchPanel } from "./KnowledgeSearchPanel";

const api = vi.hoisted(() => ({ postJSON: vi.fn() }));
vi.mock("@/api/hooks/byok", () => ({
  useByokConnections: () => ({ data: [] }),
  useBindByokModel: () => ({ mutateAsync: vi.fn() }),
  useRefreshByokConnection: () => ({ mutate: vi.fn() }),
}));
vi.mock("@/api/client", () => api);
vi.mock("@/api/hooks/experts", () => ({
  useStageProviders: () => ({ data: [
    { provider_id: "owner-model", provider_type: "zhipu", model: "test-model", enabled: true, scope: "owner" },
    { provider_id: "sm_classroom", provider_type: "platform", model: "Classroom", enabled: true, scope: "shared", is_shared: true },
    { provider_id: "sm_disabled", provider_type: "platform", model: "Disabled", enabled: false, scope: "shared", is_shared: true },
    { provider_id: "ocr-only", provider_kind: "ocr", enabled: true },
  ] }),
}));
vi.mock("@/i18n/I18nProvider", () => ({ useI18n: () => ({ locale: "en-US" }) }));
vi.mock("./KnowledgeCitationPreview", () => ({ KnowledgeCitationPreview: () => <span>Citation</span> }));
beforeEach(() => api.postJSON.mockReset());

it("searches inside a settings form without submitting the settings", async () => {
  api.postJSON.mockResolvedValue({ matches: [] });
  const saveSettings = vi.fn((event) => event.preventDefault());
  render(<form onSubmit={saveSettings}><KnowledgeSearchPanel documentIds={["book"]} /></form>);
  await userEvent.type(screen.getByRole("textbox", { name: "Search terms or question" }), "even order{Enter}");
  expect(await screen.findByRole("status")).toHaveTextContent("No matching passages");
  await userEvent.click(screen.getByRole("button", { name: "Search" }));
  expect(api.postJSON).toHaveBeenCalledTimes(2);
  expect(saveSettings).not.toHaveBeenCalled();
  expect(document.querySelectorAll("form")).toHaveLength(1);
});

it("searches selected materials only on submission and reports an honest empty result", async () => {
  api.postJSON.mockResolvedValue({ matches: [] });
  render(<KnowledgeSearchPanel documentIds={["book"]} />);
  expect(api.postJSON).not.toHaveBeenCalled();
  await userEvent.type(screen.getByRole("textbox", { name: "Search terms or question" }), "group homomorphism");
  await userEvent.click(screen.getByRole("button", { name: "Search" }));
  expect(await screen.findByRole("status")).toHaveTextContent("No matching passages");
  expect(api.postJSON).toHaveBeenCalledWith("/knowledge/search", { query: "group homomorphism", document_ids: ["book"], limit: 5 }, { _authScope: "teacher" });
});

it("discards a response after the material selection changes", async () => {
  let resolve!: (value: unknown) => void;
  api.postJSON.mockReturnValue(new Promise((done) => { resolve = done; }));
  const view = render(<KnowledgeSearchPanel documentIds={["old"]} />);
  await userEvent.type(screen.getByRole("textbox", { name: "Search terms or question" }), "algebra");
  await userEvent.click(screen.getByRole("button", { name: "Search" }));
  view.rerender(<KnowledgeSearchPanel documentIds={["new"]} />);
  await act(async () => resolve({ matches: [{ content: "stale", citation: { citation_id: "old" } }] }));
  expect(screen.queryByText("stale")).not.toBeInTheDocument();
});

it.each(["owner-model", "sm_classroom"])("requests the selected model %s and keeps fallback visible", async (model) => {
  api.postJSON
    .mockResolvedValueOnce({ matches: [], query_plan: { status: "rewrite_timeout", provider_calls: 1 } })
    .mockResolvedValueOnce({ matches: [], query_plan: { status: "rewritten", provider_calls: 1 } })
    .mockResolvedValueOnce({ matches: [], query_plan: { status: "rewritten", provider_calls: 0, cached: true } });
  render(<KnowledgeSearchPanel documentIds={["book"]} />);
  const preset = screen.getByRole<HTMLSelectElement>("combobox", { name: "Preset name" });
  const options = Array.from(preset.options, option => option.value);
  expect(options).toEqual(["", "owner-model", "sm_classroom"]);
  await userEvent.selectOptions(preset, model);
  expect(api.postJSON).not.toHaveBeenCalled();
  expect(screen.getByText(/Only your query is sent/)).toBeInTheDocument();
  await userEvent.type(screen.getByRole("textbox", { name: "Search terms or question" }), "中文查询");
  await userEvent.click(screen.getByRole("button", { name: "Search" }));
  expect(await screen.findByRole("alert")).toHaveTextContent("showing local search results");
  expect(screen.getByText(/Model calls this search: 1/)).not.toHaveTextContent("Reused query");
  await userEvent.click(screen.getByRole("button", { name: "Search" }));
  expect(screen.queryByRole("alert")).not.toBeInTheDocument();
  expect(screen.getByText(/Model calls this search: 1/)).not.toHaveTextContent("Reused query");
  await userEvent.click(screen.getByRole("button", { name: "Search" }));
  expect(await screen.findByText(/Model calls this search: 0/)).toHaveTextContent("Reused query");
  expect(api.postJSON).toHaveBeenCalledTimes(3);
  expect(api.postJSON).toHaveBeenCalledWith("/knowledge/search", { query:"中文查询", document_ids:["book"], limit:5, query_provider_id:model }, { _authScope: "teacher" });
});

it("hides a late answer after editing the question and forgets hits on a new version", async () => {
  let resolve!: (value: unknown) => void;
  api.postJSON.mockReturnValue(new Promise((done) => { resolve = done; }));
  const view = render(<KnowledgeSearchPanel documentIds={["book"]} revision="1" />);
  const box = screen.getByRole("textbox", { name: "Search terms or question" });
  await userEvent.type(box, "1.1.5{Enter}0");
  await act(async () => resolve({ matches: [{ content: "stale", citation: { citation_id: "old" } }] }));
  expect(screen.queryByText("stale")).not.toBeInTheDocument();
  expect(api.postJSON).toHaveBeenCalledTimes(1);
  await userEvent.type(box, "{Enter}");
  expect(await screen.findByText("stale")).toBeInTheDocument();
  expect(screen.getByText(/passages may have different conditions/)).toBeVisible();
  view.rerender(<KnowledgeSearchPanel documentIds={["book"]} revision="2" />);
  expect(screen.queryByText("stale")).not.toBeInTheDocument();
  expect(screen.queryByText(/passages may have different conditions/)).not.toBeInTheDocument();
});

it("distinguishes incomplete indexing from an empty search", async () => {
  api.postJSON.mockResolvedValueOnce({ matches: [], documents: [{ status: "processing", chunk_count: 0 }] })
    .mockResolvedValueOnce({ matches: [], documents: [{ status: "partial", chunk_count: 1 }] });
  render(<KnowledgeSearchPanel documentIds={["book"]} />);
  await userEvent.type(screen.getByRole("textbox", { name: "Search terms or question" }), "limits{Enter}");
  expect(await screen.findByText(/Nothing indexed yet/)).toBeInTheDocument();
  expect(screen.queryByText(/No matching/)).not.toBeInTheDocument();
  await userEvent.click(screen.getByRole("button", { name: "Search" }));
  expect(await screen.findByText(/Only indexed portions/)).toBeInTheDocument();
  expect(screen.getByText(/No matching/)).toBeInTheDocument();
});
