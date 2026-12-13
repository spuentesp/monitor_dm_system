// @vitest-environment happy-dom
import { afterEach, describe, expect, it, vi } from "vitest";
import { cleanup, fireEvent, render, screen, waitFor } from "@testing-library/react";
import { QueryClient, QueryClientProvider } from "@tanstack/react-query";
import { llmApi } from "@/lib/api";
import type { LLMConnection } from "@/lib/types";
import { ProviderCard } from "./LLMProvidersPanel";

afterEach(() => {
  cleanup();
  vi.restoreAllMocks();
});

const row = (over: Partial<LLMConnection>): LLMConnection => ({
  id: "chat", name: "Gemini", provider: "google_ai_studio", model: "gemini-2.5-flash", api_key_masked: null,
  base_url: null, status: "connected", latency_ms: null, is_default: true, role: "standard", ...over,
});
const embedding = row({ id: "emb", name: "Gemini vectors", model: "gemini-embedding-001", role: "embedding", embedding_dimension: 3072 });

const show = (conn: LLMConnection) =>
  render(
    <QueryClientProvider client={new QueryClient()}>
      <ProviderCard conn={conn} models={[]} embeddings={[embedding]} />
    </QueryClientProvider>,
  );

describe("ProviderCard embedding registration", () => {
  it("registers an embedding model for a chat model", async () => {
    const update = vi.spyOn(llmApi, "updateProvider").mockResolvedValue(row({}));
    show(row({}));
    fireEvent.change(screen.getByLabelText("Embedding model"), { target: { value: "emb" } });
    await waitFor(() => expect(update).toHaveBeenCalledWith("chat", { embedding_provider_id: "emb" }));
  });

  it("shows the measured vector size on an embedding model, and no selector", () => {
    show(embedding);
    expect(screen.getByText("3072-dimensional vectors")).toBeTruthy();
    expect(screen.queryByLabelText("Embedding model")).toBeNull();
  });
});
