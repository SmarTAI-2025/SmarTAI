import axios, { AxiosError, CanceledError, type AxiosProgressEvent, type AxiosRequestConfig } from "axios";
import { setSessionExpired } from "@/lib/sessionExpiry";
import { clearPageDrafts } from "@/lib/pageDraftStore";
import { clearFrontierToken, frontierTaskRequestGeneration, getFrontierGeneration, getFrontierToken, isFrontierExitPending, setFrontierToken } from "@/lib/frontierSession";

export const SMARTAI_TOKEN_STORAGE_KEY = import.meta.env.MODE === "admin" ? "smartai_admin_token" : "smartai_token";

const DEFAULT_BACKEND_URL = import.meta.env.MODE === "admin" ? "/api" : "http://localhost:8000";

export const backendUrl = (
  import.meta.env.VITE_SMARTAI_BACKEND_URL?.trim() || DEFAULT_BACKEND_URL
).replace(/\/+$/, "");

export interface APIErrorPayload {
  error?: unknown;
  detail?: unknown;
  message?: unknown;
  raw?: unknown;
  [key: string]: unknown;
}

export class APIError extends Error {
  readonly status: number;
  readonly payload?: APIErrorPayload;
  readonly retryAfterSeconds?: number;

  constructor(
    status: number,
    message: string,
    payload?: APIErrorPayload,
    retryAfterSeconds?: number,
  ) {
    super(message);
    this.name = "APIError";
    this.status = status;
    this.payload = payload;
    this.retryAfterSeconds = retryAfterSeconds;
  }
}

export const apiClient = axios.create({
  baseURL: backendUrl,
  timeout: 30_000,
  withCredentials: true,
  headers: {
    Accept: "application/json",
  },
});

export interface AuthAwareRequestConfig extends AxiosRequestConfig {
  _retry?: boolean;
  _skipAuthRefresh?: boolean;
  _skipAuthHeader?: boolean;
  _sessionVersion?: number;
  _authScope?: "teacher" | "frontier";
  _frontierToken?: string | null;
  _frontierGeneration?: number;
}

let sessionVersion = 0;
export function teacherSessionVersion() { return sessionVersion; }
let refreshFlight: { version: number; promise: Promise<string> } | null = null;

apiClient.interceptors.request.use((config) => {
  const authConfig = config as AuthAwareRequestConfig;
  // Capture the scope once. A navigation or a concurrent teacher refresh must
  // never cause a guest request/retry to acquire the teacher's credentials.
  const frontierTaskGeneration = frontierTaskRequestGeneration(config.url ?? "");
  authConfig._authScope ??= frontierTaskGeneration !== null ? "frontier" : "teacher";
  if (authConfig._authScope === "frontier") {
    if (isFrontierExitPending() && config.url !== "/auth/frontier-demo-session/end") throw new CanceledError("Demo is ending");
    authConfig._frontierGeneration ??= frontierTaskGeneration ?? getFrontierGeneration();
    if (authConfig._frontierGeneration !== getFrontierGeneration()) throw new CanceledError("Demo session changed before request replay");
    authConfig._frontierToken ??= getFrontierToken();
    config.withCredentials = false;
    if (authConfig._frontierToken && !authConfig._skipAuthHeader) {
      config.headers.Authorization = `Bearer ${authConfig._frontierToken}`;
    }
    return config;
  }
  if (authConfig._sessionVersion !== undefined && authConfig._sessionVersion !== sessionVersion) {
    throw new CanceledError("Session changed before request replay");
  }
  authConfig._sessionVersion = sessionVersion;
  const token = getAuthToken();
  if (token && !authConfig._skipAuthHeader) {
    config.headers.Authorization = `Bearer ${token}`;
  }
  return config;
});

apiClient.interceptors.response.use(
  (response) => response,
  async (error: AxiosError) => {
    const config = error.config as AuthAwareRequestConfig | undefined;
    const path = config?.url ?? "";
    if (error.response?.status === 401 && config?._authScope === "frontier") {
      if (isFrontierExitPending()) return Promise.reject(error);
      if (config._retry && config._frontierGeneration === getFrontierGeneration() && config._frontierToken === getFrontierToken()) clearFrontierToken();
      if (config._skipAuthRefresh || config._retry || !config._frontierToken) return Promise.reject(error);
      config._retry = true;
      try {
        const token = await renewFrontierToken(config._frontierToken, config._frontierGeneration);
        config._frontierToken = token;
        return apiClient.request(config);
      } catch (refreshError) { return Promise.reject(refreshError); }
    }
    if (error.response?.status !== 401 || !config || config._skipAuthRefresh || path.includes("/auth/login") || path.includes("/auth/refresh")) {
      return Promise.reject(error);
    }
    // Responses from a prior login must not expire or replay into a new login.
    if (config._sessionVersion !== sessionVersion) return Promise.reject(error);
    if (config._retry) {
      expireSession();
      return Promise.reject(error);
    }
    config._retry = true;
    const currentToken = getAuthToken();
    if (currentToken && config.headers?.Authorization !== `Bearer ${currentToken}`) {
      // A concurrent request already refreshed this same login.
      return apiClient.request(config);
    }
    const version = sessionVersion;
    try {
      const token = await refreshAuthToken();
      if (version !== sessionVersion) throw new CanceledError("Session changed during refresh");
      config.headers = { ...config.headers, Authorization: `Bearer ${token}` };
      return apiClient.request(config);
    } catch (refreshError) {
      return Promise.reject(refreshError);
    }
  },
);

