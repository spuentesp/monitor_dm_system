// @vitest-environment happy-dom
/**
 * Publish dialog (MP-10): publishes a frozen copy, and asks for the
 * attestation only when the server says the content includes ingested material.
 */

import { describe, it, expect, vi, beforeEach } from "vitest";
import { render, screen } from "@testing-library/react";
import userEvent from "@testing-library/user-event";
import { QueryClient, QueryClientProvider } from "@tanstack/react-query";
import * as api from "@/lib/api";
import { NotificationProvider } from "@/components/NotificationProvider";
import { PublishDialog, apiDetail } from "./PublishDialog";

function renderDialog(onClose = vi.fn(), defaultSummary?: string) {
  const qc = new QueryClient({ defaultOptions: { queries: { retry: false }, mutations: { retry: false } } });
  render(
    <QueryClientProvider client={qc}>
      <NotificationProvider>
        <PublishDialog kind="world" sourceId="u1" defaultTitle="Ashfall" defaultSummary={defaultSummary} onClose={onClose} />
      </NotificationProvider>
    </QueryClientProvider>,
  );
  return onClose;
}

beforeEach(() => vi.restoreAllMocks());

describe("PublishDialog", () => {
  it("prefills the summary from the world's description and publishes it", async () => {
    const publish = vi.spyOn(api.marketplaceApi, "publish").mockResolvedValue({ title: "Ashfall" } as never);
    renderDialog(vi.fn(), "A city of embers");

    expect((screen.getByLabelText("Summary") as HTMLTextAreaElement).value).toBe("A city of embers");
    await userEvent.click(screen.getByRole("button", { name: "Publish" }));
    expect(publish).toHaveBeenCalledWith(expect.objectContaining({ summary: "A city of embers" }));
  });

  it("publishes with the edited fields and closes", async () => {
    const publish = vi.spyOn(api.marketplaceApi, "publish").mockResolvedValue({ title: "Ashfall" } as never);
    const onClose = renderDialog();

    await userEvent.type(screen.getByLabelText("Summary"), "A grim city");
    await userEvent.type(screen.getByLabelText("Tags (comma-separated)"), "grim, embers ,");
    await userEvent.click(screen.getByRole("button", { name: "Publish" }));

    expect(publish).toHaveBeenCalledWith({
      kind: "world",
      source: "u1",
      title: "Ashfall",
      summary: "A grim city",
      tags: ["grim", "embers"],
      attest: false,
    });
    expect(onClose).toHaveBeenCalled();
  });

  it("asks for the attestation when the server requires it, then publishes with it", async () => {
    const publish = vi
      .spyOn(api.marketplaceApi, "publish")
      .mockRejectedValueOnce(
        new api.ApiError(422, JSON.stringify({ detail: "Confirm you have the right to share it (attest=true)." })),
      )
      .mockResolvedValueOnce({ title: "Ashfall" } as never);
    renderDialog();

    await userEvent.click(screen.getByRole("button", { name: "Publish" }));
    const checkbox = await screen.findByRole("checkbox");
    expect(screen.getByRole("button", { name: "Publish" })).toBeDisabled();

    await userEvent.click(checkbox);
    await userEvent.click(screen.getByRole("button", { name: "Publish" }));
    expect(publish).toHaveBeenLastCalledWith(expect.objectContaining({ attest: true }));
  });

  it("shows other errors", async () => {
    vi.spyOn(api.marketplaceApi, "publish").mockRejectedValue(
      new api.ApiError(404, JSON.stringify({ detail: "Not found" })),
    );
    renderDialog();
    await userEvent.click(screen.getByRole("button", { name: "Publish" }));
    expect(await screen.findByRole("alert")).toHaveTextContent("Not found");
  });

  it("extracts FastAPI details", () => {
    expect(apiDetail(new api.ApiError(400, '{"detail":"nope"}'))).toBe("nope");
    expect(apiDetail(new api.ApiError(500, "plain text"))).toBe("plain text");
  });
});
