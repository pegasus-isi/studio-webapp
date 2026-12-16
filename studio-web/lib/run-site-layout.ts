import type { SiteChoice } from "@/lib/vocabulary";

/** The hosted sites whose jobs the placement choice routes (run_placement.HOSTED_SITES). */
export const PLACEMENT_SITES: ReadonlyArray<string> = ["compute", "condorpool"];

/**
 * Which shape "Choose where to run the workflow" takes.
 *
 * On hosted it is always the two placement cards, Studio's Compute
 * Resources and Bring Your Own Compute (#743). Other sites a project's
 * catalog defines (a leftover `condorpool`, "This machine", a second site)
 * are not offered there: they read as more kinds of compute next to the two
 * that exist.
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
  /** Every site, main and "more places": a hosted project whose only pool
   *  entry was demoted (a generator-written `condorpool`) still has one. */
  sites?: ReadonlyArray<SiteChoice>;
}): RunSiteLayout {
  const { paramsLoaded, provisioningSettled, hosted, primarySites } = opts;
  if (!paramsLoaded || !provisioningSettled) return { kind: "loading" };
  if (hosted) {
    // `compute` (the hosted catalog's) before `condorpool`, main sites first.
    const pick = (list: ReadonlyArray<SiteChoice>) =>
      PLACEMENT_SITES.map((v) => list.find((s) => s.value === v)).find(Boolean);
    const site = pick(primarySites) ?? pick(opts.sites ?? []);
    // No pool site at all (a catalog Studio does not manage): nothing for
    // the two cards to stand for, so the project's own sites are listed.
    if (site) return { kind: "pool", site };
  }
  return { kind: "list" };
}

/**
 * Whether "More places" (sites the backend demoted: a generator-written
 * `condorpool`, "This machine") is offered at all. Not on hosted, where the
 * two cards are the whole choice (#743), and not under Open OnDemand, where
 * the administrator's cluster is: a leftover pool entry or the session's own
 * node there is a place nobody should be sending an analysis to.
 */
export function offersMorePlaces(
  layout: RunSiteLayout,
  deployment: string | null | undefined
): boolean {
  return layout.kind === "list" && deployment !== "ood";
}

/**
 * The site a saved choice must move to so that Run never uses a site the
 * panel does not show (#743), or null when it is fine as it is.
 */
export function siteToShow(opts: {
  layout: RunSiteLayout;
  deployment: string | null | undefined;
  chosen: string;
  primarySites: ReadonlyArray<SiteChoice>;
  defaultSite: string;
}): string | null {
  const { layout, deployment, chosen, primarySites, defaultSite } = opts;
  if (layout.kind === "pool") {
    return chosen === layout.site.value ? null : layout.site.value;
  }
  if (layout.kind !== "list" || offersMorePlaces(layout, deployment)) return null;
  if (primarySites.length === 0 || primarySites.some((s) => s.value === chosen)) {
    return null;
  }
  return primarySites.some((s) => s.value === defaultSite)
    ? defaultSite
    : primarySites[0].value;
}
