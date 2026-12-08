/**
 * Presentation rules for the change-history page.
 *
 * Kept out of the component so they can be tested without a DOM: the actor
 * strings come from the tracker (`user`, `ai:<tool>`, `unknown`) and the diff
 * is raw `git diff` output, and both have cases a glance at the happy path
 * misses (a rename's metadata lines, `\ No newline at end of file`, a binary
 * file, a hunk header with an omitted count).
 */

export type ActorKind = "user" | "ai" | "unknown";

export function actorKind(actor: string): ActorKind {
  if (actor === "user") return "user";
  if (actor.startsWith("ai:")) return "ai";
  return "unknown";
}

/** "You", "AI · opencode", "Unknown". */
export function actorLabel(actor: string): string {
  const kind = actorKind(actor);
  if (kind === "user") return "You";
  if (kind === "ai") return `AI · ${actor.slice(3) || "assistant"}`;
  return "Unknown";
}

/**
 * How the tracker knows who made a change. The distinction matters to the
 * reader: "declared" is the writer saying so, "inferred" is Studio's guess
 * from which sessions were live, and "none" is an edit nothing in Studio made.
 */
const SOURCE_LABELS: Record<string, string> = {
  explicit: "declared by the writer",
  hook: "Jupyter save",
  inferred: "inferred",
  none: "made outside Studio",
};

export function sourceLabel(source: string): string {
  return SOURCE_LABELS[source] ?? source;
}

export interface ActorCounts {
  user: number;
  ai: number;
  unknown: number;
}

export function countByActor(changes: { actor: string }[]): ActorCounts {
  const counts: ActorCounts = { user: 0, ai: 0, unknown: 0 };
  for (const c of changes) counts[actorKind(c.actor)]++;
  return counts;
}

export type DiffLineKind = "add" | "del" | "ctx" | "hunk" | "note";

export interface DiffLine {
  kind: DiffLineKind;
  text: string;
  /** Line number in the old file (del/ctx), when known. */
  oldNo?: number;
  /** Line number in the new file (add/ctx), when known. */
  newNo?: number;
}

// git's per-file header lines. They repeat what the page already shows (the
// path, the change type), so they are dropped rather than rendered as noise.
const HEADER_RE =
  /^(diff --git |index |--- |\+\+\+ |similarity index |dissimilarity index |rename from |rename to |copy from |copy to |new file mode |deleted file mode |old mode |new mode )/;

const HUNK_RE = /^@@ -(\d+)(?:,\d+)? \+(\d+)(?:,\d+)? @@/;

/**
 * Turn `git diff` text into numbered lines.
 *
 * Only lines inside a hunk are classified as add/del/ctx: a header line such
 * as `--- a/x` starts with "-" too, and treating it as a deletion is the bug
 * the naive `startsWith("-")` version has.
 */
export function parseDiff(text: string): DiffLine[] {
  const out: DiffLine[] = [];
  let oldNo = 0;
  let newNo = 0;
  let inHunk = false;

  const lines = text.split("\n");
  // A trailing newline yields one empty string after the split; it is not a line.
  if (lines.length && lines[lines.length - 1] === "") lines.pop();

  for (const line of lines) {
    if (line.startsWith("diff --git ")) {
      inHunk = false;
      continue;
    }
    const hunk = HUNK_RE.exec(line);
    if (hunk) {
      oldNo = Number(hunk[1]);
      newNo = Number(hunk[2]);
      inHunk = true;
      out.push({ kind: "hunk", text: line });
      continue;
    }
    if (!inHunk) {
      if (HEADER_RE.test(line)) continue;
      // "Binary files a/x and b/x differ", and anything else git says outside
      // a hunk, is worth showing as-is.
      out.push({ kind: "note", text: line });
      continue;
    }
    if (line.startsWith("\\")) {
      out.push({ kind: "note", text: line }); // "\ No newline at end of file"
    } else if (line.startsWith("+")) {
      out.push({ kind: "add", text: line.slice(1), newNo: newNo++ });
    } else if (line.startsWith("-")) {
      out.push({ kind: "del", text: line.slice(1), oldNo: oldNo++ });
    } else {
      out.push({
        kind: "ctx",
        text: line.startsWith(" ") ? line.slice(1) : line,
        oldNo: oldNo++,
        newNo: newNo++,
      });
    }
  }
  return out;
}

/**
 * One file's section of a multi-file `git diff`.
 *
 * Needed for renames: the API's `path` filter becomes a git pathspec, and a
 * pathspec naming only the new path hides the old one from rename detection,
 * so a 90%-similar rename comes back as "whole file added". Asking for the
 * commit's full diff and cutting out the section that renamed *to* `path`
 * shows what actually changed. Falls back to a section whose header names
 * `b/<path>`, then to the whole text, so a quoting difference degrades to
 * "too much shown" rather than "nothing shown".
 */
export function pickFileSection(text: string, path: string): string {
  const sections: string[][] = [];
  for (const line of text.split("\n")) {
    if (line.startsWith("diff --git ") || sections.length === 0) {
      sections.push([]);
    }
    sections[sections.length - 1].push(line);
  }
  const byRename = sections.find((s) => s.includes(`rename to ${path}`));
  const byHeader = sections.find(
    (s) => s[0]?.startsWith("diff --git ") && s[0].endsWith(` b/${path}`)
  );
  const hit = byRename ?? byHeader;
  return hit ? hit.join("\n") : text;
}

/**
 * The commit holding the last version of a deleted file.
 *
 * A delete row's own commit no longer has the file, so "restore this version"
 * means nothing for it; what the user wants is the file as it was just before.
 * `changes` is newest first (the API's order) and must be unfiltered, or the
 * earlier version may have been filtered out of view.
 */
export function versionBeforeDelete(
  changes: { id: number; path: string; change_type: string; commit_sha: string }[],
  deleted: { id: number; path: string }
): string | null {
  const at = changes.findIndex((c) => c.id === deleted.id);
  if (at < 0) return null;
  for (const c of changes.slice(at + 1)) {
    if (c.path !== deleted.path) continue;
    return c.change_type === "delete" ? null : c.commit_sha;
  }
  return null;
}

/** Added and removed line counts, for the "+12 −3" summary. */
export function diffStat(lines: DiffLine[]): { added: number; removed: number } {
  let added = 0;
  let removed = 0;
  for (const l of lines) {
    if (l.kind === "add") added++;
    else if (l.kind === "del") removed++;
  }
  return { added, removed };
}
