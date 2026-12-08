"use client";

/**
 * Join a VM the user created to their annex (#704): the "Cloud & testbeds"
 * tab of Bring Your Own Compute.
 *
 * It is the same annex as "Your cluster", reached a different way. The
 * setup file `htcondor annex create` makes is written for a Slurm job, but
 * its hpc.slurm starts the node directly when there is no Slurm, so a VM can
 * run it. The VM version of the file adds vm-join.sh, which installs it as a
 * systemd service and fixes what a VM needs that a batch job does not (an
 * idle node exits while the VM keeps billing; HTCondor's Ubuntu tarballs
 * cannot find their own libraries; Pegasus cannot find the node's Apptainer).
 * Each was a failure on a real Jetstream2 or FABRIC VM before it was fixed.
 *
 * Studio does not create the VM (yet): the user makes it in their
 * provider's dashboard and copies the file over, as with a cluster. The
 * nodes then show on the same status card, under "Your cluster", and a
 * summary is repeated here. The steps tick from the same polled status as
 * the cluster checklist.
 */

import { useMutation, useQueryClient } from "@tanstack/react-query";
import { Download } from "lucide-react";
import * as api from "@/lib/api/client";
import type { AnnexStatus } from "@/lib/api/client";
import { Cmd, Step, type StepState } from "@/components/resources/annex-panel";
import { CARD, HINT } from "@/components/resources/status-card";
import { AnnexNodes } from "@/components/resources/annex-nodes";
import { cn, formatDuration } from "@/lib/utils";

