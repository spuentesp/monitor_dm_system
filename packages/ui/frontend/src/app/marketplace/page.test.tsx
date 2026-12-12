// @vitest-environment happy-dom
/**
 * Marketplace page (MP-11): browse, filter, open a listing and import a copy.
 */

import { describe, it, expect, vi, beforeEach } from "vitest";
import { render, screen, waitFor } from "@testing-library/react";
import userEvent from "@testing-library/user-event";
import { QueryClient, QueryClientProvider } from "@tanstack/react-query";
import * as api from "@/lib/api";
import { NotificationProvider } from "@/components/NotificationProvider";
import type { MarketplaceListing, MarketplaceListingDetail } from "@/lib/types";
import MarketplacePage from "./page";

const WORLD: MarketplaceListing = {
  listing_id: "l-world",
  kind: "world",
  title: "Ashfall",
  summary: "A grim city of embers",
  tags: ["grim"],
  status: "published",
  publisher_name: "alice",
  contains_ingested: false,
  import_count: 2,
  created_at: null,
  updated_at: null,
  is_mine: false,
  counts: { entities: 12, facts: 30, axioms: 3, relationships: 8 },
};

const CHARACTER: MarketplaceListing = {
  ...WORLD,
  listing_id: "l-char",
  kind: "character",
  title: "Mira",
  summary: "Runs the inn",
  tags: [],
  counts: null,
};

function renderPage() {
  const qc = new QueryClient({ defaultOptions: { queries: { retry: false } } });
  return render(
    <QueryClientProvider client={qc}>
      <NotificationProvider>
        <MarketplacePage />
      </NotificationProvider>
    </QueryClientProvider>,
  );
}

let listSpy: ReturnType<typeof vi.spyOn>;

beforeEach(() => {
  vi.restoreAllMocks();
  vi.spyOn(api.authApi, "me").mockResolvedValue({
    auth_disabled: false,
    user: { id: "u-bob", is_admin: false },
  } as never);
  listSpy = vi.spyOn(api.marketplaceApi, "list").mockResolvedValue({
    listings: [WORLD, CHARACTER],
    total: 2,
    limit: 60,
    offset: 0,
  });
});

describe("/marketplace", () => {
  it("lists published listings with their publisher and world counts", async () => {
    renderPage();
    expect(await screen.findByText("Ashfall")).toBeInTheDocument();
    expect(screen.getByText("Mira")).toBeInTheDocument();
    expect(screen.getAllByText("by alice")).toHaveLength(2);
    expect(screen.getByText(/12 entities · 30 facts · 3 axioms · 8 relationships/)).toBeInTheDocument();
  });

  it("says how to publish on the Browse tab, and words a single import correctly", async () => {
    listSpy.mockResolvedValue({
      listings: [{ ...WORLD, import_count: 1 }, CHARACTER],
      total: 2,
      limit: 60,
      offset: 0,
    });
    renderPage();
    expect(await screen.findByText("1 import")).toBeInTheDocument();
    expect(screen.getByText("2 imports")).toBeInTheDocument();
    expect(screen.queryByText("1 imports")).toBeNull();
    expect(screen.getByText(/To share your own/)).toBeInTheDocument();
  });

  it("filters by kind and switches to My listings", async () => {
    renderPage();
    await screen.findByText("Ashfall");

    await userEvent.click(screen.getByRole("button", { name: "Worlds" }));
    await waitFor(() => expect(listSpy).toHaveBeenLastCalledWith(expect.objectContaining({ kind: "world" })));

    await userEvent.click(screen.getByRole("tab", { name: "My listings" }));
    await waitFor(() => expect(listSpy).toHaveBeenLastCalledWith(expect.objectContaining({ mine: true })));
  });

  it("opens a listing, imports a copy and links to it", async () => {
    const detail: MarketplaceListingDetail = {
      ...WORLD,
      payload: {
        format: "monitor.world.v1",
        universe: { name: "Ashfall", description: "Embers everywhere" },
        entities: [{ name: "Ember Order", entity_type: "organization", is_archetype: false }],
      },
    };
    vi.spyOn(api.marketplaceApi, "get").mockResolvedValue(detail);
    const importSpy = vi.spyOn(api.marketplaceApi, "importListing").mockResolvedValue({
      kind: "world",
      created_id: "new-universe",
      name: "Ashfall",
      counts: { entities: 12, facts: 30, axioms: 3, relationships: 8 },
      error_count: 0,
    });

    renderPage();
    await userEvent.click(await screen.findByRole("button", { name: "Open listing Ashfall" }));
    expect(await screen.findByText("Embers everywhere")).toBeInTheDocument();
    expect(screen.getByText(/Ember Order/)).toBeInTheDocument();

    await userEvent.click(screen.getByRole("button", { name: /import a copy/i }));
    expect(importSpy).toHaveBeenCalledWith("l-world");
    const link = await screen.findByRole("link", { name: /open my copy/i });
    expect(link).toHaveAttribute("href", "/forge/worlds?universe=new-universe");
  });

  it("shows the publisher's controls only on their own listing", async () => {
    vi.spyOn(api.marketplaceApi, "get").mockResolvedValue({ ...CHARACTER, is_mine: true, payload: { data: {} } });
    const unlist = vi.spyOn(api.marketplaceApi, "unlist").mockResolvedValue({} as never);

    renderPage();
    await userEvent.click(await screen.findByRole("button", { name: "Open listing Mira" }));
    await userEvent.click(await screen.findByRole("button", { name: "Unlist" }));
    expect(unlist).toHaveBeenCalledWith("l-char");
    expect(screen.queryByRole("button", { name: "Remove" })).not.toBeInTheDocument();
  });

  it("shows an empty state", async () => {
    listSpy.mockResolvedValue({ listings: [], total: 0, limit: 60, offset: 0 });
    renderPage();
    expect(await screen.findByText("Nothing here yet.")).toBeInTheDocument();
  });
});
