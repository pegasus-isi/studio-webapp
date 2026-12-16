import { describe, expect, it } from "vitest";

import { runSiteLayout } from "@/lib/run-site-layout";
import { EXECUTION_SITES, siteChoices } from "@/lib/vocabulary";

const hostedCatalog = siteChoices([
  { name: "compute", style: "condor", source: "hosted" },
]);

describe("runSiteLayout", () => {
  it("is loading until /params has answered", () => {
    // The #732 window: provisioning already says hosted, /params is still in
    // flight, and siteChoices(undefined) would offer the built-in pair.
    expect(
      runSiteLayout({
        paramsLoaded: false,
        provisioningSettled: true,
        hosted: true,
        primarySites: siteChoices(undefined),
      })
    ).toEqual({ kind: "loading" });
  });

  it("is loading until the deployment is known", () => {
    expect(
      runSiteLayout({
        paramsLoaded: true,
        provisioningSettled: false,
        hosted: false,
        primarySites: hostedCatalog,
      })
    ).toEqual({ kind: "loading" });
  });

  it("shows the pool card for a hosted catalog with only compute", () => {
    const layout = runSiteLayout({
      paramsLoaded: true,
      provisioningSettled: true,
      hosted: true,
      primarySites: hostedCatalog,
    });
    expect(layout.kind).toBe("pool");
    expect(layout.kind === "pool" && layout.site.value).toBe("compute");
  });

  it("lists the built-in sites for a loaded /params with no sites", () => {
    // An older backend: loaded, but nothing to say about sites.
    const primarySites = siteChoices(undefined).filter((s) => !s.advanced);
    expect(primarySites).toEqual(EXECUTION_SITES);
    expect(
      runSiteLayout({
        paramsLoaded: true,
        provisioningSettled: true,
        hosted: false,
        primarySites,
      })
    ).toEqual({ kind: "list" });
  });

  it("lists sites on hosted when the pool is not the only main site", () => {
    expect(
      runSiteLayout({
        paramsLoaded: true,
        provisioningSettled: true,
        hosted: true,
        primarySites: EXECUTION_SITES,
      })
    ).toEqual({ kind: "list" });
  });
});