let frontierRefreshFlight: { token: string; generation: number; promise: Promise<string> } | null = null;

export function renewFrontierToken(startingToken: string, generation = getFrontierGeneration()): Promise<string> {
  if (isFrontierExitPending() || generation !== getFrontierGeneration()) return Promise.reject(new CanceledError("Demo session changed during request"));
  if (frontierRefreshFlight?.token === startingToken && frontierRefreshFlight.generation === generation) return frontierRefreshFlight.promise;
  const current = getFrontierToken();
  if (current && current !== startingToken) return Promise.resolve(current);
  const promise = apiClient.post<{ token: string }>("/auth/frontier-demo-session", {}, {
    _authScope: "frontier", _frontierToken: startingToken, _frontierGeneration: generation, _skipAuthRefresh: true,
  } as AuthAwareRequestConfig).then(({ data }) => {
    if (isFrontierExitPending() || getFrontierGeneration() !== generation || getFrontierToken() !== startingToken) throw new CanceledError("Demo session changed during refresh");
    if (!data.token) throw new Error("Invalid demo session response");
    setFrontierToken(data.token);
    return data.token;
  }).catch((error: unknown) => {
    if (!isFrontierExitPending() && getFrontierGeneration() === generation && getFrontierToken() === startingToken && axios.isAxiosError(error) && error.response?.status === 401) clearFrontierToken();
    throw error;
  }).finally(() => { if (frontierRefreshFlight?.promise === promise) frontierRefreshFlight = null; });
  frontierRefreshFlight = { token: startingToken, generation, promise };
  return promise;
}

export function getAuthToken(): string | null {
  if (typeof localStorage === "undefined") {
    return null;
  }
  return localStorage.getItem(SMARTAI_TOKEN_STORAGE_KEY);
}

export function setAuthToken(token: string): void {
  sessionVersion += 1;
  localStorage.setItem(SMARTAI_TOKEN_STORAGE_KEY, token);
  localStorage.setItem(SESSION_ACTIVITY_KEY, String(Date.now()));
  localStorage.setItem(SESSION_RENEWED_ACTIVITY_KEY, String(Date.now()));
  setSessionExpired(false);
}

export function clearAuthToken(): void {
  clearPageDrafts();
  sessionVersion += 1;
  localStorage.removeItem(SMARTAI_TOKEN_STORAGE_KEY);
  localStorage.removeItem(SESSION_ACTIVITY_KEY);
  localStorage.removeItem(SESSION_RENEWED_ACTIVITY_KEY);
}

export function expireSession() {
  // Publish before clearing drafts: a router blocker must never trap this exit.
  setSessionExpired(true);
  clearAuthToken();
}

export const SESSION_ACTIVITY_KEY = `${SMARTAI_TOKEN_STORAGE_KEY}:activity`;
export const SESSION_RENEWED_ACTIVITY_KEY = `${SMARTAI_TOKEN_STORAGE_KEY}:renewed-activity`;

export function refreshAuthToken(activity = false): Promise<string> {
  const version = sessionVersion;
  if (refreshFlight?.version === version) return refreshFlight.promise;
  const startingToken = getAuthToken();
  const execute = async () => {
    if (version !== sessionVersion) throw new CanceledError("Session changed before refresh");
    const current = getAuthToken();
    // Another tab may already have rotated the shared cookie and access token.
    if (current && current !== startingToken) return current;
    const response = await apiClient.post<{ token: string }>(activity ? "/auth/activity" : "/auth/refresh", {}, {
      _skipAuthRefresh: true, _sessionVersion: version,
    } as AuthAwareRequestConfig);
    if (version !== sessionVersion) throw new CanceledError("Session changed during refresh");
    if (!response.data.token) throw new Error("Invalid session response");
    localStorage.setItem(SMARTAI_TOKEN_STORAGE_KEY, response.data.token);
    return response.data.token;
  };
  const run = typeof navigator !== "undefined" && navigator.locks
    ? navigator.locks.request(`${SMARTAI_TOKEN_STORAGE_KEY}:refresh`, execute)
    : execute();
  const promise = (async () => await run)().catch((error: unknown) => {
    if (version === sessionVersion && axios.isAxiosError(error) && error.response?.status === 401) expireSession();
    throw error;
  }).finally(() => { if (refreshFlight?.promise === promise) refreshFlight = null; });
  refreshFlight = { version, promise };
  return promise;
}

