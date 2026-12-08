"use client";

/**
 * The nodes behind the annex card's totals (#713): one row per node, on both
 * Bring Your Own Compute tabs, since a cluster's nodes and joined VMs share
 * one annex.
 *
 * The totals said "3 nodes, 8 processors" and nothing about which machines
 * those were. With VMs from several providers in one annex, the questions
 * are which is which and why one of them is taking no work. The usual
 * reason is size: a step asks for 5 GB of disk (and often 2 to 4 GB of
 * memory), and a node that cannot hold it never gets one, with nothing
 * saying so. The notes under a row say that, the same thresholds vm-join.sh
 * warns at.
 */

import type { AnnexNode } from "@/lib/api/client";
import { formatDuration } from "@/lib/utils";

/** What one of Studio's workflow steps asks for (`request_disk`). */
const STEP_DISK_MB = 5 * 1024;

/** OpenStack (Jetstream2, FABRIC) prefixes the VM's UUID to its hostname. */
function shortName(name: string): string {
  return name.replace(/^[0-9a-f]{8}-[0-9a-f]{4}-[0-9a-f]{4}-[0-9a-f]{4}-[0-9a-f]{12}-/i, "");
}

function gb(mb: number): string {
  if (mb <= 0) return "0 GB";
  const g = mb / 1024;
  return `${g < 10 ? g.toFixed(1) : Math.round(g)} GB`;
}

function notes(n: AnnexNode): { text: string; warn: boolean }[] {
  const out: { text: string; warn: boolean }[] = [];
  if (n.disk_mb < STEP_DISK_MB) {
    out.push({ text: "No step fits: steps ask for 5 GB of disk.", warn: true });
  } else if (n.disk_mb < 2 * STEP_DISK_MB) {
    out.push({ text: "Room for one step at a time (5 GB of disk each).", warn: false });
  }
  if (!n.apptainer) {
    out.push({ text: "No Apptainer: steps that use a container fail here.", warn: true });
  }
  if (n.untracked) {
    out.push({ text: "From a setup file whose request was closed: it may not run your steps.", warn: true });
  }
  return out;
}

export function AnnexNodes({ nodes }: { nodes?: AnnexNode[] }) {
  if (!nodes || nodes.length === 0) return null;
  const now = Date.now() / 1000;
  return (
    <div className="mt-3 overflow-x-auto">
      <table className="w-full min-w-[36rem] text-xs">
        <thead>
          <tr className="border-b border-line text-left font-medium text-fgmuted">
            <th className="pb-1 pr-3 font-medium">Node</th>
            <th className="pb-1 pr-3 font-medium">System</th>
            <th className="pb-1 pr-3 text-right font-medium">Processors busy</th>
            <th className="pb-1 pr-3 text-right font-medium">Memory in use</th>
            <th className="pb-1 pr-3 text-right font-medium">Disk free</th>
            <th className="pb-1 pr-3 text-right font-medium">Steps</th>
            <th className="pb-1 text-right font-medium">Up for</th>
          </tr>
        </thead>
        <tbody>
          {nodes.map((n) => {
            const ns = notes(n);
            return (
              <tr key={n.name} className="border-b border-line/60 align-top last:border-0">
                <td className="py-1.5 pr-3">
                  <div className="font-medium text-fg" title={n.name}>
                    {shortName(n.name)}
                  </div>
                  {n.address && <div className="text-fgsubtle">{n.address}</div>}
                  {ns.map((x) => (
                    <div
                      key={x.text}
                      className={x.warn ? "text-amber-700 dark:text-amber-400" : "text-fgsubtle"}
                    >
                      {x.text}
                    </div>
                  ))}
                </td>
                <td className="py-1.5 pr-3 text-fgmuted">
                  {[n.os, n.arch?.toLowerCase()].filter(Boolean).join(" · ") || "—"}
                </td>
                <td className="py-1.5 pr-3 text-right tabular-nums text-fg">
                  {n.busy_cpus} / {n.cpus}
                  {n.gpus > 0 && (
                    <div className="text-fgmuted">
                      GPUs {n.busy_gpus} / {n.gpus}
                    </div>
                  )}
                </td>
                <td className="py-1.5 pr-3 text-right tabular-nums text-fg">
                  {gb(n.busy_memory_mb)} / {gb(n.memory_mb)}
                </td>
                <td className="py-1.5 pr-3 text-right tabular-nums text-fg">
                  {gb(n.free_disk_mb)} / {gb(n.disk_mb)}
                </td>
                <td className="py-1.5 pr-3 text-right tabular-nums text-fg">{n.steps}</td>
                <td className="py-1.5 text-right tabular-nums text-fgmuted">
                  {n.started_at ? formatDuration(Math.max(0, now - n.started_at)) : "—"}
                </td>
              </tr>
            );
          })}
        </tbody>
      </table>
    </div>
  );
}
