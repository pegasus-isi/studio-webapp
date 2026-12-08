"use client";

/**
 * History — every change to a project's files, who made it, and a way back.
 *
 * The read side of automatic change tracking (routers/history.py). Studio
 * commits each edit under ~/workflows/<project> to a shadow git repo the user
 * never sees, tagged with who made it: you, an AI tool, or nobody Studio can
 * name. Until this page the only way to look at that record was curl or the
 * demo viewer, which meant the feature's point — "what did the assistant just
 * do to my file, and can I undo it" — was invisible from inside Studio.
 *
 * Polls rather than subscribing: the tracker batches edits into commits a
 * second or two after they land, there is no event stream for it, and a 3 s
 * poll of an indexed SQLite query costs nothing.
 */

import { useEffect, useMemo, useState } from "react";
import { useQuery, useQueryClient } from "@tanstack/react-query";
import * as api from "@/lib/api/client";
import type { FileChange } from "@/lib/api/client";
import {
  type ActorKind,
  actorKind,
  actorLabel,
  countByActor,
  diffStat,
  parseDiff,
  pickFileSection,
  sourceLabel,
  versionBeforeDelete,
} from "@/lib/history";
import { ConfirmDialog } from "@/components/ui/confirm-dialog";
import { useActionToast } from "@/lib/hooks/use-action-toast";
import { useNotificationStore } from "@/lib/stores/notification-store";
import { cn } from "@/lib/utils";

const CHIP: Record<ActorKind, string> = {
  user: "bg-pegasus-50 text-pegasus-700 dark:bg-pegasus-400/10 dark:text-pegasus-300",
  ai: "bg-violet-50 text-violet-700 dark:bg-violet-400/10 dark:text-violet-300",
  unknown: "bg-muted text-fgmuted",
};

const BAR: Record<ActorKind, string> = {
  user: "bg-pegasus-500",
  ai: "bg-violet-500",
  unknown: "bg-gray-400 dark:bg-gray-500",
};

const TYPE_CLASS: Record<string, string> = {
  create: "text-emerald-700 dark:text-emerald-400",
  delete: "text-red-700 dark:text-red-400",
  rename: "text-amber-700 dark:text-amber-400",
  modify: "text-fgsubtle",
};

const WHO_FILTERS: [ActorKind | "all", string][] = [
  ["all", "Everyone"],
  ["user", "You"],
  ["ai", "AI"],
  ["unknown", "Unknown"],
];

function formatWhen(ts: string): string {
  const d = new Date(ts);
  const sameDay = d.toDateString() === new Date().toDateString();
  return sameDay
    ? d.toLocaleTimeString([], { hour12: false })
    : `${d.toLocaleDateString([], { month: "short", day: "numeric" })} ${d.toLocaleTimeString([], { hour: "2-digit", minute: "2-digit", hour12: false })}`;
}

function ActorChip({ actor }: { actor: string }) {
  return (
    <span
      className={cn(
        "inline-block whitespace-nowrap rounded-full px-2 py-0.5 text-xs font-medium",
        CHIP[actorKind(actor)]
      )}
    >
      {actorLabel(actor)}
    </span>
  );
}

