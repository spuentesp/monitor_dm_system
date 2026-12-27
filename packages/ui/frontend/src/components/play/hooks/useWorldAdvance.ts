"use client";

import { useEffect } from "react";
import { useQuery, useQueryClient } from "@tanstack/react-query";

import { chatApi } from "@/lib/api";
import { PLAY_KEYS } from "@/lib/query-keys";
import type { WorldStatus } from "@/lib/types";

/**
 * M-36: after a scene ends the world moves in the background. While it moves
 * this polls its status; when it is done the transcript and session state are
 * read again, so the next scene shows up without a reload.
 */
export function useWorldAdvance(sessionId: string | null, watching: boolean): WorldStatus | undefined {
  const qc = useQueryClient();
  const { data } = useQuery({
    queryKey: PLAY_KEYS.world(sessionId),
    queryFn: () => chatApi.worldStatus(sessionId!),
    enabled: !!sessionId && watching,
    refetchInterval: (query) => (query.state.data?.status === "advancing" ? 2_000 : false),
  });

  const status = data?.status;
  useEffect(() => {
    if (!sessionId || !watching || !status || status === "advancing") return;
    qc.invalidateQueries({ queryKey: PLAY_KEYS.messages(sessionId) });
    qc.invalidateQueries({ queryKey: PLAY_KEYS.state(sessionId) });
    qc.invalidateQueries({ queryKey: PLAY_KEYS.sessions });
  }, [qc, sessionId, watching, status]);

  return watching ? data : undefined;
}
