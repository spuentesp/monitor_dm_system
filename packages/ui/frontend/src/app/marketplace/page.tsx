"use client";

import { useState } from "react";
import Link from "next/link";
import { useMutation, useQuery, useQueryClient } from "@tanstack/react-query";
import { Download, Globe2, RefreshCw, Search, Store, UserRound, Users } from "lucide-react";
import { DialogFooter, DialogShell } from "@/components/DialogShell";
import { useNotify } from "@/components/NotificationProvider";
import { importedHref } from "@/components/marketplace/importedHref";
import { apiDetail } from "@/components/marketplace/PublishDialog";
import { authApi, marketplaceApi } from "@/lib/api";
import type { ListingKind, MarketplaceImportResult, MarketplaceListing, MarketplaceListingDetail } from "@/lib/types";
import { cn } from "@/lib/utils";

// ─── Marketplace (MP-10 / MP-11) ──────────────────────────────
// Browse worlds, characters and character templates other users published,
// and import your own copy. "My listings" manages what you published.

function importsLabel(n: number): string {
  return `${n} ${n === 1 ? "import" : "imports"}`;
}

const KINDS: { value: ListingKind | "all"; label: string }[] = [
  { value: "all", label: "All" },
  { value: "world", label: "Worlds" },
  { value: "character", label: "Characters" },
  { value: "character_template", label: "Templates" },
];

const KIND_META: Record<ListingKind, { label: string; icon: typeof Globe2; tag: string }> = {
  world: { label: "World", icon: Globe2, tag: "tag-cyan" },
  character: { label: "Character", icon: UserRound, tag: "tag-purple" },
  character_template: { label: "Template", icon: Users, tag: "tag-amber" },
};

function countsLine(counts: Record<string, number> | null): string | null {
  if (!counts) return null;
  return `${counts.entities ?? 0} entities · ${counts.facts ?? 0} facts · ${counts.axioms ?? 0} axioms · ${
    counts.relationships ?? 0
  } relationships`;
}

function ListingCard({ listing, onOpen }: { listing: MarketplaceListing; onOpen: () => void }) {
  const meta = KIND_META[listing.kind];
  const Icon = meta.icon;
  return (
    <button
      type="button"
      onClick={onOpen}
      className="glass flex flex-col gap-2 rounded-2xl p-4 text-left transition-colors hover:border-cyan-500/30"
      aria-label={`Open listing ${listing.title}`}
    >
      <div className="flex items-center gap-2">
        <Icon className="h-4 w-4 text-slate-400" />
        <span className={cn(meta.tag, "text-[10px]")}>{meta.label}</span>
        {listing.status !== "published" && <span className="tag-dim text-[10px]">{listing.status}</span>}
        {listing.contains_ingested && (
          <span className="tag-dim text-[10px]" title="Includes material extracted from uploaded documents">
            includes source material
          </span>
        )}
        <span className="ml-auto text-[10px] text-slate-500">{importsLabel(listing.import_count)}</span>
      </div>
      <div className="truncate text-sm font-semibold text-slate-100">{listing.title}</div>
      {listing.summary && <p className="line-clamp-2 text-xs text-slate-400">{listing.summary}</p>}
      {countsLine(listing.counts) && <p className="text-[11px] text-slate-500">{countsLine(listing.counts)}</p>}
      <div className="mt-auto flex flex-wrap items-center gap-1 pt-1">
        {listing.tags.map((t) => (
          <span key={t} className="tag-dim text-[10px]">
            {t}
          </span>
        ))}
        <span className="ml-auto text-[10px] text-slate-500">
          {listing.is_mine ? "by you" : `by ${listing.publisher_name || "unknown"}`}
        </span>
      </div>
    </button>
  );
}

function PayloadPreview({ listing }: { listing: MarketplaceListingDetail }) {
  const p = listing.payload as Record<string, unknown>;
  if (listing.kind === "world") {
    const universe = (p.universe ?? {}) as Record<string, string>;
    const entities = ((p.entities ?? []) as { name: string; entity_type: string; is_archetype: boolean }[]).slice(
      0,
      30,
    );
    return (
      <div className="space-y-2">
        {universe.description && <p className="text-xs text-slate-300">{universe.description}</p>}
        <p className="text-[11px] text-slate-500">{countsLine(listing.counts)}</p>
        {entities.length > 0 && (
          <ul className="max-h-48 space-y-0.5 overflow-y-auto text-xs text-slate-400">
            {entities.map((e, i) => (
              <li key={`${e.name}-${i}`}>
                {e.name} <span className="text-slate-600">({e.is_archetype ? "type" : e.entity_type})</span>
              </li>
            ))}
          </ul>
        )}
      </div>
    );
  }
  if (listing.kind === "character") {
    const data = (p.data ?? {}) as Record<string, string>;
    return (
      <div className="space-y-2 text-xs text-slate-300">
        {data.description && <p className="whitespace-pre-line">{data.description}</p>}
        {data.personality && <p className="text-slate-400">Personality: {data.personality}</p>}
        {data.first_mes && <p className="italic text-slate-400">“{data.first_mes}”</p>}
      </div>
    );
  }
  const beats = (p.backstory_beats ?? []) as string[];
  return (
    <div className="space-y-2 text-xs text-slate-300">
      {typeof p.concept === "string" && p.concept && <p>{p.concept}</p>}
      {typeof p.personality === "string" && p.personality && <p className="text-slate-400">{p.personality}</p>}
      {beats.length > 0 && (
        <ol className="list-decimal space-y-0.5 pl-4 text-slate-400">
          {beats.map((b, i) => (
            <li key={i}>{b}</li>
          ))}
        </ol>
      )}
    </div>
  );
}

