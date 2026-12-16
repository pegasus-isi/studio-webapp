/**
 * Which runs list on their own ("Other Runs") rather than under a project.
 *
 * The page polls the run list and the project list separately, every 5 s
 * each. A run that has just been planned shows up in whichever answers first;
 * when that was the run list, the run was in no project yet, so it listed
 * under "Other Runs" for up to one poll and then vanished into its project.
 * The same happened when the two scans read a braindump.yml mid-write and one
 * fell back to the directory name for the run id instead of `wf_uuid`.
 *
 * So a run is a project's if its id is one the project lists *or* its
 * directory sits inside the project's directory. Where a run lives does not
 * change between polls, so it never flickers between the two sections.
 */

interface RunLike {
  run_id: string;
  run_dir: string;
}

interface ProjectLike {
  project_dir: string;
  runs: { run_id: string }[];
}

function withSep(dir: string): string {
  return dir.endsWith("/") ? dir : dir + "/";
}

export function standaloneRuns<R extends RunLike>(
  runs: R[],
  projects: ProjectLike[]
): R[] {
  const ids = new Set(projects.flatMap((p) => p.runs.map((r) => r.run_id)));
  const dirs = projects.map((p) => withSep(p.project_dir)).filter((d) => d !== "/");
  return runs.filter(
    (r) => !ids.has(r.run_id) && !dirs.some((d) => r.run_dir.startsWith(d))
  );
}
