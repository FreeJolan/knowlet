/**
 * Text to show for a failed request. `request()` rejects with a plain
 * `ApiError` object (not an `Error`), whose `detail` is the server's
 * reason — a string, or FastAPI's list of validation errors for a 422.
 * Network failures reject with an `Error`.
 */
export function apiErrorDetail(err: unknown, fallback: string): string {
  if (err && typeof err === "object") {
    const { detail, message } = err as { detail?: unknown; message?: unknown };
    if (typeof detail === "string" && detail) return detail;
    if (Array.isArray(detail)) {
      const msgs = detail
        .map((d) => (d && typeof d === "object" ? (d as { msg?: unknown }).msg : d))
        .filter((m): m is string => typeof m === "string" && m !== "");
      if (msgs.length > 0) return msgs.join("; ");
    }
    if (typeof message === "string" && message) return message;
  }
  return fallback;
}
