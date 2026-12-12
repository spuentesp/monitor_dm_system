// @vitest-environment happy-dom
import { describe, it, expect, vi, afterEach } from "vitest";
import { render, screen, fireEvent } from "@testing-library/react";
import { QueryClient, QueryClientProvider } from "@tanstack/react-query";
import type { ReactNode } from "react";
import { ApiError, universesApi } from "@/lib/api";
import { CreateMultiverseForm } from "./CreateMultiverseForm";
import { CreateUniverseForm } from "./CreateUniverseForm";

// Usability test 2026-12-01: a failed create showed nothing at all, so the
// user kept clicking Create. A failure must be visible and readable.

function wrap(ui: ReactNode) {
  const qc = new QueryClient({ defaultOptions: { mutations: { retry: false } } });
  return render(<QueryClientProvider client={qc}>{ui}</QueryClientProvider>);
}

afterEach(() => vi.restoreAllMocks());

describe("blank world forms surface create errors", () => {
  it("multiverse form shows the API's detail, not JSON", async () => {
    vi.spyOn(universesApi, "createMultiverse").mockRejectedValue(
      new ApiError(422, '{"detail":"description: String should have at most 2000 characters"}'),
    );
    wrap(<CreateMultiverseForm onClose={() => {}} />);
    fireEvent.change(screen.getByPlaceholderText("Name…"), { target: { value: "Ashfall" } });
    fireEvent.click(screen.getByRole("button", { name: /Create/ }));
    const alert = await screen.findByRole("alert");
    expect(alert.textContent).toContain("description: String should have at most 2000 characters");
    expect(alert.textContent).not.toContain("{");
  });

  it("universe form shows the error and sends no description when left blank", async () => {
    const spy = vi.spyOn(universesApi, "createUniverse").mockRejectedValue(new ApiError(503, '{"detail":"Database unavailable"}'));
    wrap(<CreateUniverseForm multiverseId="mv1" onClose={() => {}} />);
    fireEvent.change(screen.getByPlaceholderText("Universe name…"), { target: { value: "Ashfall" } });
    fireEvent.click(screen.getByRole("button", { name: /Create Universe/ }));
    expect((await screen.findByRole("alert")).textContent).toContain("Database unavailable");
    expect(spy.mock.calls[0][0].description).toBeUndefined();
  });
});
