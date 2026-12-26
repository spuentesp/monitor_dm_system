// @vitest-environment happy-dom
import type { ReactNode } from "react";
import { describe, expect, it, vi, beforeEach } from "vitest";
import { render, renderHook, screen, waitFor } from "@testing-library/react";
import { QueryClient, QueryClientProvider } from "@tanstack/react-query";

import { chatApi } from "@/lib/api";
import { PLAY_KEYS } from "@/lib/query-keys";
import { WorldAdvanceNotice } from "./WorldAdvanceNotice";
import { useWorldAdvance } from "./hooks/useWorldAdvance";

vi.mock("@/lib/api", () => ({ chatApi: { worldStatus: vi.fn() } }));

describe("WorldAdvanceNotice (M-36)", () => {
  it("says the world is moving, and that the next turn waits for it", () => {
    render(<WorldAdvanceNotice world={{ status: "advancing" }} />);
    expect(screen.getByRole("status")).toHaveTextContent(/world is moving/i);
  });

  it("says when the world could not move, and that play goes on", () => {
    render(<WorldAdvanceNotice world={{ status: "failed", error: "model down" }} />);
    expect(screen.getByRole("alert")).toHaveTextContent("model down");
  });

  it("shows nothing once the world is ready", () => {
    const { container } = render(<WorldAdvanceNotice world={{ status: "ready" }} />);
    expect(container).toBeEmptyDOMElement();
  });
});

describe("useWorldAdvance (M-36)", () => {
  beforeEach(() => vi.mocked(chatApi.worldStatus).mockReset());

  it("polls while the world moves, then reloads the transcript for the next scene", async () => {
    vi.mocked(chatApi.worldStatus)
      .mockResolvedValueOnce({ status: "advancing" })
      .mockResolvedValue({ status: "ready", scene_id: "next" });
    const qc = new QueryClient({ defaultOptions: { queries: { retry: false } } });
    const invalidate = vi.spyOn(qc, "invalidateQueries");
    const wrapper = ({ children }: { children: ReactNode }) => (
      <QueryClientProvider client={qc}>{children}</QueryClientProvider>
    );

    const { result } = renderHook(() => useWorldAdvance("s-1", true), { wrapper });

    await waitFor(() => expect(result.current?.status).toBe("advancing"));
    await waitFor(() => expect(result.current?.status).toBe("ready"), { timeout: 4_000 });
    expect(invalidate).toHaveBeenCalledWith({ queryKey: PLAY_KEYS.messages("s-1") });
  });

  it("asks nothing when no scene has just ended", () => {
    const qc = new QueryClient();
    const wrapper = ({ children }: { children: ReactNode }) => (
      <QueryClientProvider client={qc}>{children}</QueryClientProvider>
    );
    renderHook(() => useWorldAdvance("s-1", false), { wrapper });
    expect(chatApi.worldStatus).not.toHaveBeenCalled();
  });
});
