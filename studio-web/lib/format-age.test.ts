import { describe, expect, it } from "vitest";
import { formatAge } from "@/lib/utils";

describe("formatAge (#719)", () => {
  it("reads like formatDuration under two days", () => {
    expect(formatAge(90)).toBe("1m");
    expect(formatAge(47 * 3600 + 5 * 60)).toBe("47h 05m");
  });
  it("counts whole days from two days on", () => {
    expect(formatAge(71 * 3600 + 29 * 60)).toBe("2 days");
    expect(formatAge(3 * 86400 + 10)).toBe("3 days");
  });
  it("says nothing it cannot know", () => {
    expect(formatAge(-1)).toBe("—");
    expect(formatAge(Number.NaN)).toBe("—");
  });
});
