import type { SiteChoice } from "@/lib/vocabulary";

/** The hosted sites whose jobs the placement choice routes (run_placement.HOSTED_SITES). */
export const PLACEMENT_SITES: ReadonlyArray<string> = ["compute", "condorpool"];

/**
 * Which shape "Choose where to run the workflow" takes.
 *
 * - `loading`: the project's sites (`/params`) or the deployment
 *   (`/provisioning/status`) have not answered yet. Nothing is chosen.
 * - `pool`: hosted, with Studio's pool the only main site, so the question is
 *   only whose machines (the placement cards).
 * - `list`: one radio per site.
 *
 * "Not loaded yet" has to be its own state (#732). Before it was, the panel
 * drew the built-in local/condorpool pair (what `siteChoices(undefined)` gives
 * an older backend that sends no sites) with the placement radios under it,
 * then swapped both for the hosted card when `/params` arrived: two options
 * selected at once, the Run button moving under the pointer, and a click in
 * that window saving `local` or a `condorpool` placement for the project.
 */
export type RunSiteLayout =
  | { kind: "loading" }
  | { kind: "pool"; site: SiteChoice }
  | { kind: "list" };

export function runSiteLayout(opts: {
  /** `/params` has answered (`params !== undefined`), with or without sites. */
  paramsLoaded: boolean;
  /** `/provisioning/status` has answered or given up; an error must not
   *  leave the panel loading forever. */
  provisioningSettled: boolean;
  hosted: boolean;
  primarySites: ReadonlyArray<SiteChoice>;
}): RunSiteLayout {
  const { paramsLoaded, provisioningSettled, hosted, primarySites } = opts;
  if (!paramsLoaded || !provisioningSettled) return { kind: "loading" };
  if (
    hosted &&
    primarySites.length === 1 &&
    PLACEMENT_SITES.includes(primarySites[0].value)
  ) {
    return { kind: "pool", site: primarySites[0] };
  }
  return { kind: "list" };
}
