import { afterEach, expect, it, vi } from "vitest";
import { apiClient } from "./client";
import { updateProblem } from "./tasks";

afterEach(() => vi.restoreAllMocks());

it.each([{ criterion: "Show both directions." }, { review_status: "confirmed" as const }])(
  "waits for the server to finish interpreting the review edit %j",
  async edit => {
    const patch = { ...edit, expected_workflow_revision: 4 };
    const response = { status: "ok", q_id: "q4", workflow_revision: 5 };
    const put = vi.spyOn(apiClient, "put").mockResolvedValue({ data: response });

    await expect(updateProblem("algebra", "q4", patch)).resolves.toEqual(response);
    expect(put).toHaveBeenCalledWith("/tasks/algebra/problems/q4", patch, { timeout: 0 });
  },
);
