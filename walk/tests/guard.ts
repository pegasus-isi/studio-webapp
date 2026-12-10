import { test as base, expect, type Page } from "@playwright/test";

// What "something is wrong" looks like on any page, whatever the page is for.
// #730 was visible three ways at once (a 500, a console error, a red banner)
// and no test looked at any of them, because every test asked a narrower
// question. The guard asks these of every step of the walk.

/** Text a user reads as "this is broken". Keep it to wording Studio itself
 * uses for a failed load, not words that appear in healthy pages: "failed" is
 * a run status, and "Something went wrong" is the heading of a failed run's
 * own card. */
const BROKEN_TEXT =
  /Failed to load|Internal Server Error|Application error|Unhandled Runtime Error|Bad Gateway|is not valid JSON/i;

/** Requests whose failure is the environment's, not Studio's. The walk's
 * container has no HTCondor token, so nothing about the queue can be asserted
 * here; the FABRIC tier covers that. */
const IGNORED_URLS: RegExp[] = [];

export type Finding = { kind: string; detail: string };

export const test = base.extend<{ findings: Finding[] }>({
  findings: [
    async ({ page }, use, testInfo) => {
      const hard: Finding[] = [];
      const soft: Finding[] = [];
      const origin = new URL(testInfo.project.use.baseURL!).origin;

      page.on("response", (r) => {
        const url = r.url();
        if (!url.startsWith(origin) || IGNORED_URLS.some((p) => p.test(url))) return;
        const line = `${r.status()} ${r.request().method()} ${url.slice(origin.length)}`;
        if (r.status() >= 500) hard.push({ kind: "server error", detail: line });
        else if (r.status() >= 400) soft.push({ kind: "client error", detail: line });
      });
      page.on("pageerror", (e) =>
        hard.push({ kind: "uncaught exception", detail: String(e).slice(0, 400) }),
      );
      page.on("console", (m) => {
        if (m.type() === "error")
          soft.push({ kind: "console error", detail: m.text().slice(0, 300) });
      });

      await use(hard);

      const uniq = (xs: Finding[]) => [
        ...new Map(xs.map((f) => [`${f.kind}: ${f.detail}`, f])).values(),
      ];
      // Soft findings do not fail the walk, but they are the first thing to
      // read the morning after: a 404 on an endpoint the page polls is a bug
      // that has not shown itself yet.
      for (const f of uniq(soft))
        testInfo.annotations.push({ type: f.kind, description: f.detail });
      for (const f of uniq(hard))
        testInfo.annotations.push({ type: f.kind, description: f.detail });
      expect(
        uniq(hard).map((f) => `${f.kind}: ${f.detail}`),
        "requests that failed on the server, or exceptions the page threw",
      ).toEqual([]);
    },
    { auto: true },
  ],
});

/** The page shows no "this is broken" wording. Call after the page settles. */
export async function expectNotBroken(page: Page, where: string) {
  const text = await page.locator("body").innerText();
  const hit = text.match(BROKEN_TEXT);
  expect(hit?.[0] ?? null, `${where} shows an error to the user: “${hit?.[0]}”`).toBeNull();
}

/** Wait until the page has stopped fetching, without failing on pages that
 * never do (the run view polls, the terminal holds a socket). */
export async function settle(page: Page, ms = 1500) {
  await page.waitForLoadState("networkidle", { timeout: 8000 }).catch(() => {});
  await page.waitForTimeout(ms);
}

export { expect };
