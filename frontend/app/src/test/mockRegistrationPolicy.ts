import { vi } from "vitest";

vi.mock("@/api/client", async original => ({
  ...await original<typeof import("@/api/client")>(),
  getJSON: vi.fn().mockResolvedValue({ invite_required: true }),
}));
