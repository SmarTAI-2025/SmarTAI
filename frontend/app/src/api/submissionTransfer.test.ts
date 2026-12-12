import { AxiosError, type InternalAxiosRequestConfig } from "axios";
import { afterEach, expect, it, vi } from "vitest";
import { apiClient, setAuthToken } from "./client";
import { parseSubmissions } from "./tasks";
import { TeacherUploadSession, UploadSessionChanged } from "./submissionTransfer";

const adapter = apiClient.defaults.adapter;
const upload = () => ({ taskId: "T", expectedWorkflowRevision: 3, file: new File(["work"], "S1.txt") });
const response = (config: InternalAxiosRequestConfig, data: unknown, status = 200) =>
  ({ data, config, status, statusText: "", headers: {} });

afterEach(() => {
  apiClient.defaults.adapter = adapter;
  vi.useRealTimers();
  localStorage.clear();
});

it.each([401, 0, 409, 504])("verifies a committed submission after HTTP %s without posting twice", async status => {
  setAuthToken("valid");
  let id = "";
  const requests: string[] = [];
  apiClient.defaults.adapter = async config => {
    requests.push(config.url!);
    if (config.url === "/auth/refresh") return response(config, { token: "renewed" });
    if (config.method === "get") return response(config, {
      task_id: "T", workflow_revision: 4, input: { job_id: "J", upload_receipt: { id, revision: 3, done: false } },
    });
    id = config.data.get("upload_id");
    if (requests.length > 1) throw new Error("replayed");
    throw new AxiosError("lost", "ERR_NETWORK", config, null, status ? response(config, {}, status) : undefined);
  };
  expect(await parseSubmissions(upload())).toMatchObject({ job_id: "J", status: "already_running" });
  expect(id).toMatch(/^[0-9a-f]{32}$/);
  expect(requests).toEqual(["/tasks/T/parse_submissions", ...(status === 401 ? ["/auth/refresh"] : []),
    "/tasks/T/submission-recognition/input"]);
});

it("keeps the normal timeout and form for server-side original reuse", async () => {
  apiClient.defaults.adapter = async config => {
    expect(config.timeout).toBe(300_000);
    expect(config.data.get("upload_id")).toBeNull();
    return response(config, { status: "started" });
  };
  await parseSubmissions({ ...upload(), file: null, storedFileId: "saved" });
});

it.each([false, true])("rechecks before an explicit resend, including a late receipt (%s)", async late => {
  const input = upload();
  let reads = 0;
  const ids: string[] = [];
  apiClient.defaults.adapter = async config => {
    if (config.method === "post") {
      ids.push(config.data.get("upload_id"));
      if (ids.length === 1) throw new AxiosError("offline", "ERR_NETWORK", config);
      return response(config, { status: "started", task_id: "T", job_id: "new" });
    }
    reads++;
    if (reads === 1) throw new AxiosError("unavailable", "ERR_NETWORK", config);
    const accepted = late && reads === 3;
    return response(config, {
      task_id: "T", workflow_revision: accepted ? 4 : 3,
      input: { filename: "S1.txt", job_id: accepted ? "new" : "old", upload_receipt:
        { id: accepted ? ids[0] : "other", revision: accepted ? 3 : 2, done: true } },
    });
  };
  const check = await parseSubmissions(input).catch(e => e);
  expect(check.action).toBe("check");
  const retry = await parseSubmissions({ ...input, transfer: { previous: check } }).catch(e => e);
  expect(retry.action).toBe("retry");
  expect(ids).toHaveLength(1);
  expect(await parseSubmissions({ ...input, transfer: { previous: retry } }))
    .toMatchObject({ job_id: "new", status: late ? "already_done" : "started" });
  expect(reads).toBe(3);
  expect(ids).toEqual(late ? [ids[0]] : [ids[0], ids[0]]);
});

it.each(["account", "unmount", "task", "version", "other-tab"])("rejects a stale response after %s", async reason => {
  const controller = new AbortController();
  let id: string;
  let reads = 0;
  apiClient.defaults.adapter = async config => {
    if (config.method === "post") {
      id = config.data.get("upload_id");
      if (reason === "account") setAuthToken("different-login");
      if (reason === "unmount") controller.abort();
      throw new AxiosError("lost", "ERR_NETWORK", config);
    }
    reads++;
    return response(config, {
      task_id: reason === "task" ? "other" : "T", workflow_revision: 4,
      input: { job_id: "J", upload_receipt: {
        id: reason === "other-tab" ? "new" : id, revision: reason === "version" ? 2 : 3, done: true,
      } },
    });
  };
  const error = await parseSubmissions({ ...upload(), transfer: { signal: controller.signal } }).catch(e => e);
  const cancelled = reason === "account" || reason === "unmount";
  if (reason === "account") expect(error).toBeInstanceOf(UploadSessionChanged);
  else expect(error).toMatchObject(cancelled ? { name: "AbortError" } : reason === "task" ? { action: "check" } : { status: 409 });
  expect(reads).toBe(cancelled ? 0 : 1);
});

