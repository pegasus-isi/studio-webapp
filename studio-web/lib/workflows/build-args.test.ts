import { describe, expect, it } from "vitest";
import type { WorkflowParam } from "@/lib/api/client";
import {
  buildArgs,
  flagChanged,
  flagChecked,
  flagValueFromChecked,
  visibleParams,
} from "./build-args";

function param(over: Partial<WorkflowParam>): WorkflowParam {
  return {
    dest: "x",
    flag: "--x",
    help: "",
    default: null,
    required: false,
    is_flag: false,
    choices: null,
    ...over,
  };
}

describe("buildArgs", () => {
  it("keeps the two-token form for ordinary values", () => {
    expect(buildArgs([param({})], { x: "abc" })).toEqual(["--x", "abc"]);
  });

  it("joins a long option to a value starting with a dash (#700)", () => {
    const p = param({ dest: "container_args", flag: "--container-args" });
    expect(buildArgs([p], { container_args: "--unsquash" })).toEqual([
      "--container-args=--unsquash",
    ]);
  });

  it("joins a short option to a value starting with a dash", () => {
    expect(buildArgs([param({ flag: "-x" })], { x: "-5" })).toEqual(["-x-5"]);
  });

  it("skips blanks and emits flags only when true", () => {
    const flag = param({ dest: "f", flag: "--f", is_flag: true });
    expect(buildArgs([param({}), flag], { x: "  ", f: true })).toEqual(["--f"]);
    expect(buildArgs([flag], { f: false })).toEqual([]);
  });

  it("splits list values into one token each", () => {
    const p = param({ multiple: true });
    expect(buildArgs([p], { x: "a, b c" })).toEqual(["--x", "a", "b", "c"]);
  });
});


describe("buildArgs flags (#741)", () => {
  const flag = (over: Partial<WorkflowParam>): WorkflowParam =>
    param({ is_flag: true, default: false, sets: true, ...over });
  const quick = flag({ dest: "quick_mode", flag: "--quick-mode", default: true });
  const noQuick = flag({ dest: "quick_mode", flag: "--no-quick-mode", default: true, sets: false });

  it("sends neither flag of a pair at its default", () => {
    expect(buildArgs([quick, noQuick], { quick_mode: true })).toEqual([]);
  });

  it("sends only the flag that sets the chosen value", () => {
    expect(buildArgs([quick, noQuick], { quick_mode: false })).toEqual(["--no-quick-mode"]);
    // Order in the parser does not matter.
    expect(buildArgs([noQuick, quick], { quick_mode: false })).toEqual(["--no-quick-mode"]);
  });

  it("does not send a lone store_false flag left at its default", () => {
    const noCache = flag({ dest: "cache", flag: "--no-cache", default: true, sets: false });
    expect(buildArgs([noCache], { cache: true })).toEqual([]);
    expect(buildArgs([noCache], { cache: false })).toEqual(["--no-cache"]);
  });

  it("does not send a store_true flag whose default is already true", () => {
    const loud = flag({ dest: "loud", flag: "--loud", default: true });
    expect(buildArgs([loud], { loud: true })).toEqual([]);
    // No flag can turn it off; nothing to send.
    expect(buildArgs([loud], { loud: false })).toEqual([]);
  });

  it("treats a flag from an older backend (no `sets`) as store_true", () => {
    const old = param({ dest: "f", flag: "--f", is_flag: true, default: false });
    expect(buildArgs([old], { f: true })).toEqual(["--f"]);
    expect(buildArgs([old], {})).toEqual([]);
  });

  it("draws one control per pair, and ticks a lone store_false when it will be passed", () => {
    const noCache = flag({ dest: "cache", flag: "--no-cache", default: true, sets: false });
    expect(visibleParams([quick, noQuick, noCache]).map((p) => p.flag)).toEqual([
      "--quick-mode",
      "--no-cache",
    ]);
    expect(flagChecked(noCache, { cache: true })).toBe(false);
    expect(flagValueFromChecked(noCache, true)).toBe(false);
    expect(flagChanged(quick, { quick_mode: true })).toBe(false);
  });
});
