// @vitest-environment happy-dom
import { describe, it, expect, vi, afterEach } from "vitest";
import { render, screen } from "@testing-library/react";
import { QueryClient, QueryClientProvider } from "@tanstack/react-query";
import { ApiError, changeLogApi, entitiesApi } from "@/lib/api";
import { HistoryTab } from "./HistoryTab";

afterEach(() => {
  vi.restoreAllMocks();
  vi.unstubAllGlobals();
});

describe("HistoryTab", () => {
  it("explains a 403 instead of calling it a load failure", async () => {
    vi.spyOn(changeLogApi, "list").mockRejectedValue(new ApiError(403, '{"detail":"Admin access required"}'));
    const qc = new QueryClient({ defaultOptions: { queries: { retry: false } } });
    render(
      <QueryClientProvider client={qc}>
        <HistoryTab />
      </QueryClientProvider>,
    );
    expect(await screen.findByText(/limited to administrators/i)).toBeTruthy();
    expect(screen.queryByText("Could not load the change log.")).toBeNull();
  });
});

describe("entitiesApi.search", () => {
  it("uses the owner-scoped entity list (there is no /entities/search route) and maps its rows", async () => {
    const fetchMock = vi.fn(async () =>
      new Response(
        JSON.stringify({ items: [{ id: "e1", name: "Old Wick", entity_type: "character", description: null }], total: 1 }),
        { status: 200, headers: { "Content-Type": "application/json" } },
      ),
    );
    vi.stubGlobal("fetch", fetchMock);
    await expect(entitiesApi.search("Wick", 10)).resolves.toEqual([
      { id: "e1", name: "Old Wick", type: "character", description: "" },
    ]);
    const url = String((fetchMock.mock.calls[0] as unknown[])[0]);
    expect(url).toContain("/entities/npcs");
    expect(url).toContain("q=Wick");
  });
});
