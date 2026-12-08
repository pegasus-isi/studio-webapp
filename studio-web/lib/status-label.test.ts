import { describe, expect, it } from "vitest";

import { statusLabel } from "./vocabulary";

describe("statusLabel (#724: every status badge renders it)", () => {
  it("says what a Pegasus/HTCondor status means", () => {
    expect(statusLabel("held")).toBe("Stuck");
    expect(statusLabel("planned")).toBe("Ready to run");
    expect(statusLabel("generated")).toBe("Ready to run");
    expect(statusLabel("planning")).toBe("Preparing");
    expect(statusLabel("unfinished")).toBe("Did not finish");
  });

  it("capitalises a status that is already plain, and any it does not know", () => {
    expect(statusLabel("running")).toBe("Running");
    expect(statusLabel("failed")).toBe("Failed");
    expect(statusLabel("draft")).toBe("Draft");
    expect(statusLabel("")).toBe("Unknown");
  });
});