export default function HistoryPage() {
  const qc = useQueryClient();
  const runAction = useActionToast();
  const pushToast = useNotificationStore((s) => s.pushToast);

  const [picked, setPicked] = useState<string | null>(null);
  const [who, setWho] = useState<ActorKind | "all">("all");
  const [fileFilter, setFileFilter] = useState("");
  const [selectedId, setSelectedId] = useState<number | null>(null);
  const [toRestore, setToRestore] = useState<{
    change: FileChange;
    rev: string;
  } | null>(null);
  const [restoring, setRestoring] = useState(false);

  // ?project=<id>: so a link from a project page (or the demo script) can land
  // on the right history. Read once after mount, as the Settings page does —
  // useSearchParams would need a Suspense boundary for a value that matters
  // only on arrival.
  useEffect(() => {
    const wanted = new URLSearchParams(window.location.search).get("project");
    if (wanted) setPicked(wanted);
  }, []);

  const status = useQuery({
    queryKey: ["history-status"],
    queryFn: api.getHistoryStatus,
    refetchInterval: 10_000,
  });

  const projects = status.data?.projects ?? [];
  const project = picked ?? projects[0] ?? null;

  const changesQuery = useQuery({
    queryKey: ["history-changes", project],
    enabled: !!project && !!status.data?.enabled,
    queryFn: () => api.listFileChanges(project!, { limit: 500 }),
    refetchInterval: 3_000,
  });
  const changes = useMemo(
    () => changesQuery.data?.changes ?? [],
    [changesQuery.data]
  );

  const visible = useMemo(() => {
    const needle = fileFilter.trim().toLowerCase();
    return changes.filter(
      (c) =>
        (who === "all" || actorKind(c.actor) === who) &&
        (!needle ||
          c.path.toLowerCase().includes(needle) ||
          (c.old_path ?? "").toLowerCase().includes(needle))
    );
  }, [changes, who, fileFilter]);

  const selected =
    visible.find((c) => c.id === selectedId) ?? visible[0] ?? null;
  const counts = countByActor(changes);

  const diffQuery = useQuery({
    queryKey: ["history-diff", project, selected?.commit_sha, selected?.path],
    enabled: !!project && !!selected,
    queryFn: async () => {
      const c = selected!;
      // A rename is fetched unfiltered and cut down here: filtering to the new
      // path hides the old one from git's rename detection (see
      // pickFileSection).
      if (c.change_type === "rename") {
        const full = await api.getHistoryDiff(project!, c.commit_sha);
        return { ...full, diff: pickFileSection(full.diff, c.path) };
      }
      return api.getHistoryDiff(project!, c.commit_sha, c.path);
    },
    // A commit never changes, so neither does its diff.
    staleTime: Infinity,
  });
  const diffLines = useMemo(
    () => parseDiff(diffQuery.data?.diff ?? ""),
    [diffQuery.data]
  );
  const stat = diffStat(diffLines);

  const chooseProject = (p: string) => {
    setPicked(p);
    setSelectedId(null);
    window.history.replaceState(null, "", `?project=${encodeURIComponent(p)}`);
  };

  // What "restore" means for the selected row: its own version, or for a
  // delete the version just before it (the delete's commit has no file).
  const restoreRev = selected
    ? selected.change_type === "delete"
      ? versionBeforeDelete(changes, selected)
      : selected.commit_sha
    : null;

  const doRestore = async () => {
    if (!toRestore || !project) return;
    setRestoring(true);
    const res = await runAction("Restore", () =>
      api.restoreFileVersion(project, toRestore.change.path, toRestore.rev)
    );
    setRestoring(false);
    setToRestore(null);
    if (res) {
      pushToast({
        title: `Restored ${res.restored}`,
        body: "The restore is recorded as a new change; nothing was rewritten.",
        severity: "success",
      });
      // The new row appears at the top; follow it so the user sees the result.
      setSelectedId(null);
      qc.invalidateQueries({ queryKey: ["history-changes", project] });
    }
  };

  return (
    <div className="flex h-full flex-col">
      <div className="border-b border-line bg-surface px-6 py-4">
        <div className="flex flex-wrap items-center gap-3">
          <h1 className="text-lg font-semibold text-fg">History</h1>
          {status.data && (
            <span
              className={cn(
                "rounded-full px-2 py-0.5 text-xs font-medium",
                status.data.enabled && status.data.running
                  ? "bg-emerald-50 text-emerald-700 dark:bg-emerald-400/10 dark:text-emerald-300"
                  : "bg-muted text-fgmuted"
              )}
            >
              {status.data.enabled && status.data.running
                ? "Tracking on"
                : status.data.enabled
                  ? "Tracking paused"
                  : "Tracking off"}
            </span>
          )}
          <div className="flex-1" />
          {projects.length > 0 && (
            <label className="flex items-center gap-2 text-sm text-fgmuted">
              Project
              <select
                value={project ?? ""}
                onChange={(e) => chooseProject(e.target.value)}
                className="rounded-md border border-line bg-surface px-2 py-1 text-sm text-fg"
              >
                {/* A ?project= that has no history yet still shows as chosen. */}
                {project && !projects.includes(project) && (
                  <option value={project}>{project}</option>
                )}
                {projects.map((p) => (
                  <option key={p} value={p}>
                    {p}
                  </option>
                ))}
              </select>
            </label>
          )}
        </div>
        <p className="mt-1 text-sm text-fgmuted">
          Every change to your project files, who made it, and the version
          before. Studio records these automatically; you never need to commit.
        </p>
      </div>

      {status.isLoading ? (
        <p className="p-6 text-sm text-fgmuted">Loading…</p>
      ) : status.isError ? (
        <p className="p-6 text-sm text-red-600 dark:text-red-400">
          Could not reach Studio&apos;s history service:{" "}
          {(status.error as Error).message}
        </p>
      ) : !status.data?.enabled ? (
        <EmptyState>
          Change tracking is turned off for this Studio
          (<code className="font-mono">STUDIO_CHANGE_TRACKING=0</code>), so no
          history is being recorded.
        </EmptyState>
      ) : !project ? (
        <EmptyState>
          No history yet. Edit a file in one of your workflows and its changes
          will show up here within a few seconds.
        </EmptyState>
      ) : (
        <>
          {/* Who wrote this project: the question the page exists to answer. */}
          <div className="flex flex-wrap items-center gap-x-6 gap-y-2 px-6 pt-4">
            <div className="flex h-2.5 min-w-[160px] flex-1 overflow-hidden rounded-full bg-muted">
              {(["user", "ai", "unknown"] as const).map((k) => (
                <span
                  key={k}
                  className={cn("transition-all", BAR[k])}
                  style={{ flexGrow: counts[k] }}
                />
              ))}
            </div>
            <span className="text-sm text-fgmuted">
              <b className="text-fg">{counts.user}</b> by you ·{" "}
              <b className="text-fg">{counts.ai}</b> by AI ·{" "}
              <b className="text-fg">{counts.unknown}</b> from outside Studio
            </span>
          </div>

          <div className="flex flex-wrap items-center gap-2 px-6 py-3">
            <div className="flex rounded-md border border-line bg-surface p-0.5">
              {WHO_FILTERS.map(([value, label]) => (
                <button
                  key={value}
                  onClick={() => setWho(value)}
                  aria-pressed={who === value}
                  className={cn(
                    "rounded px-2.5 py-1 text-xs font-medium",
                    who === value
                      ? "bg-pegasus-50 text-pegasus-700 dark:bg-pegasus-400/10 dark:text-pegasus-300"
                      : "text-fgmuted hover:text-fg"
                  )}
                >
                  {label}
                </button>
              ))}
            </div>
            <input
              value={fileFilter}
              onChange={(e) => setFileFilter(e.target.value)}
              placeholder="Filter by file name"
              aria-label="Filter by file name"
              className="w-56 rounded-md border border-line bg-surface px-2.5 py-1 text-sm text-fg placeholder:text-fgsubtle"
            />
            <span className="text-xs text-fgsubtle">
              {visible.length} of {changes.length} changes
            </span>
          </div>

          <div className="grid min-h-0 flex-1 grid-cols-1 gap-4 px-6 pb-6 lg:grid-cols-[minmax(360px,42%)_1fr]">
            <ul className="min-h-0 divide-y divide-line overflow-auto rounded-lg border border-line bg-surface">
              {changesQuery.isLoading ? (
                <li className="p-4 text-sm text-fgmuted">Loading…</li>
              ) : visible.length === 0 ? (
                <li className="p-4 text-sm text-fgmuted">
                  {changes.length === 0
                    ? "No changes recorded in this project yet."
                    : "No changes match these filters."}
                </li>
              ) : (
                visible.map((c) => (
                  <li key={c.id}>
                    <button
                      onClick={() => setSelectedId(c.id)}
                      aria-current={selected?.id === c.id ? "true" : undefined}
                      className={cn(
                        "grid w-full grid-cols-[84px_60px_1fr_auto] items-center gap-2 px-3 py-2 text-left hover:bg-base",
                        selected?.id === c.id &&
                          "bg-base shadow-[inset_3px_0_0] shadow-pegasus-600"
                      )}
                    >
                      <span className="whitespace-nowrap text-xs tabular-nums text-fgmuted">
                        {formatWhen(c.ts)}
                      </span>
                      <span
                        className={cn(
                          "text-[10px] font-semibold uppercase tracking-wider",
                          TYPE_CLASS[c.change_type] ?? "text-fgsubtle"
                        )}
                      >
                        {c.change_type}
                      </span>
                      <span className="min-w-0 truncate font-mono text-xs text-fg">
                        {c.old_path && (
                          <span className="text-fgsubtle">{c.old_path} → </span>
                        )}
                        {c.path}
                      </span>
                      <ActorChip actor={c.actor} />
                    </button>
                  </li>
                ))
              )}
            </ul>

            <section className="flex min-h-0 flex-col overflow-hidden rounded-lg border border-line bg-surface">
              {!selected ? (
                <p className="p-4 text-sm text-fgmuted">
                  Select a change to see what it did.
                </p>
              ) : (
                <>
                  <div className="flex items-start gap-3 border-b border-line px-4 py-3">
                    <div className="min-w-0 flex-1">
                      <h2 className="truncate font-mono text-sm font-semibold text-fg">
                        {selected.path}
                      </h2>
                      <div className="mt-1 flex flex-wrap items-center gap-x-2 gap-y-1 text-xs text-fgmuted">
                        <ActorChip actor={selected.actor} />
                        <span>{sourceLabel(selected.actor_source)}</span>
                        <span>·</span>
                        <span>{new Date(selected.ts).toLocaleString()}</span>
                        {diffQuery.data && (
                          <>
                            <span>·</span>
                            <span className="text-emerald-700 dark:text-emerald-400">
                              +{stat.added}
                            </span>
                            <span className="text-red-700 dark:text-red-400">
                              −{stat.removed}
                            </span>
                          </>
                        )}
                      </div>
                      <div className="mt-1 text-xs text-fgsubtle">
                        {selected.old_path && (
                          <>
                            renamed from{" "}
                            <code className="font-mono">{selected.old_path}</code>{" "}
                            ·{" "}
                          </>
                        )}
                        version{" "}
                        <code className="font-mono">
                          {selected.commit_sha.slice(0, 10)}
                        </code>
                        {selected.session_id && (
                          <>
                            {" "}
                            · session{" "}
                            <code className="font-mono">{selected.session_id}</code>
                          </>
                        )}
                      </div>
                    </div>
                    <button
                      disabled={!restoreRev}
                      onClick={() =>
                        restoreRev &&
                        setToRestore({ change: selected, rev: restoreRev })
                      }
                      title={
                        restoreRev
                          ? "Write this version of the file back to disk"
                          : "No earlier version of this file is recorded"
                      }
                      className="shrink-0 rounded-md bg-pegasus-600 px-3 py-1.5 text-sm font-medium text-white hover:bg-pegasus-700 disabled:cursor-not-allowed disabled:opacity-40"
                    >
                      {selected.change_type === "delete"
                        ? "Bring back"
                        : "Restore this version"}
                    </button>
                  </div>
                  <DiffView
                    renamedFrom={
                      selected.change_type === "rename" ? selected.old_path : null
                    }
                    loading={diffQuery.isLoading}
                    error={diffQuery.error as Error | null}
                    lines={diffLines}
                    truncated={!!diffQuery.data?.truncated}
                  />
                </>
              )}
            </section>
          </div>
        </>
      )}

      {toRestore && (
        <ConfirmDialog
          title={
            toRestore.change.change_type === "delete"
              ? "Bring this file back?"
              : "Restore this version?"
          }
          message={`This writes ${toRestore.change.path} back the way it was ${
            toRestore.change.change_type === "delete"
              ? "just before it was deleted"
              : `at ${formatWhen(toRestore.change.ts)}`
          }, replacing what is on disk now. The current version stays in the history, so you can undo this the same way.`}
          confirmLabel={
            toRestore.change.change_type === "delete" ? "Bring back" : "Restore"
          }
          busy={restoring}
          onConfirm={doRestore}
          onCancel={() => setToRestore(null)}
        />
      )}
    </div>
  );
}

