import { render, screen } from "@testing-library/react";
import userEvent from "@testing-library/user-event";
import { expect, it, vi } from "vitest";
import type { Connection, PlatformModel, SharedKey } from "@/api/adminSharedKeys";
import { ModelForm } from "./SharedModelForms";

it("lets an administrator replace a retired effort without recreating the offer or changing its prices", async () => {
  const user = userEvent.setup();
  const submit = vi.fn();
  const connection: Connection = {
    id: "connection", label: "Grok", provider_type: "xai", official: true,
    wire_protocol: "openai_chat_completions", endpoint_identity: "https://api.x.ai/v1",
    manual_efforts: { "grok-4.3": ["none", "low", "medium"] },
  };
  const row: SharedKey = {
    id: "key", label: "Grok Key", source: "admin", enabled: true,
    spent_usd: 0, held_usd: 0, limit_cents: null, upstream_exhausted: false,
    catalog_status: "ready", catalog: [{ id: "grok-4.3", reasoning_efforts: ["low", "medium"] }],
  };
  const existing: PlatformModel = {
    id: "offer", model: "grok-4.3", public_name: "Grok", enabled: true, unavailable: false,
    allow_user_effort: false, reasoning_effort: "high", effort_unavailable: true,
    tariff: { input_rate: 100, cached_rate: 20, write_rate: 150, output_rate: 500 },
  };
  render(<ModelForm connection={connection} row={row} existing={existing} busy={false} submit={submit} cancel={vi.fn()} />);
  const effort = screen.getByRole("combobox", { name: "推理强度" });
  const save = screen.getByRole("button", { name: "保存", exact: true });
  expect(effort).toHaveDisplayValue("原档位不可用，请重新选择");
  expect(screen.queryByRole("option", { name: "固定为 high" })).toBeNull();
  expect(screen.queryByRole("option", { name: "固定为 none" })).toBeNull();
  await user.click(save);
  expect(submit).not.toHaveBeenCalled();

  await user.selectOptions(effort, "user");
  await user.click(save);
  expect(submit).toHaveBeenCalledWith(expect.objectContaining({
    action: "publish", offer_id: "offer", key_id: "key", model: "grok-4.3",
    allow_user_effort: true, reasoning_effort: null, tariff: expect.objectContaining(existing.tariff),
  }));
});
