"use client";

import Link from "next/link";
import { useQuery } from "@tanstack/react-query";
import { AlertTriangle } from "lucide-react";
import { useLLMProviders } from "@/hooks/use-llm";
import { authApi } from "@/lib/api";
import type { LLMConnection } from "@/lib/types";

/** Says which default chat models are not in use and which model answers instead. */
export function ReplacedModelNotice({ providers, linkToConfig = false }: { providers: LLMConnection[]; linkToConfig?: boolean }) {
  const replaced = providers.filter((p) => p.replaced_by);
  if (replaced.length === 0) return null;
  return (
    <div
      role="status"
      data-testid="replaced-model-notice"
      className="flex items-start gap-2 border border-amber-500/30 bg-amber-500/10 px-4 py-2 text-xs text-amber-100"
    >
      <AlertTriangle className="mt-0.5 h-3.5 w-3.5 flex-shrink-0" />
      <div className="space-y-1">
        {replaced.map((p) => (
          <p key={p.id}>
            <span className="font-medium">
              Your default {p.role} model, {p.name} ({p.model}), is not in use.
            </span>{" "}
            {p.replaced_by} answers instead.{" "}
            {p.status === "error" ? "Its last test failed." : "It has not been tested yet."}
          </p>
        ))}
        <p className="opacity-80">
          {linkToConfig ? (
            <>Press Test on it in <Link href="/config" className="underline">Configuration</Link> to use it.</>
          ) : (
            "Press Test on it to use it."
          )}
        </p>
      </div>
    </div>
  );
}

/** The same notice on the play screen. Only admins can read or change the providers. */
export function AdminReplacedModelNotice() {
  const { data: me } = useQuery({ queryKey: ["auth-me"], queryFn: authApi.me, retry: false, staleTime: 60_000 });
  const { data: providers = [] } = useLLMProviders(!!me?.user.is_admin);
  return <ReplacedModelNotice providers={providers} linkToConfig />;
}
