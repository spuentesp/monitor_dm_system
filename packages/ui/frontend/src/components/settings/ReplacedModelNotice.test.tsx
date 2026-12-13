// @vitest-environment happy-dom
import { afterEach, describe, expect, it, vi } from "vitest";
import { cleanup, render, screen, waitFor } from "@testing-library/react";
import { QueryClient, QueryClientProvider } from "@tanstack/react-query";
import { authApi, llmApi } from "@/lib/api";
import type { LLMConnection } from "@/lib/types";
import { AdminReplacedModelNotice, ReplacedModelNotice } from "./ReplacedModelNotice";

afterEach(() => {
  cleanup();
  vi.restoreAllMocks();
});

const row = (over: Partial<LLMConnection>): LLMConnection => ({
  id: "gem", name: "Gemini", provider: "google_ai_studio", model: "gemini-2.5-flash", api_key_masked: null,
  base_url: null, status: "unconfigured", latency_ms: null, is_default: true, role: "standard", ...over,
});
const replaced = row({ replaced_by: "Ollama (granite4:3b)" });

describe("ReplacedModelNotice", () => {
  it("names the unused default, the model answering instead, and why", () => {
    render(<ReplacedModelNotice providers={[replaced]} />);
    const text = screen.getByTestId("replaced-model-notice").textContent;
    expect(text).toContain("Your default standard model, Gemini (gemini-2.5-flash), is not in use.");
    expect(text).toContain("Ollama (granite4:3b) answers instead. It has not been tested yet.");
  });

  it("says when the last test failed", () => {
    render(<ReplacedModelNotice providers={[{ ...replaced, status: "error" }]} />);
    expect(screen.getByTestId("replaced-model-notice").textContent).toContain("Its last test failed.");
  });

  it("shows nothing while the defaults are in use", () => {
    render(<ReplacedModelNotice providers={[row({ status: "connected" })]} />);
    expect(screen.queryByTestId("replaced-model-notice")).toBeNull();
  });
});

describe("AdminReplacedModelNotice", () => {
  const show = (isAdmin: boolean) => {
    vi.spyOn(authApi, "me").mockResolvedValue({ user: { is_admin: isAdmin } } as Awaited<ReturnType<typeof authApi.me>>);
    const list = vi.spyOn(llmApi, "listProviders").mockResolvedValue([replaced]);
    render(
      <QueryClientProvider client={new QueryClient()}>
        <AdminReplacedModelNotice />
      </QueryClientProvider>,
    );
    return list;
  };

  it("warns an admin on the play screen", async () => {
    show(true);
    await waitFor(() => expect(screen.getByTestId("replaced-model-notice")).toBeTruthy());
  });

  it("does not ask for the providers of a player who is not an admin", async () => {
    const list = show(false);
    await waitFor(() => expect(authApi.me).toHaveBeenCalled());
    await new Promise((r) => setTimeout(r, 20));
    expect(list).not.toHaveBeenCalled();
    expect(screen.queryByTestId("replaced-model-notice")).toBeNull();
  });
});
