import { readFileSync } from "node:fs";
import { join } from "node:path";
import type { APIRequestContext } from "@playwright/test";
import { test, expect, expectNotBroken, settle } from "./guard";

// What run.sh seeded: project name -> the outcome its one run ended with.
const seeded: { runs: Record<string, string>; never_run: string } = JSON.parse(
  readFileSync(join(__dirname, "..", "report", "seeded.json"), "utf8"),
);
const title = (id: string) =>
  id.split("-").map((w) => w[0].toUpperCase() + w.slice(1)).join(" ");
const label = (status: string) => status[0].toUpperCase() + status.slice(1);

const ROUTES: { path: string; shows: RegExp }[] = [
  { path: "home", shows: /Welcome to PegasusAI Studio/ },
  { path: "workflows", shows: /in this workspace/ },
  { path: "data", shows: /My data/ },
  { path: "marketplace", shows: /Ready-made Pegasus workflows/ },
  { path: "provisioning", shows: /How much computing power/ },
  { path: "notebooks", shows: /JupyterLab, in the same workspace/ },
  { path: "settings", shows: /Application Settings/ },
];

// A new home opens the guided tour over every page, and its backdrop takes the
// clicks. The first test walks through that on purpose; everything after it
// is a returning user who has turned the tour off.
async function returningUser(request: APIRequestContext) {
  const prefs = await request.get("api/settings/ui");
  expect(prefs.status(), "GET /api/settings/ui").toBe(200);
  const put = await request.put("api/settings/ui", {
    data: { ...(await prefs.json()), tour_on_login: false, welcome_dismissed: true },
  });
  expect(put.status(), "PUT /api/settings/ui").toBe(200);
}

test("a first visit opens the guided tour, and it can be closed", async ({ page }) => {
  await page.goto("home");
  const tour = page.getByRole("dialog").filter({ has: page.locator("#guided-tour-title") });
  await expect(tour).toBeVisible();
  await page.keyboard.press("Escape");
  await expect(tour).toBeHidden();
  await expectNotBroken(page, "home after closing the tour");
});

test.beforeEach(async ({ request }, testInfo) => {
  if (!testInfo.title.startsWith("a first visit")) await returningUser(request);
});

test.describe("every page loads for a user with run history", () => {
  for (const r of ROUTES) {
    test(`/${r.path}`, async ({ page }) => {
      await page.goto(r.path);
      await expect(page.locator("body")).toContainText(r.shows);
      await settle(page);
      await expectNotBroken(page, `/${r.path}`);
    });
  }

  test("the left rail reaches every page without a reload error", async ({ page }) => {
    await page.goto("home");
    for (const name of ["Analyses", "Data", "Examples", "Resources", "Notebooks", "Settings", "Home"]) {
      await page.getByRole("link", { name, exact: true }).first().click();
      await settle(page, 800);
      await expectNotBroken(page, `rail → ${name}`);
    }
  });
});

