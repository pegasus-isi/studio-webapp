import { describe, expect, it } from "vitest";
import {
  actorKind,
  actorLabel,
  countByActor,
  diffStat,
  parseDiff,
  pickFileSection,
  sourceLabel,
} from "./history";

describe("actors", () => {
  it("classifies the three actor shapes the tracker writes", () => {
    expect(actorKind("user")).toBe("user");
    expect(actorKind("ai:pegasus-chat")).toBe("ai");
    expect(actorKind("unknown")).toBe("unknown");
    // Anything unexpected is not silently credited to someone.
    expect(actorKind("")).toBe("unknown");
  });

  it("labels them for people", () => {
    expect(actorLabel("user")).toBe("You");
    expect(actorLabel("ai:opencode")).toBe("AI · opencode");
    expect(actorLabel("ai:")).toBe("AI · assistant");
    expect(actorLabel("unknown")).toBe("Unknown");
  });

  it("explains the source, passing unknown sources through", () => {
    expect(sourceLabel("inferred")).toBe("inferred");
    expect(sourceLabel("none")).toBe("made outside Studio");
    expect(sourceLabel("future-thing")).toBe("future-thing");
  });

  it("counts changes by actor kind", () => {
    expect(
      countByActor([
        { actor: "user" },
        { actor: "ai:a" },
        { actor: "ai:b" },
        { actor: "unknown" },
      ])
    ).toEqual({ user: 1, ai: 2, unknown: 1 });
  });
});

describe("parseDiff", () => {
  it("drops git headers and numbers lines from the hunk header", () => {
    const text = [
      "diff --git a/geometry.py b/geometry.py",
      "index 1111111..2222222 100644",
      "--- a/geometry.py",
      "+++ b/geometry.py",
      "@@ -1,2 +1,3 @@",
      "+import math",
      " def area(r):",
      "-    return 3.14 * r * r",
      "+    return math.pi * r * r",
      "",
    ].join("\n");
    expect(parseDiff(text)).toEqual([
      { kind: "hunk", text: "@@ -1,2 +1,3 @@" },
      { kind: "add", text: "import math", newNo: 1 },
      { kind: "ctx", text: "def area(r):", oldNo: 1, newNo: 2 },
      { kind: "del", text: "    return 3.14 * r * r", oldNo: 2 },
      { kind: "add", text: "    return math.pi * r * r", newNo: 3 },
    ]);
  });

  it("does not read '--- a/x' or '+++ b/x' as a removed or added line", () => {
    const lines = parseDiff("--- a/x\n+++ b/x\n@@ -1 +1 @@\n-a\n+b\n");
    expect(diffStat(lines)).toEqual({ added: 1, removed: 1 });
  });

  it("drops rename metadata and handles a hunk header without counts", () => {
    const text = [
      "diff --git a/geometry.py b/shapes.py",
      "similarity index 90%",
      "rename from geometry.py",
      "rename to shapes.py",
      "@@ -5 +5,2 @@",
      " x",
      "+# TODO: units",
    ].join("\n");
    expect(parseDiff(text)).toEqual([
      { kind: "hunk", text: "@@ -5 +5,2 @@" },
      { kind: "ctx", text: "x", oldNo: 5, newNo: 5 },
      { kind: "add", text: "# TODO: units", newNo: 6 },
    ]);
  });

  it("keeps binary and no-newline notes", () => {
    const binary = parseDiff(
      "diff --git a/p.png b/p.png\nindex 1..2 100644\nBinary files a/p.png and b/p.png differ\n"
    );
    expect(binary).toEqual([
      { kind: "note", text: "Binary files a/p.png and b/p.png differ" },
    ]);

    const eof = parseDiff("@@ -1 +1 @@\n-a\n\\ No newline at end of file\n+a\n");
    expect(eof.map((l) => l.kind)).toEqual(["hunk", "del", "note", "add"]);
  });

  it("returns nothing for an empty diff", () => {
    expect(parseDiff("")).toEqual([]);
  });
});

describe("pickFileSection", () => {
  const commit = [
    "diff --git a/notes.txt b/notes.txt",
    "index 1..2 100644",
    "--- a/notes.txt",
    "+++ b/notes.txt",
    "@@ -1 +1 @@",
    "-old",
    "+new",
    "diff --git a/geometry.py b/shapes.py",
    "similarity index 90%",
    "rename from geometry.py",
    "rename to shapes.py",
    "@@ -5 +5,2 @@",
    " x",
    "+# TODO: units",
  ].join("\n");

  it("cuts out the section that renamed to the path", () => {
    const section = pickFileSection(commit, "shapes.py");
    expect(section.startsWith("diff --git a/geometry.py b/shapes.py")).toBe(true);
    expect(section).not.toContain("notes.txt");
    expect(diffStat(parseDiff(section))).toEqual({ added: 1, removed: 0 });
  });

  it("finds a plain section by its header", () => {
    const section = pickFileSection(commit, "notes.txt");
    expect(diffStat(parseDiff(section))).toEqual({ added: 1, removed: 1 });
    expect(section).not.toContain("shapes.py");
  });

  it("returns everything when no section matches", () => {
    expect(pickFileSection(commit, "other.py")).toBe(commit);
  });
});
