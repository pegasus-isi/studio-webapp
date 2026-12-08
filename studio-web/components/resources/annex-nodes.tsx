"use client";

/**
 * The nodes behind the annex card's totals (#713): one line per node, on
 * both Bring Your Own Compute tabs, since a cluster's nodes and joined VMs
 * share one annex.
 *
 * The totals said "3 nodes, 8 processors" and nothing about which machines
 * those were. With VMs from several providers in one annex, the questions
 * are which is which and why one of them is taking no work. The usual
 * reason is size: a step asks for 5 GB of disk (and often 2 to 4 GB of
 * memory), and a node that cannot hold it never gets one, with nothing
 * saying so. The notes under a node say that, at the thresholds
 * vm-join.sh warns at, and what to do about it.
 *
 * A first version was a seven-column table, and it read as cryptic:
 * "0 / 2", "0 GB / 7.5 GB" and "7.5 GB / 7.5 GB" meant busy, used and
 * *free* of the total; names carried OpenStack's ".novalocal"; and the OS
 * said "Rocky9" for an AlmaLinux VM, because HTCondor names every EL9 that
 * way. So each node is now one sentence of sizes, with what it is doing in
 * words, and the exact name, address and system are shown when it is
 * expanded (a title tooltip reaches no keyboard or touch user). Each node is
 * a <details>, collapsed by default, so three nodes stay three lines (#717);
 * a node with a warning says so while collapsed.
 */

import type { AnnexNode } from "@/lib/api/client";
import { AlertTriangle, ChevronRight } from "lucide-react";
import { formatDuration } from "@/lib/utils";

/** What one of Studio's workflow steps asks for (`request_disk`). */
const STEP_DISK_MB = 5 * 1024;

/** The name the user gave the machine: OpenStack (Jetstream2, FABRIC)
 *  prefixes the VM's UUID to its hostname and appends ".novalocal", and a
 *  cluster node's first label ("exp-1-19") is how its site names it. */
function shortName(name: string): string {
  const bare = name.replace(/^[0-9a-f]{8}-[0-9a-f]{4}-[0-9a-f]{4}-[0-9a-f]{4}-[0-9a-f]{12}-/i, "");
  return bare.split(".")[0] || name;
}

export function gb(mb: number): string {
  if (mb <= 0) return "0 GB";
  const g = mb / 1024;
  return `${g < 10 ? g.toFixed(1) : Math.round(g)} GB`;
}

function plural(n: number, one: string, many = `${one}s`): string {
  return `${n} ${n === 1 ? one : many}`;
}

function doing(n: AnnexNode): string {
  if (n.steps <= 0) return "Idle";
  return `Running ${plural(n.steps, "step")}`;
}

/** How big the node is, for the collapsed line. */
function size(n: AnnexNode): string {
  const parts = [plural(n.cpus, "processor")];
  if (n.gpus > 0) parts.push(plural(n.gpus, "GPU"));
  parts.push(`${gb(n.memory_mb)} memory`, `${gb(n.disk_mb)} disk`);
  return parts.join(", ");
}

/** What its running steps hold, when it has any: all "in use", the same
 *  sense as the card's figures (#719: they mixed busy, used and free). */
function inUse(n: AnnexNode): string | null {
  if (n.steps <= 0) return null;
  const parts = [`${n.busy_cpus} of ${n.cpus} processors`];
  if (n.gpus > 0) parts.push(`${n.busy_gpus} of ${n.gpus} GPUs`);
  parts.push(
    `${gb(n.busy_memory_mb)} of ${gb(n.memory_mb)} memory`,
    `${gb(Math.max(0, n.disk_mb - n.free_disk_mb))} of ${gb(n.disk_mb)} disk`
  );
  return `In use now: ${parts.join(", ")}.`;
}

