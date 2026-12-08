import { describe, expect, it } from "vitest";

import { analysisDetail } from "./analysis-detail";

describe("analysisDetail (⌘K palette)", () => {
  it("labels an analysis with no runs yet, not the raw status", () => {
    expect(analysisDetail(0, "draft")).toBe("Draft");
    expect(analysisDetail(0, "generated")).toBe("Ready to run");
  });

  it("gives the run count and the labelled status once it has runs", () => {
    expect(analysisDetail(1, "held")).toBe("1 run · Stuck");
    expect(analysisDetail(3, "failed")).toBe("3 runs · Failed");
  });
});
