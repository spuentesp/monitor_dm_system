// @vitest-environment happy-dom
import { afterEach, describe, expect, it, vi } from "vitest";
import { cleanup, fireEvent, render, screen } from "@testing-library/react";
import { QueryClient, QueryClientProvider } from "@tanstack/react-query";
import { ApiError, universesApi } from "@/lib/api";
import type { Universe } from "@/lib/types";
import { DeleteWorldDialog } from "./DeleteWorldDialog";

function renderDialog(onDelete: (id: string) => Promise<unknown>) {
  vi.spyOn(universesApi, "getUniverseContents").mockResolvedValue({ scenes: 1, chats: 3, memories: 12 });
  const onClose = vi.fn();
  render(
    <QueryClientProvider client={new QueryClient({ defaultOptions: { queries: { retry: false } } })}>
      <DeleteWorldDialog universe={{ id: "u-1", name: "Ashen Vale" } as Universe} onDelete={onDelete} onClose={onClose} />
    </QueryClientProvider>,
  );
  return onClose;
}

afterEach(() => {
  cleanup();
  vi.restoreAllMocks();
});

describe("DeleteWorldDialog", () => {
  it("says what goes and what stays, and deletes only on confirm", async () => {
    const onDelete = vi.fn().mockResolvedValue(undefined);
    const onClose = renderDialog(onDelete);
    expect(await screen.findByText(/1 scene, 3 chats and 12 memories/)).toBeTruthy();
    expect(screen.getByText(/stay in your library/)).toBeTruthy();
    expect(onDelete).not.toHaveBeenCalled();
    fireEvent.click(screen.getByText("Delete everything"));
    await vi.waitFor(() => expect(onClose).toHaveBeenCalled());
    expect(onDelete).toHaveBeenCalledWith("u-1");
  });

  it("stays open with the reason when the server refuses", async () => {
    const onClose = renderDialog(() => Promise.reject(new ApiError(409, '{"detail":"A book is still being read"}')));
    fireEvent.click(await screen.findByText("Delete everything"));
    expect((await screen.findByRole("alert")).textContent).toContain("A book is still being read");
    expect(onClose).not.toHaveBeenCalled();
  });
});