test.describe("the API agrees with itself about each run", () => {
  // The list, the project and the graph each work a run's status out on their
  // own path. #730 was the list refusing a status the scanner returned; the
  // graph then said "failed" beside a "Removed" badge for the same run.
  test("list, project and graph report the same status", async ({ request }) => {
    const runs = await request.get("api/workflows");
    expect(runs.status(), "GET /api/workflows").toBe(200);
    const projects = await request.get("api/workflows/projects");
    expect(projects.status(), "GET /api/workflows/projects").toBe(200);

    const byDir = new Map<string, any>(
      (await runs.json()).workflows.map((w: any) => [w.run_dir, w]),
    );
    const listed = new Map<string, any>(
      (await projects.json()).projects.map((p: any) => [p.project_id, p]),
    );

    for (const [name, outcome] of Object.entries(seeded.runs)) {
      const project = listed.get(name);
      expect(project, `project ${name} is listed`).toBeTruthy();
      expect.soft(project.status, `${name}: project status`).toBe(outcome);
      expect(project.runs, `${name}: has its run`).toHaveLength(1);
      const run = project.runs[0];
      expect.soft(run.status, `${name}: status in the project's run list`).toBe(outcome);
      expect.soft(byDir.get(run.run_dir)?.status, `${name}: status in the run list`).toBe(outcome);

      const detail = await request.get(`api/workflows/${run.run_id}`);
      expect.soft(detail.status(), `${name}: GET run detail`).toBe(200);
      if (detail.ok())
        expect.soft((await detail.json()).status, `${name}: run detail status`).toBe(outcome);

      const graph = await request.get(`api/workflows/${run.run_id}/graph.json`);
      expect.soft(graph.status(), `${name}: GET graph.json`).toBe(200);
      if (graph.ok())
        expect.soft((await graph.json()).workflow_status, `${name}: graph status`).toBe(outcome);
    }
    expect(listed.get(seeded.never_run), "the project with no run is listed").toBeTruthy();
  });

  test("every parameterless GET the API documents answers below 500", async ({ request }) => {
    const spec = await request.get("api/openapi.json").then((r) => (r.ok() ? r.json() : null))
      ?? await request.get("openapi.json").then((r) => (r.ok() ? r.json() : null));
    test.skip(!spec, "this build does not publish its OpenAPI document through nginx");
    const failed: string[] = [];
    for (const [path, ops] of Object.entries<any>(spec.paths)) {
      if (!ops.get || path.includes("{")) continue;
      // Streams never end and downloads are not pages; neither is a list a
      // page renders.
      if (/stream|events|\/ws\/|download|export|opencode|mcp|hub_auth/.test(path)) continue;
      if ((ops.get.parameters ?? []).some((p: any) => p.required)) continue;
      const r = await request.get(path.replace(/^\//, ""), { timeout: 30_000 }).catch((e) => e);
      if (r instanceof Error) failed.push(`${path}: ${r.message.split("\n")[0]}`);
      else if (r.status() >= 500) failed.push(`${path}: ${r.status()}`);
    }
    expect(failed, "GET endpoints that answered 5xx or not at all").toEqual([]);
  });
});

test.describe("Analyses", () => {
  test("lists every project with its outcome", async ({ page }) => {
    await page.goto("workflows");
    await settle(page);
    await expectNotBroken(page, "Analyses");
    for (const [name, outcome] of Object.entries(seeded.runs)) {
      const row = page.getByRole("button", { name: new RegExp(`^${title(name)}\\b`) }).first();
      await expect(row, `${name} is in the list`).toBeVisible();
      await expect(row, `${name} reads ${label(outcome)}`).toContainText(label(outcome));
    }
    await expect(
      page.getByRole("button", { name: new RegExp(`^${title(seeded.never_run)}\\b`) }).first(),
    ).toContainText("Ready to run");
  });

  for (const [name, outcome] of Object.entries(seeded.runs)) {
    test(`${name}: project, graph and run view agree it ${outcome}`, async ({ page }) => {
      await page.goto(`workflows?project=${name}`);
      const main = page.locator("main");
      await expect(main).toContainText(`workflows/${name}`);
      await settle(page);
      await expectNotBroken(page, `project ${name}`);

      // The graph header carries the run's status in its own words.
      await expect(main, "graph header status").toContainText(`run0001(${outcome})`);
      await expect(main, "graph picker status").toContainText(`— ${label(outcome)}`);
      for (const step of ["preprocess", "analyze", "report"])
        await expect(main, `graph shows step ${step}`).toContainText(step);

      // Open the run itself, and every tab it offers.
      await main.getByRole("button", { name: "run0001", exact: true }).first().click();
      await settle(page);
      await expectNotBroken(page, `run view of ${name}`);
      if (outcome === "failed") {
        // The run opens on what went wrong, naming the step and its exit code.
        await expect(main, "failure card").toContainText("This step failed.");
        await expect(main, "failed step is named").toContainText(/proc_analyze/i);
        await expect(main, "exit code is the step's, not a signal").toContainText(/exit 1(?!\d)/i);
      }
      const tabs = main.getByRole("tab");
      const n = await tabs.count();
      for (let i = 0; i < n; i++) {
        const tab = tabs.nth(i);
        const tabName = (await tab.innerText()).trim().split("\n")[0];
        await tab.click();
        await settle(page, 800);
        await expectNotBroken(page, `run view of ${name}, tab “${tabName}”`);
      }
    });
  }
});

test.describe("the rest of the shell", () => {
  test("the command palette finds a seeded analysis", async ({ page }) => {
    await page.goto("home");
    await settle(page, 500);
    await page.getByText("Search analyses, examples…").first().click();
    await page.keyboard.type("walk rem");
    await expect(page.getByText("Walk Removed").first()).toBeVisible();
    await expectNotBroken(page, "command palette");
  });

  test("every Settings section opens", async ({ page }) => {
    await page.goto("settings");
    await settle(page, 500);
    for (const name of ["Pegasus Options", "Chat", "Feedback & privacy", "LLM Providers", "Tools", "Notifications"]) {
      await page.locator("main").getByRole("button", { name, exact: true }).first().click();
      await settle(page, 800);
      await expectNotBroken(page, `Settings → ${name}`);
    }
  });

  test("every Resources section opens", async ({ page }) => {
    await page.goto("provisioning");
    await settle(page, 500);
    for (const name of ["OSPool", "Bring Your Own Compute", "Overview"]) {
      await page.locator("main").getByRole("button", { name, exact: true }).first().click();
      await settle(page, 800);
      await expectNotBroken(page, `Resources → ${name}`);
    }
  });

  test("the terminal opens and runs a command", async ({ page }) => {
    await page.goto("home");
    await settle(page, 500);
    await page.getByRole("button", { name: "Terminal" }).first().click();
    await page.getByRole("button", { name: "+ New" }).click();
    await page.getByRole("button", { name: "Bash", exact: true }).click();
    const term = page.locator(".xterm").first();
    await expect(term).toBeVisible();
    await page.waitForTimeout(2500);
    await term.click();
    await page.keyboard.type("echo walk-$((40+2))\n");
    await expect(page.locator(".xterm-rows").first()).toContainText("walk-42");
  });

  test("the chat panel opens", async ({ page }) => {
    await page.goto("home");
    await settle(page, 500);
    await page.getByRole("button", { name: "Chat" }).last().click();
    await expect(page.getByRole("textbox").last()).toBeVisible();
    await settle(page);
    await expectNotBroken(page, "chat panel");
  });

  test("JupyterLab loads inside Notebooks", async ({ page }) => {
    await page.goto("notebooks");
    const lab = page.frameLocator("iframe").first();
    await expect(lab.locator("#jp-main-dock-panel, #main").first()).toBeVisible({
      timeout: 90_000,
    });
  });
});