function notes(n: AnnexNode): { text: string; warn: boolean }[] {
  const out: { text: string; warn: boolean }[] = [];
  if (n.disk_mb < STEP_DISK_MB) {
    out.push({
      text: "Takes no steps: each step needs 5 GB of disk. Use a machine with a larger disk.",
      warn: true,
    });
  } else if (n.disk_mb < 2 * STEP_DISK_MB) {
    out.push({
      text: "Runs one step at a time: each step needs 5 GB of disk. A larger disk runs more at once.",
      warn: false,
    });
  }
  if (!n.apptainer) {
    out.push({
      text: "Steps that run in a container will fail here: Apptainer isn't available on this machine.",
      warn: true,
    });
  }
  if (n.untracked) {
    out.push({
      text:
        "May not take your steps: it joined with a setup file whose request was closed. " +
        "Use a new setup file for your next nodes.",
      warn: true,
    });
  }
  return out;
}

/** The exact identity, for matching a node to the provider's dashboard. */
function details(n: AnnexNode): [string, string][] {
  const system = [n.os, n.arch?.toLowerCase()].filter(Boolean).join(", ");
  return [
    ["Host name", n.name],
    ...(n.address ? ([["Address", n.address]] as [string, string][]) : []),
    // As HTCondor reports it: every EL9 (AlmaLinux too) reads "Rocky9".
    ...(system ? ([["System", system]] as [string, string][]) : []),
  ];
}

export function AnnexNodes({ nodes }: { nodes?: AnnexNode[] }) {
  if (!nodes || nodes.length === 0) return null;
  const now = Date.now() / 1000;
  return (
    <ul className="mt-3 divide-y divide-line/60 border-t border-line text-xs">
      {nodes.map((n) => {
        const up = n.started_at ? formatDuration(Math.max(0, now - n.started_at)) : null;
        const ns = notes(n);
        const warnings = ns.filter((x) => x.warn).length;
        return (
          <li key={n.name}>
            {/* Collapsed by default: one line per node says which it is and
                what it is doing; sizes, notes and the exact identity are a
                click (or Enter) away. A warning still shows when collapsed. */}
            <details className="group">
              <summary className="flex cursor-pointer list-none items-center gap-2 py-2 hover:text-fg [&::-webkit-details-marker]:hidden">
                <ChevronRight
                  size={14}
                  aria-hidden="true"
                  className="shrink-0 text-fgsubtle transition-transform group-open:rotate-90"
                />
                <span className="w-24 shrink-0 truncate font-medium text-fg">{shortName(n.name)}</span>
                <span className="min-w-0 truncate text-fgmuted">
                  <span className={n.steps > 0 ? "font-medium text-fg" : undefined}>{doing(n)}</span>
                  {" · "}
                  {size(n)}
                  {up && ` · up ${up}`}
                </span>
                {warnings > 0 && (
                  <span className="ml-auto flex shrink-0 items-center gap-1 text-amber-700 dark:text-amber-400">
                    <AlertTriangle size={13} aria-hidden="true" />
                    {warnings === 1 ? "1 warning" : `${warnings} warnings`}
                  </span>
                )}
              </summary>
              <div className="pb-2 pl-[22px]">
                {inUse(n) && <p className="text-fgmuted">{inUse(n)}</p>}
                {ns.map((x) => (
                  <p
                    key={x.text}
                    className={x.warn ? "mt-0.5 text-amber-700 dark:text-amber-400" : "mt-0.5 text-fgsubtle"}
                  >
                    {x.text}
                  </p>
                ))}
                <dl className="mt-1.5 grid grid-cols-[auto_1fr] gap-x-3 gap-y-0.5 text-fgmuted">
                  {details(n).map(([k, v]) => (
                    <div key={k} className="contents">
                      <dt className="text-fgsubtle">{k}</dt>
                      <dd className="break-all font-mono">{v}</dd>
                    </div>
                  ))}
                </dl>
              </div>
            </details>
          </li>
        );
      })}
    </ul>
  );
}
