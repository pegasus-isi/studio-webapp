import { describe, expect, it } from "vitest";
import type { WorkflowParam } from "@/lib/api/client";
import { buildArgs } from "./build-args";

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
