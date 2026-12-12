import {
  APIError, getAPIErrorCode, getAuthToken, getJSON, normalizeAPIError, postMultipart, refreshAuthToken,
  teacherSessionVersion, type AuthAwareRequestConfig, type UploadOptions,
} from "./client";
import type { SubmissionInput, WorkflowInput } from "./workflowInputs";
import type { TaskMutationResponse } from "@/types";

export type UploadPhase = "preparing" | "uploading" | "waiting" | "checking";
interface Attempt {
  taskId: string;
  id: string;
  revision: number;
  session: TeacherUploadSession;
}

export class UploadSessionChanged extends Error {}

// A storage event may mean another tab renewed this teacher's token, or that
// somebody else signed in. Verify identity before any follow-up or navigation.
export class TeacherUploadSession {
  version = teacherSessionVersion();
  constructor(private readonly owner?: string | null) {}

  async confirm(signal?: AbortSignal) {
    signal?.throwIfAborted();
    const version = teacherSessionVersion();
    if (this.version === version) return;
    if (!this.owner || !getAuthToken()) throw new UploadSessionChanged();
    const user = await getJSON<{ id: string }>("/auth/me", {
      signal, _sessionVersion: version, _skipAuthRefresh: true, params: { check: Date.now() },
    } as AuthAwareRequestConfig).catch(() => null);
    signal?.throwIfAborted();
    if (user?.id !== this.owner || version !== teacherSessionVersion()) throw new UploadSessionChanged();
    this.version = version;
  }
}

export class UnconfirmedUpload extends Error {
  constructor(readonly attempt: Attempt, readonly action: "check" | "retry") {
    super("Submission upload not confirmed");
  }
}

export interface SubmissionTransfer {
  signal?: AbortSignal;
  session?: TeacherUploadSession;
  onPhase?: (phase: UploadPhase) => void;
  previous?: UnconfirmedUpload;
}

function expiresSoon(token: string | null, windowMs: number) {
  // Only a scheduling hint. The server validates the session on every request.
  try {
    const payload = token?.split(".")[1];
    if (!payload) return false;
    const { exp } = JSON.parse(atob(payload.replace(/-/g, "+").replace(/_/g, "/")));
    return typeof exp === "number" && exp * 1000 <= Date.now() + windowMs;
  } catch { return false; }
}

export async function postSubmissionUpload(
  taskId: string, path: string, revision: number, file: File | null,
  upload: UploadOptions, { previous, onPhase, signal, session = new TeacherUploadSession() }: SubmissionTransfer = {},
): Promise<TaskMutationResponse> {
  const attempt = previous?.attempt ?? {
    id: Array.from(crypto.getRandomValues(new Uint8Array(16)), b => b.toString(16).padStart(2, "0")).join(""),
    taskId, revision, session,
  };
  if (attempt.taskId !== taskId) throw new APIError(409, "Task changed", { code: "stale_revision" });
  const ensureCurrent = () => attempt.session.confirm(signal);
  async function verify(refreshToken?: string | null): Promise<TaskMutationResponse | null> {
    await ensureCurrent();
    onPhase?.("checking");
    try {
      if (refreshToken && refreshToken === getAuthToken()) await refreshAuthToken();
      await ensureCurrent();
      const result = await getJSON<WorkflowInput<SubmissionInput>>(
        `/tasks/${encodeURIComponent(taskId)}/submission-recognition/input`,
        { signal, _sessionVersion: attempt.session.version, params: { check: Date.now() } } as AuthAwareRequestConfig,
      );
      await ensureCurrent();
      const receipt = result?.input?.upload_receipt;
      if (result?.task_id === taskId && result.input?.job_id && receipt?.id === attempt.id
          && receipt.revision === attempt.revision && result.workflow_revision > attempt.revision) {
        return { task_id: taskId, job_id: result.input.job_id, status: receipt.done ? "already_done" : "already_running" };
      }
      if (result?.task_id === taskId && result.workflow_revision === attempt.revision && "input" in result) return null;
      if (result?.task_id === taskId && result.workflow_revision > attempt.revision) {
        throw new APIError(409, "Task changed", { code: "stale_revision" });
      }
    } catch (error) {
      if (error instanceof UploadSessionChanged) throw error;
      await ensureCurrent();
      if (error instanceof APIError && error.payload?.code === "stale_revision") throw error;
    }
    throw new UnconfirmedUpload(attempt, "check");
  }

  await ensureCurrent();
  if (previous) {
    // A late commit may have arrived since the last negative read. A recheck
    // never sends bytes unless the teacher explicitly chose to upload again.
    const found = await verify();
    if (found) return found;
    if (previous.action === "check") throw new UnconfirmedUpload(attempt, "retry");
    if (attempt.revision !== revision) throw new APIError(409, "Task changed", { code: "stale_revision" });
  }
  onPhase?.("preparing");
  const large = (file?.size ?? 0) + (upload.files?.roster_file?.size ?? 0) >= 10 * 1024 * 1024;
  const timeout = large ? 25 * 60_000 : 300_000;
  if (expiresSoon(getAuthToken(), large ? timeout : 60_000)) {
    await refreshAuthToken();
    await ensureCurrent();
  }
  const token = getAuthToken();
  const controller = new AbortController();
  const abort = () => controller.abort();
  signal?.addEventListener("abort", abort);
  let timer = setTimeout(abort, large ? 120_000 : timeout);
  let sent = 0;
  let waiting = false;
  try {
    const result = await postMultipart<TaskMutationResponse>(path, file, {
      ...upload,
      fields: { ...upload.fields, upload_id: attempt.id },
      onProgress: (_, event) => {
        if (controller.signal.aborted || waiting || event.loaded <= sent) return;
        sent = event.loaded;
        waiting = !!event.total && sent >= event.total;
        clearTimeout(timer);
        timer = setTimeout(abort, waiting || !large ? 300_000 : 90_000);
        onPhase?.(waiting ? "waiting" : "uploading");
        upload.onProgress?.(event.total ? Math.floor(100 * sent / event.total) : 0, event);
      },
    }, { timeout, signal: controller.signal, _skipAuthRefresh: true, _sessionVersion: attempt.session.version });
    await ensureCurrent();
    if (result?.job_id && result.task_id === taskId && ["started", "already_running", "already_done"].includes(result.status)) {
      return result;
    }
    throw new APIError(0, "Missing upload response");
  } catch (error) {
    if (error instanceof UploadSessionChanged) throw error;
    await ensureCurrent();
    const { status } = normalizeAPIError(error);
    if (status && ![401, 408, 409].includes(status) && status < 500) throw error;
    const found = await verify(status === 401 ? token : null);
    if (found) return found;
    if (status === 409 || (status >= 500 && getAPIErrorCode(error))) throw error;
    throw new UnconfirmedUpload(attempt, "retry");
  } finally {
    clearTimeout(timer);
    controller.abort();
    signal?.removeEventListener("abort", abort);
  }
}