function ListingDialog({
  listingId,
  isAdmin,
  onClose,
}: {
  listingId: string;
  isAdmin: boolean;
  onClose: () => void;
}) {
  const qc = useQueryClient();
  const { notify } = useNotify();
  const [imported, setImported] = useState<MarketplaceImportResult | null>(null);
  const detail = useQuery({
    queryKey: ["marketplace", "listing", listingId],
    queryFn: () => marketplaceApi.get(listingId),
  });
  const refresh = () => void qc.invalidateQueries({ queryKey: ["marketplace"] });

  const importMut = useMutation({
    mutationFn: () => marketplaceApi.importListing(listingId),
    onSuccess: (result) => {
      setImported(result);
      refresh();
      notify(
        result.error_count ? "info" : "success",
        result.error_count
          ? `Imported "${result.name}" — ${result.error_count} item(s) could not be copied`
          : `Imported "${result.name}"`,
      );
    },
    onError: (err: unknown) => notify("error", apiDetail(err)),
  });
  const actionMut = useMutation({
    mutationFn: (action: "unlist" | "relist" | "republish" | "remove" | "restore") =>
      action === "republish" ? marketplaceApi.republish(listingId) : marketplaceApi[action](listingId),
    onSuccess: () => refresh(),
    onError: (err: unknown) => notify("error", apiDetail(err)),
  });

  const listing = detail.data;
  return (
    <DialogShell
      title={listing?.title ?? "Listing"}
      icon={Store}
      onClose={onClose}
      maxWidthClassName="max-w-lg"
      footer={
        listing && (
          <DialogFooter>
            {listing.is_mine && (
              <>
                <button
                  type="button"
                  className="btn-ghost mr-auto flex items-center gap-1 px-3 py-2 text-xs"
                  disabled={actionMut.isPending}
                  onClick={() => actionMut.mutate("republish")}
                  title="Replace the published copy with the current version"
                >
                  <RefreshCw className="h-3 w-3" /> Republish
                </button>
                {listing.status === "published" && (
                  <button
                    type="button"
                    className="btn-ghost px-3 py-2 text-xs"
                    onClick={() => actionMut.mutate("unlist")}
                  >
                    Unlist
                  </button>
                )}
                {listing.status === "unlisted" && (
                  <button
                    type="button"
                    className="btn-ghost px-3 py-2 text-xs"
                    onClick={() => actionMut.mutate("relist")}
                  >
                    Relist
                  </button>
                )}
              </>
            )}
            {isAdmin && listing.status !== "removed" && (
              <button type="button" className="btn-danger px-3 py-2 text-xs" onClick={() => actionMut.mutate("remove")}>
                Remove
              </button>
            )}
            {isAdmin && listing.status === "removed" && (
              <button type="button" className="btn-ghost px-3 py-2 text-xs" onClick={() => actionMut.mutate("restore")}>
                Restore
              </button>
            )}
            {imported ? (
              <Link href={importedHref(imported)} className="btn-cyber px-4 py-2 text-sm" onClick={onClose}>
                Open my copy
              </Link>
            ) : (
              listing.status === "published" && (
                <button
                  type="button"
                  className="btn-cyber flex items-center gap-2 px-4 py-2 text-sm"
                  disabled={importMut.isPending}
                  onClick={() => importMut.mutate()}
                >
                  <Download className="h-4 w-4" /> {importMut.isPending ? "Importing…" : "Import a copy"}
                </button>
              )
            )}
          </DialogFooter>
        )
      }
    >
      <div className="space-y-3 p-4">
        {detail.isLoading && <p className="text-xs text-slate-500">Loading…</p>}
        {detail.isError && (
          <p role="alert" className="text-xs text-red-300">
            {apiDetail(detail.error)}
          </p>
        )}
        {listing && (
          <>
            <div className="flex flex-wrap items-center gap-2 text-[11px] text-slate-500">
              <span className={cn(KIND_META[listing.kind].tag, "text-[10px]")}>{KIND_META[listing.kind].label}</span>
              <span>{listing.is_mine ? "Published by you" : `Published by ${listing.publisher_name || "unknown"}`}</span>
              <span>· {importsLabel(listing.import_count)}</span>
            </div>
            {listing.summary && <p className="text-sm text-slate-300">{listing.summary}</p>}
            {listing.contains_ingested && (
              <p className="text-[11px] text-amber-300/80">
                Includes material extracted from documents the publisher uploaded; they attested they may share it.
              </p>
            )}
            <PayloadPreview listing={listing} />
          </>
        )}
      </div>
    </DialogShell>
  );
}