function EmptyState({ children }: { children: React.ReactNode }) {
  return (
    <div className="mx-auto mt-10 max-w-lg rounded-lg border border-line bg-surface px-6 py-8 text-center text-sm text-fgmuted">
      {children}
    </div>
  );
}

function DiffView({
  renamedFrom,
  loading,
  error,
  lines,
  truncated,
}: {
  renamedFrom: string | null;
  loading: boolean;
  error: Error | null;
  lines: ReturnType<typeof parseDiff>;
  truncated: boolean;
}) {
  if (loading) return <p className="p-4 text-sm text-fgmuted">Loading diff…</p>;
  if (error)
    return (
      <p className="p-4 text-sm text-red-600 dark:text-red-400">{error.message}</p>
    );
  if (lines.length === 0)
    return (
      <p className="p-4 text-sm text-fgmuted">
        {renamedFrom
          ? `Renamed from ${renamedFrom}. The contents did not change.`
          : "No line changes (the file is empty, or only its mode changed)."}
      </p>
    );
  return (
    <div className="min-h-0 flex-1 overflow-auto">
      <table className="w-full border-collapse font-mono text-xs leading-5">
        <tbody>
          {lines.map((l, i) => (
            <tr
              key={i}
              className={cn(
                l.kind === "add" &&
                  "bg-emerald-50 text-emerald-900 dark:bg-emerald-400/10 dark:text-emerald-200",
                l.kind === "del" &&
                  "bg-red-50 text-red-900 dark:bg-red-400/10 dark:text-red-200",
                (l.kind === "hunk" || l.kind === "note") &&
                  "bg-muted text-fgsubtle",
                l.kind === "ctx" && "text-fg"
              )}
            >
              <td className="w-10 select-none px-2 text-right text-fgsubtle">
                {l.oldNo ?? ""}
              </td>
              <td className="w-10 select-none px-2 text-right text-fgsubtle">
                {l.newNo ?? ""}
              </td>
              <td className="w-4 select-none text-center">
                {l.kind === "add" ? "+" : l.kind === "del" ? "−" : ""}
              </td>
              <td className="whitespace-pre pr-4">{l.text || " "}</td>
            </tr>
          ))}
        </tbody>
      </table>
      {truncated && (
        <p className="border-t border-line px-4 py-2 text-xs text-fgsubtle">
          Diff truncated: this change is too large to show in full.
        </p>
      )}
    </div>
  );
}
