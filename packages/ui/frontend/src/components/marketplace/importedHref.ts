import type { MarketplaceImportResult } from "@/lib/types";

/** Where the importer finds their new copy (MP-11). */
export function importedHref(result: MarketplaceImportResult): string {
  if (result.kind === "world") return `/forge/worlds?universe=${encodeURIComponent(result.created_id)}`;
  if (result.kind === "character") return "/light-rp";
  return "/play";
}