export default function MarketplacePage() {
  const [tab, setTab] = useState<"browse" | "mine">("browse");
  const [kind, setKind] = useState<ListingKind | "all">("all");
  const [query, setQuery] = useState("");
  const [openId, setOpenId] = useState<string | null>(null);
  const me = useQuery({ queryKey: ["auth", "me"], queryFn: authApi.me, staleTime: 60_000 });
  const isAdmin = Boolean(me.data?.user?.is_admin);

  const listings = useQuery({
    queryKey: ["marketplace", "list", tab, kind, query],
    queryFn: () =>
      marketplaceApi.list({
        kind: kind === "all" ? undefined : kind,
        q: query.trim() || undefined,
        mine: tab === "mine" || undefined,
        limit: 60,
      }),
  });

  return (
    <div className="mx-auto flex max-w-6xl flex-col gap-5 p-6">
      <header className="flex flex-wrap items-end justify-between gap-3">
        <div>
          <h1 className="flex items-center gap-2 text-xl font-semibold text-slate-100">
            <Store className="h-5 w-5 text-cyan-300" /> Marketplace
          </h1>
          <p className="mt-1 text-sm text-slate-500">
            Worlds, characters and templates shared by other players. Importing gives you your own copy.
          </p>
          <p className="mt-1 text-xs text-slate-600">
            To share your own: open a world in Forge → Worlds, a character in Light RP, or a character template, and
            choose Publish.
          </p>
        </div>
        <div className="flex gap-1" role="tablist">
          {(["browse", "mine"] as const).map((t) => (
            <button
              key={t}
              role="tab"
              aria-selected={tab === t}
              type="button"
              onClick={() => setTab(t)}
              className={cn(
                "rounded-lg border px-3 py-1.5 text-xs",
                tab === t ? "border-cyan-500/30 bg-cyan-500/15 text-cyan-300" : "border-white/5 text-slate-500",
              )}
            >
              {t === "browse" ? "Browse" : "My listings"}
            </button>
          ))}
        </div>
      </header>

      <div className="flex flex-wrap items-center gap-2">
        {KINDS.map((k) => (
          <button
            key={k.value}
            type="button"
            onClick={() => setKind(k.value)}
            aria-pressed={kind === k.value}
            className={cn(
              "rounded-full border px-3 py-1 text-xs",
              kind === k.value ? "border-cyan-500/30 bg-cyan-500/10 text-cyan-300" : "border-white/5 text-slate-500",
            )}
          >
            {k.label}
          </button>
        ))}
        <label className="relative ml-auto">
          <Search className="pointer-events-none absolute left-2.5 top-2 h-3.5 w-3.5 text-slate-500" />
          <input
            className="input-cyber w-64 py-1.5 !pl-8 text-xs"
            placeholder="Search the marketplace"
            aria-label="Search the marketplace"
            value={query}
            onChange={(e) => setQuery(e.target.value)}
          />
        </label>
      </div>

      {listings.isLoading ? (
        <p className="text-sm text-slate-500">Loading listings…</p>
      ) : listings.isError ? (
        <div role="alert" className="glass rounded-xl px-5 py-4 text-sm text-red-300/80">
          Couldn&apos;t load the marketplace — {apiDetail(listings.error)}
        </div>
      ) : (listings.data?.listings.length ?? 0) === 0 ? (
        <div className="glass rounded-2xl border border-dashed border-white/10 px-6 py-12 text-center text-sm text-slate-500">
          {tab === "mine"
            ? "You haven't published anything yet. Use Publish on a world (Forge), a character (Light RP) or a character template."
            : "Nothing here yet."}
        </div>
      ) : (
        <div className="grid grid-cols-1 gap-3 sm:grid-cols-2 lg:grid-cols-3">
          {listings.data!.listings.map((l) => (
            <ListingCard key={l.listing_id} listing={l} onOpen={() => setOpenId(l.listing_id)} />
          ))}
        </div>
      )}

      {openId && <ListingDialog listingId={openId} isAdmin={isAdmin} onClose={() => setOpenId(null)} />}
    </div>
  );
}
