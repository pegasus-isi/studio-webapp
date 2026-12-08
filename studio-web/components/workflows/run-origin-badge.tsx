/**
 * Marks a run an AI assistant submitted, so the run list says who decided to
 * submit it and not only whose account it ran under (the scheduler sees the
 * user either way). Renders nothing for the Run button's runs or for runs with
 * no record (planned from a plain terminal, a notebook, or before Studio kept
 * one): absence is "not recorded", never "the user". See
 * studio-api/services/run_origin.py.
 */

const AGENT_NAMES: Record<string, string> = {
  opencode: "the chat assistant",
  "claude-code": "Claude Code",
  codex: "Codex",
  crush: "Crush",
  aider: "Aider",
  antigravity: "Antigravity",
};

export function RunOriginBadge({
  submittedBy,
  agent,
}: {
  submittedBy?: string | null;
  agent?: string | null;
}) {
  if (submittedBy !== "agent") return null;
  const who = (agent && AGENT_NAMES[agent]) || agent || "an AI assistant";
  return (
    <span
      title={`Submitted by ${who}, running as you`}
      className="rounded border border-pegasus-300 px-1.5 py-0.5 text-2xs font-medium uppercase tracking-wide text-pegasus-700 dark:border-pegasus-400/40 dark:text-pegasus-300"
    >
      AI
    </span>
  );
}
