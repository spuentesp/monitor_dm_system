// @vitest-environment happy-dom
import { describe, it, expect, vi } from "vitest";
import { render, screen } from "@testing-library/react";
import { QueryClient, QueryClientProvider } from "@tanstack/react-query";
import * as api from "@/lib/api";
import { GraphTab } from "./GraphTab";

// next/link prefetches routes over the network; a plain anchor keeps the test hermetic.
vi.mock("next/link", () => ({
  default: ({ href, children, ...rest }: { href: string; children: React.ReactNode }) => (
    <a href={href} {...rest}>
      {children}
    </a>
  ),
}));

// The React Flow canvas needs layout APIs happy-dom lacks; the toolbar is what is under test.
vi.mock("./GraphCanvas", () => ({ GraphCanvas: () => <div data-testid="canvas" /> }));

// Usability test 2026-12-01: the World Graph had no way to add an entity; the
// only path was "Explore graph" buried in the tree view.

function renderTab() {
  const qc = new QueryClient({ defaultOptions: { queries: { retry: false } } });
  return render(
    <QueryClientProvider client={qc}>
      <GraphTab />
    </QueryClientProvider>,
  );
}

// Spies stay installed between tests (mockWorld re-stubs them): a refetch still
// in flight from the previous test must not fall through to the network.
function mockWorld(universeIds: string[]) {
  vi.spyOn(api.universesApi, "listMultiverses").mockResolvedValue([{ id: "mv1", name: "Saltmarsh" }] as never);
  vi.spyOn(api.universesApi, "listUniverses").mockResolvedValue(
    universeIds.map((id) => ({ id, name: `U-${id}`, multiverse_id: "mv1" })) as never,
  );
  vi.spyOn(api.graphApi, "getWorldGraph").mockResolvedValue({ nodes: [], edges: [], entity_types: [] } as never);
}

describe("World Graph — add entities", () => {
  it("links to the explorer on the only universe", async () => {
    mockWorld(["u1"]);
    renderTab();
    const link = await screen.findByRole("link", { name: /Add entities/ });
    expect(link).toHaveAttribute("href", "/explorer?universe=u1");
  });

  it("opens the explorer unscoped when several universes exist and none is selected", async () => {
    mockWorld(["u1", "u2"]);
    renderTab();
    const link = await screen.findByRole("link", { name: /Add entities/ });
    expect(link).toHaveAttribute("href", "/explorer");
  });

  it("is absent before the user has any universe", async () => {
    mockWorld([]);
    renderTab();
    await screen.findByTestId("canvas").catch(() => null);
    expect(screen.queryByRole("link", { name: /Add entities/ })).toBeNull();
  });
});
