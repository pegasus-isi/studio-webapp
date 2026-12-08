import { statusLabel } from "@/lib/vocabulary";

/**
 * The ⌘K palette's second line for an analysis: its run count and status,
 * or the status alone before its first run. Both go through statusLabel
 * (#724): the no-run branch printed the raw value, so an analysis nobody
 * had run yet read "draft" beside "2 runs · Failed".
 */
export function analysisDetail(runCount: number, status: string): string {
  const label = statusLabel(status);
  if (runCount <= 0) return label;
  return `${runCount} run${runCount !== 1 ? "s" : ""} · ${label}`;
}
