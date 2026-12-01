// Small utility for extracting a human-readable message from an unknown
// error value. React Query callbacks (onError) and try/catch blocks all
// receive `unknown` in our codebase; this gives them one canonical way to
// pull a string out without sprinkling `as any` casts everywhere.

/**
 * Return a human-readable string for an unknown thrown value.
 *
 * Handles the common shapes we see:
 *  - Error / DOMException: use `.message`
 *  - string: return as-is
 *  - { message: string }: use `.message`
 *  - anything else: stringify
 *
 * Accepts `unknown` so callers can pass a caught exception directly:
 *   try { ... } catch (e) { notify("error", errorMessage(e)); }
 */
export function errorMessage(err: unknown): string {
  if (typeof err === "string") return apiDetail(err);
  if (err == null) return String(err);
  if (typeof err === "object" && "message" in err) {
    const m = (err as { message?: unknown }).message;
    if (typeof m === "string" && m.length > 0) return apiDetail(m);
  }
  if (err instanceof Error) return err.message;
  try {
    return JSON.stringify(err);
  } catch {
    return String(err);
  }
}

/**
 * ApiError carries the raw response body. When that body is FastAPI's
 * `{"detail": ...}` JSON, show the detail text instead of the JSON: a string
 * as-is, a validation list as "field: message" pairs. Anything else is
 * returned unchanged.
 */
export function apiDetail(text: string): string {
  const trimmed = text.trim();
  if (!trimmed.startsWith("{")) return text;
  let parsed: unknown;
  try {
    parsed = JSON.parse(trimmed);
  } catch {
    return text;
  }
  if (!parsed || typeof parsed !== "object" || !("detail" in parsed)) return text;
  const detail = (parsed as { detail: unknown }).detail;
  if (typeof detail === "string" && detail) return detail;
  if (Array.isArray(detail)) {
    const parts = detail
      .map((d) => {
        if (!d || typeof d !== "object") return String(d);
        const { loc, msg } = d as { loc?: unknown; msg?: unknown };
        const field = Array.isArray(loc) ? loc.filter((p) => p !== "body").join(".") : "";
        return field ? `${field}: ${String(msg ?? "invalid")}` : String(msg ?? "invalid");
      })
      .filter(Boolean);
    if (parts.length) return parts.join("; ");
  }
  return text;
}
