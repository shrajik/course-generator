/**
 * The single place that knows how to talk to the FastAPI backend.
 * UI components never call fetch directly - they go through lib/api/*.
 */

export const API_BASE_URL = (
  process.env.NEXT_PUBLIC_API_URL ?? "http://localhost:8000"
).replace(/\/$/, "");

export class ApiError extends Error {
  readonly status: number;
  readonly code: string;
  readonly details: Record<string, unknown>;

  constructor(
    message: string,
    status: number,
    code = "error",
    details: Record<string, unknown> = {},
  ) {
    super(message);
    this.name = "ApiError";
    this.status = status;
    this.code = code;
    this.details = details;
  }
}

interface BackendErrorBody {
  error?: { code?: string; message?: string; details?: Record<string, unknown> };
  detail?: unknown;
}

function readableDetail(detail: unknown): string {
  if (typeof detail === "string") return detail;
  if (Array.isArray(detail)) {
    return detail
      .map((item) => {
        if (item && typeof item === "object" && "msg" in item) {
          const record = item as { loc?: unknown[]; msg?: string };
          const field = Array.isArray(record.loc) ? record.loc.slice(1).join(".") : "";
          return field ? `${field}: ${record.msg}` : String(record.msg);
        }
        return JSON.stringify(item);
      })
      .join("; ");
  }
  return "Request failed";
}

async function toApiError(response: Response): Promise<ApiError> {
  let body: BackendErrorBody = {};
  try {
    body = (await response.json()) as BackendErrorBody;
  } catch {
    return new ApiError(`${response.status} ${response.statusText}`, response.status);
  }
  if (body.error) {
    return new ApiError(
      body.error.message ?? "Request failed",
      response.status,
      body.error.code ?? "error",
      body.error.details ?? {},
    );
  }
  return new ApiError(readableDetail(body.detail), response.status, "validation_failed");
}

interface RequestOptions {
  method?: "GET" | "POST" | "PUT" | "PATCH" | "DELETE";
  body?: unknown;
  signal?: AbortSignal;
  query?: Record<string, string | number | boolean | undefined>;
}

export function apiUrl(path: string, query?: RequestOptions["query"]): string {
  const url = new URL(`${API_BASE_URL}${path}`);
  if (query) {
    for (const [key, value] of Object.entries(query)) {
      if (value !== undefined) url.searchParams.set(key, String(value));
    }
  }
  return url.toString();
}

// Root-cause fix for a real, confirmed bug: the access-token cookie is
// short-lived and only `AuthProvider`'s own one-time mount effect
// (auth-provider.tsx) knew how to refresh it - every ordinary page's own
// data fetch (Templates, My Courses, ...) went straight through `request`/
// `requestBlob`/`requestForm`/`requestText` below with no such logic, so
// once that cookie expired mid-session the very next call on any page threw
// a raw 401 and the page showed "Authentication required", even though the
// person was genuinely still logged in (the longer-lived refresh-token
// cookie was still valid) - a full page reload "fixed" it only because it
// re-ran AuthProvider's mount effect from scratch, refreshing the cookie
// BEFORE the page's own fetch ever fired. Every caller here now gets the
// same transparent "refresh once, retry once" behaviour on a 401, so this
// is fixed everywhere at once rather than page by page.
//
// Never applied to `/auth/*` itself - retrying `/auth/refresh` against
// itself, or auto-retrying `/auth/login`/`/auth/register`/`/auth/me`, would
// be meaningless (a login/register 401 is a real credential failure, not an
// expired session) and `/auth/me` already has its own explicit refresh-then-
// retry fallback in AuthProvider's mount effect, which this must not
// interfere with.
let refreshInFlight: Promise<boolean> | null = null;

function refreshSessionOnce(): Promise<boolean> {
  if (!refreshInFlight) {
    refreshInFlight = fetch(apiUrl("/auth/refresh"), {
      method: "POST",
      cache: "no-store",
      credentials: "include",
    })
      .then((response) => response.ok)
      .catch(() => false)
      .finally(() => {
        refreshInFlight = null;
      });
  }
  return refreshInFlight;
}

function isRetryableUnauthorized(path: string, response: Response): boolean {
  return response.status === 401 && !path.startsWith("/auth/");
}

function networkError(error: unknown): never {
  if (error instanceof DOMException && error.name === "AbortError") throw error;
  throw new ApiError(
    `Cannot reach the backend at ${API_BASE_URL}. Is it running?`,
    0,
    "network_error",
  );
}

export async function request<T>(path: string, options: RequestOptions = {}): Promise<T> {
  const { method = "GET", body, signal, query } = options;
  const doFetch = () =>
    fetch(apiUrl(path, query), {
      method,
      headers: body === undefined ? undefined : { "content-type": "application/json" },
      body: body === undefined ? undefined : JSON.stringify(body),
      signal,
      cache: "no-store",
      credentials: "include",
    });

  let response: Response;
  try {
    response = await doFetch();
  } catch (error) {
    networkError(error);
  }

  if (isRetryableUnauthorized(path, response)) {
    if (await refreshSessionOnce()) {
      try {
        response = await doFetch();
      } catch (error) {
        networkError(error);
      }
    }
  }

  if (!response.ok) throw await toApiError(response);
  if (response.status === 204) return undefined as T;
  return (await response.json()) as T;
}

export async function requestBlob(
  path: string,
  options: RequestOptions = {},
): Promise<Blob> {
  const { method = "GET", body, signal, query } = options;
  const doFetch = () =>
    fetch(apiUrl(path, query), {
      method,
      headers: body === undefined ? undefined : { "content-type": "application/json" },
      body: body === undefined ? undefined : JSON.stringify(body),
      signal,
      cache: "no-store",
      credentials: "include",
    });

  let response: Response;
  try {
    response = await doFetch();
  } catch (error) {
    networkError(error);
  }
  if (isRetryableUnauthorized(path, response)) {
    if (await refreshSessionOnce()) {
      try {
        response = await doFetch();
      } catch (error) {
        networkError(error);
      }
    }
  }
  if (!response.ok) throw await toApiError(response);
  return response.blob();
}

/** Multipart upload (e.g. a template file). The browser sets the
 * multipart boundary itself from the FormData body - never set
 * `content-type` manually here, or the boundary gets lost and the backend
 * can't parse the parts. */
export async function requestForm<T>(path: string, form: FormData, signal?: AbortSignal): Promise<T> {
  const doFetch = () =>
    fetch(apiUrl(path), {
      method: "POST",
      body: form,
      signal,
      cache: "no-store",
      credentials: "include",
    });

  let response: Response;
  try {
    response = await doFetch();
  } catch (error) {
    networkError(error);
  }
  if (isRetryableUnauthorized(path, response)) {
    if (await refreshSessionOnce()) {
      try {
        response = await doFetch();
      } catch (error) {
        networkError(error);
      }
    }
  }
  if (!response.ok) throw await toApiError(response);
  return (await response.json()) as T;
}

/** Raw text of an asset (used to inline an SVG diagram so its hover/focus
 * tooltips actually work - an `<img src>` reference can't do that). */
export async function requestText(path: string, signal?: AbortSignal): Promise<string> {
  const doFetch = () => fetch(apiUrl(path), { signal, cache: "no-store", credentials: "include" });

  let response: Response;
  try {
    response = await doFetch();
  } catch (error) {
    networkError(error);
  }
  if (isRetryableUnauthorized(path, response)) {
    if (await refreshSessionOnce()) {
      try {
        response = await doFetch();
      } catch (error) {
        networkError(error);
      }
    }
  }
  if (!response.ok) throw await toApiError(response);
  return response.text();
}
