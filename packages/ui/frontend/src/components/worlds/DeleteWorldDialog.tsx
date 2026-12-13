"use client";

import { useState } from "react";
import { useQuery } from "@tanstack/react-query";
import { Trash2 } from "lucide-react";
import { ConfirmDialog } from "@/components/ConfirmDialog";
import { universesApi } from "@/lib/api";
import { errorMessage } from "@/lib/errors";
import type { Universe } from "@/lib/types";

const plural = (n: number, one: string, many: string) => `${n} ${n === 1 ? one : many}`;

/** Says what a world takes with it, and stays open until the server has deleted it all. */
export function DeleteWorldDialog({
  universe,
  onDelete,
  onClose,
}: {
  universe: Universe;
  onDelete: (id: string) => Promise<unknown>;
  onClose: () => void;
}) {
  const [busy, setBusy] = useState(false);
  const [error, setError] = useState<string | null>(null);
  const { data: contents } = useQuery({
    queryKey: ["universe", universe.id, "contents"],
    queryFn: () => universesApi.getUniverseContents(universe.id),
    staleTime: 0,
  });

  const confirm = async () => {
    setBusy(true);
    setError(null);
    try {
      await onDelete(universe.id);
      onClose();
    } catch (err) {
      setError(errorMessage(err));
      setBusy(false);
    }
  };

  return (
    <ConfirmDialog
      title={`Delete ${universe.name}`}
      icon={Trash2}
      danger
      busy={busy}
      confirmLabel="Delete everything"
      message="This deletes the world and everything in it: characters in the world, stories, scenes, chats, memories, records and images. It cannot be undone."
      onConfirm={confirm}
      onClose={onClose}
    >
      {contents && (
        <p className="text-xs text-slate-400">
          It holds {plural(contents.scenes, "scene", "scenes")}, {plural(contents.chats, "chat", "chats")} and{" "}
          {plural(contents.memories, "memory", "memories")}.
        </p>
      )}
      <p className="text-xs text-slate-500">Your books, packs, game systems and character cards stay in your library.</p>
      {error && (
        <p role="alert" className="text-xs text-red-400">
          {error}
        </p>
      )}
    </ConfirmDialog>
  );
}
