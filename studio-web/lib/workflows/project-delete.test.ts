import { describe, expect, it } from "vitest";
import { projectDeleteLabel, runsToDelete } from "./project-delete";

const base = { project_id: "p", status: "running", done: 0, total: 0 };

describe("projectDeleteLabel (#740)", () => {
  it("says something before the first poll answers", () => {
    expect(projectDeleteLabel(null)).toBe("Deleting…");
  });
  it("names the stop phase", () => {
    expect(projectDeleteLabel({ ...base, phase: "stopping", total: 11 })).toBe("Stopping runs…");
  });
  it("counts runs as they go", () => {
    expect(projectDeleteLabel({ ...base, phase: "removing", done: 3, total: 11 })).toBe(
      "Removing runs 3 of 11…"
    );
  });
  it("does not count a project with no runs", () => {
    expect(projectDeleteLabel({ ...base, phase: "removing" })).toBe("Deleting…");
  });
});

describe("runsToDelete (#740)", () => {
  it("counts runs on disk that the list did not group", () => {
    expect(runsToDelete({ runs: [1], runs_on_disk: 11 })).toBe(11);
  });
  it("falls back to the listed runs from an older backend", () => {
    expect(runsToDelete({ runs: [1, 2] })).toBe(2);
  });
});
