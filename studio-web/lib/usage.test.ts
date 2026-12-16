import { describe, expect, it } from "vitest";
import { errorKind, isResend, RESEND_WINDOW_MS } from "./usage";

describe("isResend", () => {
  it("is the same prompt again inside the window", () => {
    expect(isResend({ text: "run it", at: 0 }, " run it ", 1000)).toBe(true);
  });
  it("is not a different prompt", () => {
    expect(isResend({ text: "run it", at: 0 }, "run it now", 1000)).toBe(false);
  });
  it("is not the same prompt after the window", () => {
    expect(isResend({ text: "run it", at: 0 }, "run it", RESEND_WINDOW_MS + 1)).toBe(false);
  });
  it("is not the first prompt", () => {
    expect(isResend(undefined, "run it", 0)).toBe(false);
  });
});

describe("errorKind", () => {
  it("names the error's class, never its message", () => {
    expect(errorKind({ name: "ProviderAuthError", data: { message: "key sk-123" } })).toBe(
      "ProviderAuthError"
    );
  });
  it("skips the abort a Stop press produces", () => {
    expect(errorKind({ name: "MessageAbortedError" })).toBeNull();
  });
  it("squeezes odd names and falls back to unknown", () => {
    expect(errorKind({ name: "Bad Name/x" })).toBe("Bad_Name_x");
    expect(errorKind("boom")).toBe("unknown");
    expect(errorKind(undefined)).toBe("unknown");
  });
});
