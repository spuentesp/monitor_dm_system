// @vitest-environment happy-dom
import { describe, it, expect, vi, afterEach } from "vitest";
import { cleanup, fireEvent, render, screen } from "@testing-library/react";
import { QueryClient, QueryClientProvider } from "@tanstack/react-query";
import { ApiError, authApi, entitiesApi } from "@/lib/api";
import SystemsPage from "./page";

// A system is private to its owner. Admins may put their own in a public pool,
// and any admin may take one out of it.

const MINE = {
  id: "s1",
  name: "Fate Core",
  description: "",
  attributes: [],
  rules: [],
  is_builtin: false,
  is_public: false,
  is_mine: true,
};

async function renderPage(system: object, isAdmin: boolean) {
  vi.spyOn(entitiesApi, "listSystems").mockResolvedValue([system] as never);
  const me = vi.spyOn(authApi, "me").mockResolvedValue({ user: { is_admin: isAdmin } } as never);
  const qc = new QueryClient({ defaultOptions: { queries: { retry: false } } });
  render(
    <QueryClientProvider client={qc}>
      <SystemsPage />
    </QueryClientProvider>,
  );
  await screen.findByText("Fate Core");
  await vi.waitFor(() => expect(me).toHaveBeenCalled());
}

afterEach(() => {
  cleanup();
  vi.restoreAllMocks();
});

describe("RPG systems — who can do what", () => {
  it("lets a regular user delete their own, but not publish it", async () => {
    await renderPage(MINE, false);
    expect(await screen.findByTitle("Delete system")).toBeTruthy();
    expect(screen.queryByTitle("Make public")).toBeNull();
    expect(screen.getByText("private")).toBeTruthy();
  });

  it("offers a regular user nothing on a public one", async () => {
    await renderPage({ ...MINE, is_mine: false, is_public: true }, false);
    expect(await screen.findByText("public")).toBeTruthy();
    expect(screen.queryByTitle("Delete system")).toBeNull();
    expect(screen.queryByTitle("Make private")).toBeNull();
  });

  it("lets an admin withdraw another admin's public one, but not delete it", async () => {
    await renderPage({ ...MINE, is_mine: false, is_public: true }, true);
    expect(await screen.findByTitle("Make private")).toBeTruthy();
    expect(screen.queryByTitle("Delete system")).toBeNull();
  });
});

describe("RPG systems — confirming", () => {
  it("publishes only after the admin confirms", async () => {
    const set = vi.spyOn(entitiesApi, "setSystemVisibility").mockResolvedValue({} as never);
    await renderPage(MINE, true);
    fireEvent.click(await screen.findByTitle("Make public"));
    expect(set).not.toHaveBeenCalled();
    fireEvent.click(await screen.findByText("Make public"));
    await vi.waitFor(() => expect(set).toHaveBeenCalledWith("s1", true, { force: false }));
  });

  it("says who else uses it before forcing the delete", async () => {
    const del = vi
      .spyOn(entitiesApi, "deleteSystem")
      .mockRejectedValueOnce(new ApiError(409, "2 other user(s) are using this system"))
      .mockResolvedValueOnce(undefined as never);
    await renderPage({ ...MINE, is_public: true }, true);
    fireEvent.click(await screen.findByTitle("Delete system"));
    fireEvent.click(await screen.findByText("Delete"));
    expect(await screen.findByText("2 other user(s) are using this system")).toBeTruthy();
    fireEvent.click(screen.getByText("Delete anyway"));
    await vi.waitFor(() => expect(del).toHaveBeenLastCalledWith("s1", { force: true }));
  });
});
