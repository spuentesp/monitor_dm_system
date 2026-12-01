// @vitest-environment happy-dom
import { describe, it, expect, vi, beforeEach, afterEach } from "vitest";
import { authApi, characterTemplatesApi, csrfHeaderFor, entitiesApi, marketplaceApi, req } from "./api";

// With auth enabled the backend rejects every cookie-authenticated write whose
// X-CSRF-Token header does not match the monitor_csrf cookie. Every write path
// must send it; reads must not need it.

function mockFetch(body: unknown = {}) {
  const fetchMock = vi.fn(async () =>
    new Response(JSON.stringify(body), { status: 200, headers: { "Content-Type": "application/json" } }),
  );
  vi.stubGlobal("fetch", fetchMock);
  return fetchMock;
}

function headersOf(fetchMock: ReturnType<typeof vi.fn>): Record<string, string> {
  const [, init] = fetchMock.mock.calls.at(-1)!;
  return ((init as RequestInit).headers ?? {}) as Record<string, string>;
}

beforeEach(() => {
  document.cookie = "monitor_csrf=tok123; path=/";
});

afterEach(() => {
  vi.unstubAllGlobals();
  document.cookie = "monitor_csrf=; expires=Thu, 01 Jan 1970 00:00:00 GMT; path=/";
});

describe("CSRF header on writes", () => {
  it("is only produced for unsafe methods", () => {
    expect(csrfHeaderFor("POST")).toEqual({ "X-CSRF-Token": "tok123" });
    expect(csrfHeaderFor("delete")).toEqual({ "X-CSRF-Token": "tok123" });
    expect(csrfHeaderFor("GET")).toEqual({});
    expect(csrfHeaderFor(undefined)).toEqual({});
  });

  it("is empty without the cookie (auth-disabled local mode)", () => {
    document.cookie = "monitor_csrf=; expires=Thu, 01 Jan 1970 00:00:00 GMT; path=/";
    expect(csrfHeaderFor("POST")).toEqual({});
  });

  it("is sent by req() on POST, PATCH and DELETE and keeps the JSON content type", async () => {
    const fetchMock = mockFetch({ template_id: "t1", name: "Varys" });

    await characterTemplatesApi.create({ name: "Varys" } as never);
    expect(headersOf(fetchMock)).toMatchObject({ "X-CSRF-Token": "tok123", "Content-Type": "application/json" });

    await characterTemplatesApi.update("t1", { name: "V" });
    expect(headersOf(fetchMock)["X-CSRF-Token"]).toBe("tok123");

    await marketplaceApi.importListing("l1");
    expect(headersOf(fetchMock)["X-CSRF-Token"]).toBe("tok123");
  });

  it("is not sent on GET", async () => {
    const fetchMock = mockFetch({ listings: [], total: 0, limit: 30, offset: 0 });
    await marketplaceApi.list();
    expect(headersOf(fetchMock)["X-CSRF-Token"]).toBeUndefined();
  });

  it("does not drop the JSON content type when a caller adds headers", async () => {
    const fetchMock = mockFetch({ id: "u1" });
    await authApi.login("alice", "pw");
    expect(headersOf(fetchMock)).toMatchObject({ "X-CSRF-Token": "tok123", "Content-Type": "application/json" });
  });

  it("is sent on multipart uploads", async () => {
    const fetchMock = mockFetch({ id: "c1", name: "Mira" });
    await entitiesApi.importCharacterCard(new File(["{}"], "card.json"));
    expect(headersOf(fetchMock)["X-CSRF-Token"]).toBe("tok123");
  });

  it("does not force a JSON content type on FormData bodies sent through req()", async () => {
    const fetchMock = mockFetch({ ok: true });
    await req("/anything", { method: "POST", body: new FormData() });
    const headers = headersOf(fetchMock);
    expect(headers["Content-Type"]).toBeUndefined();
    expect(headers["X-CSRF-Token"]).toBe("tok123");
  });
});
