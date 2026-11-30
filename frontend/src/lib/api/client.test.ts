import assert from "node:assert/strict";
import { afterEach, test } from "node:test";

import { ApiError, request } from "./client.ts";

function jsonResponse(status: number, body: unknown): Response {
  return new Response(JSON.stringify(body), {
    status,
    headers: { "content-type": "application/json" },
  });
}

const originalFetch = globalThis.fetch;

afterEach(() => {
  globalThis.fetch = originalFetch;
});

test("a 401 on an ordinary endpoint refreshes the session once and retries the request", async () => {
  // Root-cause fix for the real, confirmed bug: an expired access-token
  // cookie used to surface as a raw "Authentication required" error on
  // whatever page happened to fetch next, even though the person was still
  // genuinely logged in (the refresh-token cookie was still valid) - only a
  // full page reload "fixed" it, by re-running AuthProvider's own one-time
  // mount-effect refresh before the page's own fetch ever ran.
  const calls: string[] = [];
  globalThis.fetch = (async (input: RequestInfo | URL) => {
    const url = String(input);
    if (url.includes("/auth/refresh")) {
      calls.push("refresh");
      return jsonResponse(200, { user: { id: "u1", email: "a@b.com" } });
    }
    calls.push("data");
    if (calls.filter((c) => c === "data").length === 1) {
      return jsonResponse(401, { error: { message: "Authentication required", code: "unauthorized" } });
    }
    return jsonResponse(200, { templates: [] });
  }) as typeof fetch;

  const result = await request<{ templates: unknown[] }>("/templates");
  assert.deepEqual(result, { templates: [] });
  assert.deepEqual(calls, ["data", "refresh", "data"]);
});

test("a 401 that survives a failed refresh still throws the original error", async () => {
  // The person is genuinely logged out (refresh token also expired/
  // invalid) - this must surface as a real error, not retry forever.
  globalThis.fetch = (async (input: RequestInfo | URL) => {
    const url = String(input);
    if (url.includes("/auth/refresh")) {
      return jsonResponse(401, { error: { message: "Invalid refresh token", code: "unauthorized" } });
    }
    return jsonResponse(401, { error: { message: "Authentication required", code: "unauthorized" } });
  }) as typeof fetch;

  await assert.rejects(
    () => request("/templates"),
    (error: unknown) => error instanceof ApiError && error.status === 401,
  );
});

test("a 401 from an /auth/ endpoint itself is never retried", async () => {
  // Retrying /auth/refresh against itself, or auto-retrying /auth/login or
  // /auth/me, would be meaningless - a login 401 is a real credential
  // failure, and /auth/me already has its own explicit fallback in
  // AuthProvider that this must not interfere with.
  let fetchCount = 0;
  globalThis.fetch = (async () => {
    fetchCount += 1;
    return jsonResponse(401, { error: { message: "Invalid credentials", code: "unauthorized" } });
  }) as typeof fetch;

  await assert.rejects(() => request("/auth/login", { method: "POST", body: {} }));
  assert.equal(fetchCount, 1);
});

test("concurrent 401s share a single refresh call, not one per request", async () => {
  let refreshCalls = 0;
  let dataCalls = 0;
  globalThis.fetch = (async (input: RequestInfo | URL) => {
    const url = String(input);
    if (url.includes("/auth/refresh")) {
      refreshCalls += 1;
      await new Promise((resolve) => setTimeout(resolve, 5));
      return jsonResponse(200, { user: { id: "u1", email: "a@b.com" } });
    }
    dataCalls += 1;
    if (dataCalls <= 2) {
      return jsonResponse(401, { error: { message: "Authentication required", code: "unauthorized" } });
    }
    return jsonResponse(200, { ok: true });
  }) as typeof fetch;

  await Promise.all([request("/templates"), request("/courses")]);
  assert.equal(refreshCalls, 1);
});