function largeUpload() {
  const input = upload();
  Object.defineProperty(input.file, "size", { value: 150 * 1024 * 1024 });
  return input;
}

it.each([-1, 30, 1800])("refreshes before a large transfer only for an expiring session (%s seconds)", async seconds => {
  setAuthToken("x." + btoa(JSON.stringify({ exp: Date.now() / 1000 + seconds })) + ".x");
  const requests: string[] = [];
  apiClient.defaults.adapter = async config => {
    requests.push(config.url!);
    if (config.url === "/auth/refresh") return response(config, { token: "renewed" });
    if (seconds < 100) expect(config.headers.Authorization).toBe("Bearer renewed");
    return response(config, { task_id: "T", job_id: "new", status: "started" });
  };
  await parseSubmissions(largeUpload());
  expect(requests).toEqual([...(seconds < 100 ? ["/auth/refresh"] : []), "/tasks/T/parse_submissions"]);
});

it.each(["initial", "stalled", "waiting"])("bounds %s time and verifies exactly once", async stage => {
  vi.useFakeTimers();
  const progress = vi.fn();
  let getCount = 0;
  let post!: InternalAxiosRequestConfig;
  apiClient.defaults.adapter = config => {
    if (config.method === "get") {
      getCount++;
      return Promise.resolve(response(config, { task_id: "T", workflow_revision: 3, input: null }));
    }
    post = config;
    return new Promise((_, reject) => {
      config.signal!.addEventListener!("abort", () => reject(new AxiosError("timeout", "ERR_CANCELED", config)));
    });
  };
  const result = parseSubmissions({ ...largeUpload(), onProgress: progress }).catch(e => e);
  await vi.advanceTimersByTimeAsync(0);
  expect(post.timeout).toBe(25 * 60_000);
  const tick = (loaded: number) => post.onUploadProgress!({ loaded, total: 1000, bytes: 1, lengthComputable: true });
  if (stage !== "initial") {
    for (let i = 1; i <= 5; i++) {
      await vi.advanceTimersByTimeAsync(70_000);
      tick(i);
    }
    tick(999);
    expect(progress).toHaveBeenLastCalledWith(99, expect.anything());
    if (stage === "waiting") tick(1000);
  }
  const budget = stage === "initial" ? 120_000 : stage === "stalled" ? 90_000 : 300_000;
  await vi.advanceTimersByTimeAsync(budget - 1);
  if (stage !== "initial") tick(999);
  expect(post.signal!.aborted).toBe(false);
  await vi.advanceTimersByTimeAsync(1);
  expect(await result).toMatchObject({ action: "retry" });
  expect(getCount).toBe(1);
  expect(vi.getTimerCount()).toBe(0);
});

it.each(["same", "different", "unavailable", "logout"])("checks only a changed login before consuming a 200 reply (%s)", async scenario => {
  setAuthToken("initial");
  const session = new TeacherUploadSession("teacher");
  const calls: string[] = [];
  apiClient.defaults.adapter = async config => {
    calls.push(config.url!);
    if (config.method === "get") {
      expect(config.headers.Authorization).toBe("Bearer rotated");
      if (scenario === "unavailable") throw new AxiosError("offline");
      return response(config, { id: scenario === "same" ? "teacher" : "other" });
    }
    const value = scenario === "logout" ? null : "rotated";
    if (value) localStorage.setItem("smartai_token", value);
    else localStorage.removeItem("smartai_token");
    window.dispatchEvent(new StorageEvent("storage", { key: "smartai_token", newValue: value }));
    config.onUploadProgress!({ loaded: 40, total: 50, bytes: 40, lengthComputable: true });
    return response(config, { task_id: "T", status: "started", job_id: "J" });
  };
  const result = parseSubmissions({ ...upload(), transfer: { session } });
  if (scenario === "same") await expect(result).resolves.toMatchObject({ job_id: "J" });
  else await expect(result).rejects.toBeInstanceOf(UploadSessionChanged);
  expect(calls).toEqual(["/tasks/T/parse_submissions", ...(scenario === "logout" ? [] : ["/auth/me"])]);
});

it("preserves the server's capacity guidance if there is no receipt", async () => {
  apiClient.defaults.adapter = async config => {
    if (config.method === "get") return response(config, { task_id: "T", workflow_revision: 3, input: null });
    throw new AxiosError("busy", "ERR_BAD_RESPONSE", config, null, response(config, { code: "submission_upload_server_busy" }, 503));
  };
  await expect(parseSubmissions(largeUpload())).rejects.toMatchObject({
    status: 503, payload: { code: "submission_upload_server_busy" },
  });
});
