// @vitest-environment happy-dom
import { describe, it, expect, vi, afterEach } from "vitest";
import { render, screen } from "@testing-library/react";
import { QueryClient, QueryClientProvider } from "@tanstack/react-query";
import { authApi, entitiesApi } from "@/lib/api";
import SystemsPage from "./page";

// Game systems are shared by every user; the server now lets only admins
// delete them, so a regular user must not be offered the button.

const SYSTEM = {
  id: "s1",
  name: "Fate Core",
  description: "",
  attributes: [],
  rules: [],
  is_builtin: false,
};

function renderPage() {
  const qc = new QueryClient({ defaultOptions: { queries: { retry: false } } });
  return render(
    <QueryClientProvider client={qc}>
      <SystemsPage />
    </QueryClientProvider>,
  );
}

afterEach(() => vi.restoreAllMocks());

describe("RPG systems — delete", () => {
  it("is offered to an admin", async () => {
    vi.spyOn(entitiesApi, "listSystems").mockResolvedValue([SYSTEM] as never);
    vi.spyOn(authApi, "me").mockResolvedValue({ user: { is_admin: true } } as never);
    renderPage();
    await screen.findByText("Fate Core");
    expect(await screen.findByTitle("Delete system")).toBeTruthy();
  });

  it("is not offered to a regular user", async () => {
    vi.spyOn(entitiesApi, "listSystems").mockResolvedValue([SYSTEM] as never);
    const me = vi.spyOn(authApi, "me").mockResolvedValue({ user: { is_admin: false } } as never);
    renderPage();
    await screen.findByText("Fate Core");
    await vi.waitFor(() => expect(me).toHaveBeenCalled());
    await vi.waitFor(() => expect(screen.queryByTitle("Delete system")).toBeNull());
  });
});
