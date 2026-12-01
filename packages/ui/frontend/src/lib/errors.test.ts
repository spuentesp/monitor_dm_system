import { describe, it, expect } from "vitest";
import { apiDetail, errorMessage } from "./errors";

describe("errorMessage", () => {
  it("returns the string itself when given a string", () => {
    expect(errorMessage("boom")).toBe("boom");
  });

  it("extracts .message from Error", () => {
    expect(errorMessage(new Error("nope"))).toBe("nope");
  });

  it("extracts .message from a DOMException-shaped object", () => {
    expect(errorMessage({ message: "rate-limited" })).toBe("rate-limited");
  });

  it("falls back to JSON.stringify for plain objects without .message", () => {
    const result = errorMessage({ code: 42, detail: "bad" });
    expect(result).toContain("42");
    expect(result).toContain("bad");
  });

  it("handles null and undefined", () => {
    expect(errorMessage(null)).toBe("null");
    expect(errorMessage(undefined)).toBe("undefined");
  });

  it("handles a circular object without throwing", () => {
    const a: Record<string, unknown> = {};
    a.self = a;
    // Should not throw; should produce something stringifiable.
    expect(() => errorMessage(a)).not.toThrow();
    expect(typeof errorMessage(a)).toBe("string");
  });
});

describe("errorMessage on API error bodies", () => {
  it("shows FastAPI's detail string instead of the raw JSON", () => {
    const raw = '{"detail":"No AI provider is set up yet."}';
    expect(errorMessage(new Error(raw))).toBe("No AI provider is set up yet.");
    expect(apiDetail(raw)).toBe("No AI provider is set up yet.");
  });

  it("turns a validation list into field: message pairs", () => {
    const raw = JSON.stringify({
      detail: [
        { loc: ["body", "name"], msg: "Field required" },
        { loc: ["body", "description"], msg: "String too long" },
      ],
    });
    expect(errorMessage({ message: raw })).toBe("name: Field required; description: String too long");
  });

  it("leaves plain text and non-detail JSON alone", () => {
    expect(errorMessage(new Error("Request timed out after 30000ms"))).toBe("Request timed out after 30000ms");
    expect(apiDetail('{"error":"x"}')).toBe('{"error":"x"}');
    expect(apiDetail("{not json")).toBe("{not json");
  });
});