if (typeof window !== "undefined") {
  window.addEventListener("storage", (event) => {
    if (event.key !== SMARTAI_TOKEN_STORAGE_KEY) return;
    sessionVersion += 1;
    if (!event.newValue) expireSession();
  });
}

export function normalizeAPIError(error: unknown): APIError {
  if (error instanceof APIError) {
    return error;
  }

  if (axios.isAxiosError(error)) {
    return normalizeAxiosError(error);
  }

  if (error instanceof Error) {
    return new APIError(0, error.message);
  }

  if (typeof error === "string" && error.trim()) {
    return new APIError(0, error.trim());
  }

  return new APIError(0, "Unknown API error");
}

export function getAPIErrorDetail(error: unknown): Record<string, unknown> | null {
  const payload = normalizeAPIError(error).payload;
  return errorRecords(payload)[0] ?? null;
}

export function getAPIErrorCode(error: unknown): string | null {
  const payload = normalizeAPIError(error).payload;
  for (const record of errorRecords(payload)) {
    const value = record.code;
    if (typeof value === "string" && value.trim()) {
      return value.trim();
    }
  }
  return null;
}

export async function getJSON<T>(path: string, config?: AxiosRequestConfig): Promise<T> {
  try {
    const response = await apiClient.get<T>(path, config);
    return response.data;
  } catch (error) {
    throw normalizeAPIError(error);
  }
}

export async function getBlob(path: string, config?: AxiosRequestConfig): Promise<Blob> {
  try {
    const response = await apiClient.get<Blob>(path, { ...config, responseType: "blob" });
    return response.data;
  } catch (error) {
    throw await normalizeBlobAPIError(error);
  }
}

async function normalizeBlobAPIError(error: unknown): Promise<APIError> {
  if (!axios.isAxiosError(error) || !(error.response?.data instanceof Blob)) {
    return normalizeAPIError(error);
  }
  const blob = error.response.data;
  let payload: APIErrorPayload | undefined;
  // Axios returns JSON error responses as Blob when responseType is "blob".
  // Decode only a small valid JSON body so stable lifecycle codes survive a
  // catalog/content race without treating arbitrary binary data as an error
  // envelope or exposing it as UI copy.
  if (blob.size <= 64 * 1024) {
    try {
      const body = await readBlobText(blob);
      const parsed: unknown = JSON.parse(body);
      payload = normalizePayload(parsed);
    } catch {
      payload = undefined;
    }
  }
  const status = error.response.status ?? 0;
  const message = responseMessage(status, payload, error.response.statusText);
  const retryAfterSeconds = parseRetryAfter(
    retryAfterHeader(error.response.headers),
    payload,
  );
  return new APIError(status, message, payload, retryAfterSeconds);
}

async function readBlobText(blob: Blob): Promise<string> {
  if (typeof blob.text === "function") return blob.text();
  if (typeof FileReader !== "undefined") {
    return new Promise<string>((resolve, reject) => {
      const reader = new FileReader();
      reader.onerror = () => reject(reader.error ?? new Error("blob_read_failed"));
      reader.onload = () => resolve(typeof reader.result === "string" ? reader.result : "");
      reader.readAsText(blob);
    });
  }
  throw new Error("blob_text_unavailable");
}

export async function postJSON<TResponse, TBody = unknown>(
  path: string,
  body?: TBody,
  config?: AxiosRequestConfig,
): Promise<TResponse> {
  try {
    const response = await apiClient.post<TResponse>(path, body ?? {}, config);
    return response.data;
  } catch (error) {
    throw normalizeAPIError(error);
  }
}

export async function putJSON<TResponse, TBody = unknown>(
  path: string,
  body?: TBody,
  config?: AxiosRequestConfig,
): Promise<TResponse> {
  try {
    const response = await apiClient.put<TResponse>(path, body ?? {}, config);
    return response.data;
  } catch (error) {
    throw normalizeAPIError(error);
  }
}

export async function deleteJSON<T>(path: string, config?: AxiosRequestConfig): Promise<T> {
  try {
    const response = await apiClient.delete<T>(path, config);
    return response.data;
  } catch (error) {
    throw normalizeAPIError(error);
  }
}

export interface UploadOptions {
  contentType?: string;
  onProgress?: (percent: number, event: AxiosProgressEvent) => void;
  fields?: Record<string, string | number | boolean | null | undefined>;
  files?: Record<string, File | null | undefined>;
}

