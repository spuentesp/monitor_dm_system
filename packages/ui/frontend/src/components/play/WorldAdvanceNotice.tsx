"use client";

import { Loader2, TriangleAlert } from "lucide-react";

import type { WorldStatus } from "@/lib/types";

/** M-36: tells the player the world is moving after the scene, or that it could not. */
export function WorldAdvanceNotice({ world }: { world: WorldStatus | undefined }) {
  if (world?.status === "advancing") {
    return (
      <div role="status" className="flex items-center gap-2 px-4 py-2 text-xs text-cyan-200 bg-cyan-500/10 border-b border-cyan-500/30">
        <Loader2 className="w-3 h-3 animate-spin" aria-hidden />
        The world is moving after the scene. Your next turn will start when it is done.
      </div>
    );
  }
  if (world?.status === "failed") {
    return (
      <div role="alert" className="flex items-center gap-2 px-4 py-2 text-xs text-amber-200 bg-amber-500/10 border-b border-amber-500/30">
        <TriangleAlert className="w-3 h-3" aria-hidden />
        The world could not move after the scene{world.error ? `: ${world.error}` : "."} You can keep playing.
      </div>
    );
  }
  return null;
}
