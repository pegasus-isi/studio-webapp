"use client";

/**
 * Where extra compute comes from, on the hosted deployment (#532, #544).
 *
 * Studio's own pool is always there, so it is not a choice here: it used to
 * be a card beside the others, which read as something to pick, and
 * picking it did nothing but hide the annex how-to. Its live numbers are
 * under Overview. What is offered is what a user can add, as two tabs
 * rather than three large cards:
 *
 * - "Your cluster": a cluster they already have an account on (a campus
 *   cluster, an ACCESS allocation). Nothing to provision; they lease nodes
 *   from its scheduler as an HTCondor annex and the nodes join the access
 *   point. The tab is the annex's status and setup checklist.
 * - "Cloud & testbeds" (FABRIC, Chameleon, Jetstream2, ...): a VM the user
 *   created in their own allocation joins the same annex, from a VM version
 *   of the same setup file (#704). Studio creating the VM itself is a later
 *   step; this is the join it will reuse.
 *
 * Tabs select what is shown, never what runs: the access point routes every
 * job to the pool or the user's annex on its own. The `resource_source`
 * UI preference that the old picker wrote is no longer read here.
 */

import { useState } from "react";
import { Cloud, Server } from "lucide-react";
import type { AnnexStatus } from "@/lib/api/client";
import { AnnexPanel } from "@/components/resources/annex-panel";
import { VmJoinPanel } from "@/components/resources/vm-join-panel";
import { cn } from "@/lib/utils";

type Tab = "cluster" | "cloud";

export function SourceTabs({ annex }: { annex?: AnnexStatus }) {
  const [tab, setTab] = useState<Tab>("cluster");
  const live = !!annex?.available && (!!annex.established || (annex.requests?.pending ?? 0) > 0);

  const tabs: { id: Tab; label: string; icon: typeof Cloud; badge?: React.ReactNode }[] = [
    {
      id: "cluster",
      label: "Your cluster",
      icon: Cloud,
      badge: live ? <span aria-hidden="true" className="h-1.5 w-1.5 rounded-full bg-emerald-500" /> : undefined,
    },
    {
      id: "cloud",
      label: "Cloud & testbeds",
      icon: Server,
    },
  ];

  return (
    <section>
      <h2 className="text-sm font-semibold text-fg">Bring Your Own Compute</h2>
      <p className="mt-0.5 text-xs text-fgmuted">
        Studio&apos;s compute resources are always available; their capacity is under
        Overview. When you need more, or hardware Studio doesn&apos;t have, bring your own.
      </p>

      <div role="tablist" aria-label="Where your own compute comes from" className="mt-3 flex gap-1 border-b border-line">
        {tabs.map((t) => {
          const Icon = t.icon;
          const selected = t.id === tab;
          return (
            <button
              key={t.id}
              type="button"
              role="tab"
              aria-selected={selected}
              onClick={() => setTab(t.id)}
              className={cn(
                "-mb-px flex items-center gap-2 border-b-2 px-3 py-2 text-sm transition-colors",
                selected
                  ? "border-pegasus-600 font-medium text-pegasus-700 dark:border-pegasus-300 dark:text-pegasus-300"
                  : "border-transparent text-fgmuted hover:text-fg"
              )}
            >
              <Icon size={15} aria-hidden="true" className="shrink-0" />
              {t.label}
              {t.badge}
            </button>
          );
        })}
      </div>

      <div role="tabpanel" className="pt-4">
        {tab === "cluster" ? (
          <>
            <p className="mb-4 text-sm text-fgmuted">
              Lease nodes from a campus cluster or an ACCESS allocation you already
              have. They join Studio and run only your work; when they leave,
              Studio&apos;s own pool carries on. HTCondor calls these leased nodes an
              annex, which is the word you will see in its commands below.
            </p>
            {annex ? (
              <AnnexPanel annex={annex} />
            ) : (
              <p className="text-sm text-fgmuted">The status of your own nodes is not available.</p>
            )}
          </>
        ) : (
          <>
            <p className="mb-4 text-sm text-fgmuted">
              Join a VM you created on Jetstream2, Chameleon, FABRIC or a cloud. It runs only
              your work, the same way as nodes from a cluster, and stays until you delete it.
            </p>
            {annex ? (
              <VmJoinPanel annex={annex} />
            ) : (
              <p className="text-sm text-fgmuted">The status of your own nodes is not available.</p>
            )}
          </>
        )}
      </div>
    </section>
  );
}