export async function postMultipart<T>(
  path: string,
  file: File | null,
  options: UploadOptions = {},
  request?: Pick<AuthAwareRequestConfig, "timeout" | "signal" | "_skipAuthRefresh" | "_sessionVersion">,
): Promise<T> {
  const formData = new FormData();
  if (file) {
    formData.append("file", file);
  }
  Object.entries(options.fields ?? {}).forEach(([key, value]) => {
    if (value !== null && value !== undefined) {
      formData.append(key, String(value));
    }
  });
  Object.entries(options.files ?? {}).forEach(([key, value]) => {
    if (value) {
      formData.append(key, value);
    }
  });

  try {
    const response = await apiClient.post<T>(path, formData, {
      timeout: 300_000,
      ...request,
      headers: options.contentType ? { "Content-Type": options.contentType } : undefined,
      onUploadProgress: (event) => {
        if (!options.onProgress) {
          return;
        }
        const percent = event.total ? Math.round((event.loaded / event.total) * 100) : 0;
        options.onProgress(percent, event);
      },
    });
    return response.data;
  } catch (error) {
    throw normalizeAPIError(error);
  }
}

function normalizeAxiosError(error: AxiosError): APIError {
  const status = error.response?.status ?? 0;
  const payload = normalizePayload(error.response?.data);
  const message = error.response
    ? responseMessage(status, payload, error.response.statusText)
    : networkMessage(error);
  const retryAfterSeconds = parseRetryAfter(
    retryAfterHeader(error.response?.headers),
    payload,
  );

  return new APIError(status, message, payload, retryAfterSeconds);
}

function retryAfterHeader(headers: unknown): unknown {
  if (!headers || typeof headers !== "object") return undefined;
  const get = (headers as { get?: unknown }).get;
  if (typeof get === "function") {
    const value = get.call(headers, "retry-after");
    if (value !== null && value !== undefined) return value;
  }
  for (const [key, value] of Object.entries(headers)) {
    if (key.toLowerCase() === "retry-after") return value;
  }
  return undefined;
}

function normalizePayload(data: unknown): APIErrorPayload | undefined {
  if (data && typeof data === "object") {
    return data as APIErrorPayload;
  }
  if (typeof data === "string" && data) {
    return { raw: data };
  }
  return undefined;
}

function responseMessage(status: number, payload: APIErrorPayload | undefined, fallback: string): string {
  for (const candidate of [payload?.error, payload?.detail, payload?.message, payload?.raw]) {
    if (typeof candidate === "string" && candidate.trim()) {
      return candidate.trim();
    }
    if (Array.isArray(candidate)) {
      return candidate
        .map((item) => {
          if (item && typeof item === "object" && "msg" in item) {
            return String((item as { msg: unknown }).msg);
          }
          return String(item);
        })
        .join("; ");
    }
    const record = asRecord(candidate);
    if (record) {
      const nestedMessage = record.message ?? record.reason ?? record.error;
      if (typeof nestedMessage === "string" && nestedMessage.trim()) {
        return nestedMessage.trim();
      }
      if (typeof record.code === "string" && record.code.trim()) {
        return record.code.trim();
      }
    }
  }
  if (typeof payload?.code === "string" && payload.code.trim()) {
    return payload.code.trim();
  }
  return fallback || `Request failed with status ${status}`;
}

function parseRetryAfter(value: unknown, payload?: APIErrorPayload): number | undefined {
  const records = errorRecords(payload);
  const candidate = value
    ?? records.map((record) => record.retry_after_seconds ?? record.retry_after)
      .find((item) => item !== null && item !== undefined);
  if (typeof candidate === "number" && Number.isFinite(candidate) && candidate >= 0) {
    return Math.ceil(candidate);
  }
  if (typeof candidate !== "string" || !candidate.trim()) return undefined;
  const seconds = Number(candidate);
  if (Number.isFinite(seconds) && seconds >= 0) return Math.ceil(seconds);
  const timestamp = Date.parse(candidate);
  if (!Number.isFinite(timestamp)) return undefined;
  return Math.max(0, Math.ceil((timestamp - Date.now()) / 1000));
}

function errorRecords(payload?: APIErrorPayload): Record<string, unknown>[] {
  if (!payload) return [];
  const records = [payload.error, payload.detail, payload]
    .map(asRecord)
    .filter((record): record is Record<string, unknown> => record !== null);
  return records.filter((record, index) => records.indexOf(record) === index);
}

function asRecord(value: unknown): Record<string, unknown> | null {
  return value && typeof value === "object" && !Array.isArray(value)
    ? value as Record<string, unknown>
    : null;
}

function networkMessage(error: AxiosError): string {
  if (error.code === "ECONNABORTED") {
    return "Request timed out. The backend may still be waking up.";
  }
  return error.message || "Network error";
}
