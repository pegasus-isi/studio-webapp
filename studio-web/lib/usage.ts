/**
 * Usage events only the browser sees (#729), sent to `POST /api/usage/event`.
 *
 * Everything else is counted server-side by the route that does the work.
 * The server accepts only the metrics, labels and values it lists
 * (`usage_telemetry.CLIENT_EVENTS`), and nothing here sends text: an error's
 * class name, never its message; "this was a re-send", never the prompt.
 */

import { apiUrl } from "@/lib/urls";

/** A prompt sent again unchanged within this window counts as a re-send:
 * a cheap "that didn't work" signal. */
export const RESEND_WINDOW_MS = 5 * 60 * 1000;

export interface LastPrompt {
  text: string;
  at: number;
}

export function isResend(
  previous: LastPrompt | undefined,
  text: string,
  now: number
): boolean {
  if (!previous) return false;
  if (now - previous.at > RESEND_WINDOW_MS) return false;
  return previous.text.trim() === text.trim();
}

/** The class of an engine error, as a short slug, or null for the abort a
 * Stop press produces (the server counts Stop from the abort call itself). */
export function errorKind(error: unknown): string | null {
  const name = (error as { name?: unknown } | null | undefined)?.name;
  if (name === "MessageAbortedError") return null;
  const raw = typeof name === "string" && name ? name : "unknown";
  return raw.replace(/[^A-Za-z0-9._-]/g, "_").slice(0, 64);
}

/** Fire-and-forget: telemetry never surfaces an error to the user. */
export function countUsage(metric: string, labels: Record<string, string>): void {
  try {
    void fetch(apiUrl("/usage/event"), {
      method: "POST",
      headers: { "Content-Type": "application/json" },
      body: JSON.stringify({ metric, labels }),
      keepalive: true,
    }).catch(() => undefined);
  } catch {
    // apiUrl needs a document; outside a browser there is nothing to count.
  }
}

export function countFeature(feature: "examples" | "notebooks" | "dag_viewer"): void {
  countUsage("studio.feature.uses", { feature, action: "opened" });
}
