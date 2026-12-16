"use client";

/**
 * "Python environment": which Jupyter kernel runs the project's workflow
 * script (Generate, Run and the form's own parameter discovery).
 *
 * The choice lives in the project's `.studio-kernel` file, which JupyterLab
 * hides, so without this the only sign that a workflow could use a studio-env
 * environment was a line in the run log. "Default" removes the file and
 * follows JupyterLab's default kernel, which is not the same as picking
 * Python 3: a project set to Python 3 stays there in a class pod.
 */

import { useProjectKernel, useSetProjectKernel } from "@/lib/hooks/use-workflows";

const DEFAULT = "__default__";

export function KernelPicker({
  projectId,
  disabled = false,
}: {
  projectId: string;
  disabled?: boolean;
}) {
  const { data, isLoading } = useProjectKernel(projectId);
  const setKernel = useSetProjectKernel();

  if (isLoading || !data) return null;

  const selected = data.kernel ?? DEFAULT;
  // A choice that is no longer installed stays visible as the selection, so
  // the user sees what is wrong rather than a silently different value.
  const options = [...data.kernels];
  if (data.kernel && !options.some((k) => k.name === data.kernel)) {
    options.push({ name: data.kernel, display_name: `${data.kernel} (not installed)` });
  }
  const error = setKernel.error instanceof Error ? setKernel.error.message : data.error;

  return (
    <fieldset className="mt-5">
      <legend className="text-xs font-medium uppercase tracking-wide text-fgsubtle">
        Python environment
      </legend>
      <div className="mt-2 flex flex-wrap items-center gap-2">
        <select
          aria-label="Python environment for the workflow script"
          value={selected}
          disabled={disabled || setKernel.isPending}
          onChange={(e) =>
            setKernel.mutate({
              projectId,
              kernel: e.target.value === DEFAULT ? null : e.target.value,
            })
          }
          className="rounded-md border border-line px-2 py-1 text-sm"
        >
          <option value={DEFAULT}>
            Default ({data.default.display_name})
          </option>
          {options.map((k) => (
            <option key={k.name} value={k.name}>
              {k.display_name}
            </option>
          ))}
        </select>
        {setKernel.isPending && <span className="text-xs text-fgmuted">Saving…</span>}
      </div>
      <p className="mt-1 text-xs text-fgmuted">
        The kernel your workflow script runs on, the same one a notebook would
        use. Make a new one in a terminal with <code>studio-env create</code>.
        The workflow&apos;s steps still run in its software environment.
      </p>
      {error && (
        <p className="mt-1 text-xs text-red-600 dark:text-rose-400">{error}</p>
      )}
    </fieldset>
  );
}
