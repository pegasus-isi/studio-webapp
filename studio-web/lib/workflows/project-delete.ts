/**
 * Words for a project delete in progress (#740). Deleting a project with a
 * dozen runs takes seconds to tens of seconds; a bare "Working…" for that long
 * reads as a hang, which is how the issue was reported.
 */

export interface ProjectDeleteProgress {
  project_id: string;
  status: "running" | "deleted" | "error" | string;
  phase: "starting" | "stopping" | "removing" | "done" | string;
  done: number;
  total: number;
  output?: string;
}

export function projectDeleteLabel(p: ProjectDeleteProgress | null | undefined): string {
  if (!p || p.status !== "running") return "Deleting…";
  if (p.phase === "stopping") return "Stopping runs…";
  if (p.phase === "removing" && p.total > 0) {
    return `Removing runs ${Math.min(p.done, p.total)} of ${p.total}…`;
  }
  return "Deleting…";
}

/** The number of runs a delete will remove: every run directory on disk,
 *  which can be more than the list groups under the project. */
export function runsToDelete(project: { runs: unknown[]; runs_on_disk?: number }): number {
  return Math.max(project.runs_on_disk ?? 0, project.runs.length);
}
