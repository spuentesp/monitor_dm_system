"use client";

import { useState } from "react";
import { useMutation, useQueryClient } from "@tanstack/react-query";
import { Store } from "lucide-react";
import { DialogFooter, DialogShell } from "@/components/DialogShell";
import { useNotify } from "@/components/NotificationProvider";
import { ApiError, marketplaceApi } from "@/lib/api";
import type { ListingKind, MarketplaceListingDetail } from "@/lib/types";

// ─── Publish to the marketplace (MP-10) ───────────────────────
// Publishes a frozen copy. Whether the content carries material extracted from
// uploaded documents is only known server-side, so the attestation checkbox
// appears when the server answers 422 asking for it.

const KIND_LABEL: Record<ListingKind, string> = {
  world: "world",
  character: "character",
  character_template: "character template",
};

/** FastAPI error bodies are JSON `{detail}`; fall back to the raw text. */
export function apiDetail(err: unknown): string {
  if (err instanceof ApiError) {
    try {
      const parsed = JSON.parse(err.message) as { detail?: unknown };
      if (typeof parsed.detail === "string") return parsed.detail;
    } catch {
      // not JSON
    }
    return err.message;
  }
  return err instanceof Error ? err.message : String(err);
}

function needsAttestation(err: unknown): boolean {
  return err instanceof ApiError && err.status === 422 && /right to share/i.test(err.message);
}

export function PublishDialog({
  kind,
  sourceId,
  defaultTitle,
  onClose,
  onPublished,
}: {
  kind: ListingKind;
  sourceId: string;
  defaultTitle: string;
  onClose: () => void;
  onPublished?: (listing: MarketplaceListingDetail) => void;
}) {
  const qc = useQueryClient();
  const { notify } = useNotify();
  const [title, setTitle] = useState(defaultTitle);
  const [summary, setSummary] = useState("");
  const [tags, setTags] = useState("");
  const [askAttest, setAskAttest] = useState(false);
  const [attest, setAttest] = useState(false);
  const [error, setError] = useState<string | null>(null);

  const publish = useMutation({
    mutationFn: () =>
      marketplaceApi.publish({
        kind,
        source: sourceId,
        title: title.trim() || undefined,
        summary: summary.trim(),
        tags: tags
          .split(",")
          .map((t) => t.trim())
          .filter(Boolean),
        attest,
      }),
    onSuccess: (listing) => {
      void qc.invalidateQueries({ queryKey: ["marketplace"] });
      notify("success", `Published "${listing.title}" to the marketplace`);
      onPublished?.(listing);
      onClose();
    },
    onError: (err: unknown) => {
      if (needsAttestation(err)) {
        setAskAttest(true);
        setError(null);
        return;
      }
      setError(apiDetail(err));
    },
  });

  return (
    <DialogShell
      title={`Publish ${KIND_LABEL[kind]} to the marketplace`}
      icon={Store}
      onClose={onClose}
      footer={
        <DialogFooter>
          <button type="button" className="btn-ghost px-4 py-2 text-sm" onClick={onClose}>
            Cancel
          </button>
          <button
            type="button"
            className="btn-cyber px-4 py-2 text-sm"
            disabled={publish.isPending || !title.trim() || (askAttest && !attest)}
            onClick={() => publish.mutate()}
          >
            {publish.isPending ? "Publishing…" : "Publish"}
          </button>
        </DialogFooter>
      }
    >
      <div className="space-y-3 p-4 text-sm">
        <p className="text-xs text-slate-400">
          Other users get their own copy when they import it. Later changes you make aren&apos;t shared until you
          republish. {kind === "world" && "Play sessions, stories and GM notes are never included."}
          {kind !== "world" && "GM notes are never included."}
        </p>
        <label className="block space-y-1">
          <span className="text-xs text-slate-400">Title</span>
          <input
            className="input-cyber w-full"
            value={title}
            maxLength={200}
            onChange={(e) => setTitle(e.target.value)}
          />
        </label>
        <label className="block space-y-1">
          <span className="text-xs text-slate-400">Summary</span>
          <textarea
            className="input-cyber w-full"
            rows={3}
            maxLength={2000}
            value={summary}
            onChange={(e) => setSummary(e.target.value)}
          />
        </label>
        <label className="block space-y-1">
          <span className="text-xs text-slate-400">Tags (comma-separated)</span>
          <input className="input-cyber w-full" value={tags} onChange={(e) => setTags(e.target.value)} />
        </label>
        {askAttest && (
          <label className="flex items-start gap-2 rounded-lg border border-amber-500/30 bg-amber-500/5 p-3 text-xs text-amber-200">
            <input type="checkbox" checked={attest} onChange={(e) => setAttest(e.target.checked)} className="mt-0.5" />
            <span>
              This includes material extracted from documents you uploaded. I have the right to share this content,
              including that material.
            </span>
          </label>
        )}
        {error && (
          <p role="alert" className="text-xs text-red-300">
            {error}
          </p>
        )}
      </div>
    </DialogShell>
  );
}
