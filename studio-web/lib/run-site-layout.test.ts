import { describe, expect, it } from "vitest";

import { offersMorePlaces, runSiteLayout, siteToShow } from "@/lib/run-site-layout";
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

  it("shows only the pool card on hosted even beside other sites (#743)", () => {
    const layout = runSiteLayout({
      paramsLoaded: true,
      provisioningSettled: true,
      hosted: true,
      primarySites: EXECUTION_SITES,
    });
    expect(layout.kind === "pool" && layout.site.value).toBe("condorpool");
  });

  it("prefers compute over condorpool on hosted", () => {
    const both = siteChoices([
      { name: "condorpool", style: "condor", source: "project" },
      { name: "compute", style: "condor", source: "hosted" },
    ]);
    const layout = runSiteLayout({
      paramsLoaded: true, provisioningSettled: true, hosted: true, primarySites: both,
    });
    expect(layout.kind === "pool" && layout.site.value).toBe("compute");
  });

  it("finds a demoted pool site on hosted", () => {
    const sites = siteChoices([
      { name: "condorpool", style: "condor", source: "project", advanced: true },
      { name: "frontera", style: "slurm", source: "project" },
    ]);
    const layout = runSiteLayout({
      paramsLoaded: true,
      provisioningSettled: true,
      hosted: true,
      primarySites: sites.filter((s) => !s.advanced),
      sites,
    });
    expect(layout.kind === "pool" && layout.site.value).toBe("condorpool");
  });

  it("lists sites on hosted only when there is no pool site", () => {
    const slurm = siteChoices([{ name: "frontera", style: "slurm", source: "project" }]);
    expect(
      runSiteLayout({
        paramsLoaded: true, provisioningSettled: true, hosted: true,
        primarySites: slurm, sites: slurm,
      })
    ).toEqual({ kind: "list" });
  });
});


describe("unused run locations (#743)", () => {
  const cluster = siteChoices([
    { name: "compute", style: "slurm", source: "hosted", label: "Anvil" },
  ]);
  const list = { kind: "list" } as const;

  it("offers More places only outside hosted and OOD", () => {
    expect(offersMorePlaces(list, "ood")).toBe(false);
    expect(offersMorePlaces(list, "local")).toBe(true);
    expect(offersMorePlaces({ kind: "loading" }, "local")).toBe(false);
  });

  it("moves a hidden OOD choice to the cluster", () => {
    expect(
      siteToShow({ layout: list, deployment: "ood", chosen: "condorpool", primarySites: cluster, defaultSite: "compute" })
    ).toBe("compute");
    expect(
      siteToShow({ layout: list, deployment: "ood", chosen: "compute", primarySites: cluster, defaultSite: "compute" })
    ).toBeNull();
  });

  it("moves a hosted choice to the pool site", () => {
    const layout = runSiteLayout({
      paramsLoaded: true, provisioningSettled: true, hosted: true, primarySites: hostedCatalog,
    });
    expect(
      siteToShow({ layout, deployment: "hosted", chosen: "local", primarySites: hostedCatalog, defaultSite: "compute" })
    ).toBe("compute");
  });

  it("leaves a local install's choice alone, More places included", () => {
    expect(
      siteToShow({ layout: list, deployment: "local", chosen: "local", primarySites: EXECUTION_SITES, defaultSite: "condorpool" })
    ).toBeNull();
  });
});
