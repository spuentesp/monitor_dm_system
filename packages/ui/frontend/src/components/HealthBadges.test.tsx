// @vitest-environment happy-dom
import { describe, it, expect, vi, afterEach } from "vitest";
import { render, screen } from "@testing-library/react";
import { QueryClient, QueryClientProvider } from "@tanstack/react-query";
import type { ReactNode } from "react";
import { ApiError, jobsHealthApi, systemApi } from "@/lib/api";
import { ConnectionStatus } from "./ConnectionStatus";
import { PipelineHealthChip } from "./forge/PipelineHealthChip";

// Usability test 2026-12-01: every non-admin saw a red "Offline" in the
// sidebar and "Health unreachable" on the Forge overview, because both
// health endpoints are operator-only and answer them 401/403.

function wrap(ui: ReactNode) {
  const qc = new QueryClient({ defaultOptions: { queries: { retry: false } } });
  return render(<QueryClientProvider client={qc}>{ui}</QueryClientProvider>);
}

function jsonResponse(status: number, body: unknown) {
  return new Response(JSON.stringify(body), { status, headers: { "Content-Type": "application/json" } });
}

afterEach(() => {
  vi.restoreAllMocks();
  vi.unstubAllGlobals();
});

describe("systemApi.getHealth", () => {
  it("falls back to public liveness when the deep check is forbidden", async () => {
    const fetchMock = vi.fn(async (url: string) =>
      String(url).includes("deep=true")
        ? jsonResponse(403, { detail: "Admin access required" })
        : jsonResponse(200, { status: "ok" }),
    );
    vi.stubGlobal("fetch", fetchMock);
    await expect(systemApi.getHealth()).resolves.toEqual({ status: "ok" });
    expect(fetchMock).toHaveBeenCalledTimes(2);
  });

  it("still fails when the server is really down", async () => {
    vi.stubGlobal("fetch", vi.fn(async () => jsonResponse(502, { detail: "bad gateway" })));
    await expect(systemApi.getHealth()).rejects.toBeInstanceOf(ApiError);
  });
});

describe("ConnectionStatus", () => {
  it("shows Online for a non-admin whose deep check is forbidden", async () => {
    vi.stubGlobal(
      "fetch",
      vi.fn(async (url: string) =>
        String(url).includes("deep=true")
          ? jsonResponse(403, { detail: "Admin access required" })
          : jsonResponse(200, { status: "ok" }),
      ),
    );
    wrap(<ConnectionStatus />);
    expect(await screen.findByText("Online")).toBeTruthy();
  });
});

describe("PipelineHealthChip", () => {
  it("renders nothing for a user not allowed to see pipeline health", async () => {
    const spy = vi.spyOn(jobsHealthApi, "health").mockRejectedValue(new ApiError(403, '{"detail":"Admin access required"}'));
    const { container } = wrap(<PipelineHealthChip />);
    await vi.waitFor(() => expect(spy).toHaveBeenCalled());
    await vi.waitFor(() => expect(container.querySelector("[data-testid=pipeline-health-chip]")).toBeNull());
    expect(screen.queryByText("Health unreachable")).toBeNull();
  });

  it("still reports a real outage as unreachable", async () => {
    vi.spyOn(jobsHealthApi, "health").mockRejectedValue(new Error("ECONNREFUSED"));
    wrap(<PipelineHealthChip />);
    expect(await screen.findByText("Health unreachable", {}, { timeout: 5000 })).toBeTruthy();
  });
});
