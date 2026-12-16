import { describe, expect, it } from "vitest";
import { standaloneRuns } from "./standalone-runs";

const project = {
  project_dir: "/home/u/workflows/orca",
  runs: [{ run_id: "uuid-1" }],
};

describe("standaloneRuns", () => {
  it("keeps a run that belongs to no project", () => {
    const run = { run_id: "uuid-9", run_dir: "/home/u/elsewhere/run0001" };
    expect(standaloneRuns([run], [project])).toEqual([run]);
  });

  it("drops a run the project lists", () => {
    const run = { run_id: "uuid-1", run_dir: "/home/u/workflows/orca/submit/run0001" };
    expect(standaloneRuns([run], [project])).toEqual([]);
  });

  it("drops a new run the project list has not picked up yet", () => {
    // The run list answered first: the run is not in project.runs yet, but it
    // lives in the project's directory, so it must not flash as "Other Runs".
    const run = { run_id: "uuid-2", run_dir: "/home/u/workflows/orca/submit/u/pegasus/x/run0002" };
    expect(standaloneRuns([run], [project])).toEqual([]);
  });

  it("drops a run whose id differs between the two scans", () => {
    // One scan read braindump.yml mid-write and fell back to the dir name.
    const run = { run_id: "run0002", run_dir: "/home/u/workflows/orca/submit/run0002" };
    expect(standaloneRuns([run], [project])).toEqual([]);
  });

  it("does not match a sibling directory that shares a prefix", () => {
    const run = { run_id: "uuid-3", run_dir: "/home/u/workflows/orca-old/submit/run0001" };
    expect(standaloneRuns([run], [project])).toEqual([run]);
  });
});