export function VmJoinPanel({ annex }: { annex: AnnexStatus }) {
  const qc = useQueryClient();
  const name = annex.name || "$USER";
  const create = useMutation({
    mutationFn: () => api.createAnnexBundle(),
    onSuccess: () => qc.invalidateQueries({ queryKey: ["provisioning"] }),
  });
  const bundle = annex.bundle ?? create.data?.bundle ?? null;
  const queued = annex.jobs?.total ?? 0;
  // `htcondor annex create` refuses to run with nothing queued for the annex
  // (#537): the same rule, and the same wording, as the cluster checklist.
  const needsJobs = annex.available && annex.requires_jobs !== false && queued === 0;
  const stale = !!bundle && annex.available && bundle.request_open === false;
  const vmFile = bundle ? bundle.filename.replace(/\.tar$/, "-vm.tar") : `annex-${name}-vm.tar`;
  const joinCmd = [
    `scp ${vmFile} <user>@<vm-address>:`,
    `ssh <user>@<vm-address>`,
    `tar xf ${vmFile} && sudo ./annex-${name}/vm-join.sh`,
  ].join("\n");

  // Studio cannot see the VM until it joins, so step 1 stays current until then.
  const s1: StepState = annex.established ? "done" : "current";
  const s2: StepState = bundle && !stale ? "done" : "current";
  const s3: StepState = annex.established ? "done" : bundle ? "current" : "todo";

  return (
    <section className="space-y-4">
      <div className={cn(CARD, "px-4 py-3 text-sm")}>
        {annex.available && annex.established ? (
          <p className="text-fg">
            <span aria-hidden="true" className="mr-2 inline-block h-2 w-2 rounded-full bg-emerald-500" />
            {annex.nodes} of your own node{annex.nodes === 1 ? " is" : "s are"} connected
            ({annex.busy_cpus ?? 0} of {annex.total_cpus ?? 0} processors busy). VMs and
            cluster nodes share one status, under <span className="font-medium">Your cluster</span>.
          </p>
        ) : (
          <p className="text-fgmuted">
            None of your own nodes are connected. A VM you join appears here and under{" "}
            <span className="font-medium text-fg">Your cluster</span>.
          </p>
        )}
        {annex.available && <AnnexNodes nodes={annex.node_list} />}
      </div>

      <div className={cn(CARD, "px-4 py-4")}>
        <ol>
          <Step n={1} state={s1} title="Create a VM in your allocation">
            <p>
              Any Linux VM with systemd that can reach the internet: Jetstream2 (Exosphere or
              Horizon), Chameleon, FABRIC, or a commercial cloud. It connects out to Studio, so it
              needs no open ports.
            </p>
            <ul className="mt-1.5 list-disc space-y-0.5 pl-5">
              <li>
                Give it room: workflow steps ask for 5 GB of disk each and often 2 to 4 GB of
                memory, and a step that does not fit waits without saying why. Jetstream2&apos;s
                featured Ubuntu image leaves under 5 GB free on a 20 GB root disk, so choose a
                bigger root disk or flavor.
              </li>
              <li>
                Tested on Ubuntu 24.04 (Jetstream2) and AlmaLinux 9 (FABRIC). Nothing needs to be
                installed first. On FABRIC, use a site with
                IPv4 or add FABNetv4Ext: Studio&apos;s access point has no IPv6 address.
              </li>
            </ul>
          </Step>

          <Step n={2} state={s2} title="Download the VM setup file">
            <p>
              The same setup file as for a cluster, plus <code className="font-mono">vm-join.sh</code>.
              It holds a key that lets nodes join as you for 90 days, so keep it to yourself.
            </p>
            <div className="mt-2 flex flex-wrap items-center gap-2">
              {(!bundle || stale) && (
                <button
                  type="button"
                  disabled={create.isPending || needsJobs}
                  onClick={() => create.mutate()}
                  className="rounded-md bg-pegasus-600 px-3 py-1.5 text-xs font-semibold text-white hover:bg-pegasus-700 disabled:opacity-50"
                >
                  {create.isPending ? "Creating…" : bundle ? "Make a new one" : "Create setup file"}
                </button>
              )}
              {bundle && (
                <a
                  href={api.annexVmBundleUrl()}
                  download={vmFile}
                  className={cn(
                    "inline-flex items-center gap-1 rounded-md px-3 py-1.5 text-xs font-semibold",
                    stale
                      ? "border border-line text-fg hover:bg-base"
                      : "bg-pegasus-600 text-white hover:bg-pegasus-700"
                  )}
                >
                  <Download size={13} aria-hidden="true" /> Download {vmFile}
                </a>
              )}
              {bundle && (
                <span className="text-xs text-fgsubtle">
                  from the setup file made {formatDuration(Math.max(0, Date.now() / 1000 - bundle.created_at))} ago
                </span>
              )}
            </div>
            {!bundle && needsJobs && (
              <p className="mt-1.5 text-xs text-amber-700 dark:text-amber-400">
                Creating one needs a run in the queue: start a run set to{" "}
                <span className="font-medium">Bring Your Own Compute</span> first. Its steps wait
                for your VM.
              </p>
            )}
            {stale && (
              <p className="mt-1.5 text-xs text-amber-700 dark:text-amber-400">
                This setup file&apos;s request was closed. Make a new one before you join a VM.
              </p>
            )}
            {create.isError && (
              <p className="mt-1 text-xs text-red-600 dark:text-rose-400">
                Couldn&apos;t create it: {(create.error as Error).message}
              </p>
            )}
          </Step>

          <Step n={3} state={s3} title="Copy it to the VM and run one command" last>
            <p>
              Copy it however you like (Exosphere&apos;s upload, <code className="font-mono">scp</code>),
              then on the VM:
            </p>
            <Cmd>{joinCmd}</Cmd>
            <p className={`mt-1 ${HINT}`}>
              It installs HTCondor under <code className="font-mono">/var/lib/studio-annex</code> (and
              the Apptainer that comes with it, for container steps, under{" "}
              <code className="font-mono">/opt/studio-annex</code>) and runs it as the{" "}
              <code className="font-mono">studio-annex</code> service. The node appears
              within a minute or two, rejoins after a reboot, and does not leave when idle. Watch it
              with <code className="font-mono">sudo journalctl -u studio-annex -f</code>.
            </p>
            <p className={`mt-2 ${HINT}`}>
              When you are done, delete or shelve the VM, which also stops its use of your
              allocation, or run{" "}
              <code className="font-mono">sudo systemctl disable --now studio-annex</code> on it to
              keep the VM but leave Studio.
            </p>
          </Step>
        </ol>
      </div>
    </section>
  );
}
