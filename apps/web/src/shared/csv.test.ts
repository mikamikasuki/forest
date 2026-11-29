import { describe, expect, it } from "vitest";
import { csvCell } from "./csv";

describe("csvCell", () => {
  it("quotes plain text and doubles embedded quotes", () => {
    expect(csvCell("accuracy")).toBe('"accuracy"');
    expect(csvCell('say "hi"')).toBe('"say ""hi"""');
  });

  it("writes missing values as empty cells", () => {
    expect(csvCell(undefined)).toBe('""');
    expect(csvCell(null)).toBe('""');
  });

  it("neutralizes text that a spreadsheet would evaluate as a formula", () => {
    expect(
      csvCell('=HYPERLINK("http://127.0.0.1:18345/probe","Open result")'),
    ).toBe('"\'=HYPERLINK(""http://127.0.0.1:18345/probe"",""Open result"")"');
    expect(csvCell("+1+cmd")).toBe('"\'+1+cmd"');
    expect(csvCell("-2+3")).toBe('"\'-2+3"');
    expect(csvCell("@SUM(A1:A2)")).toBe('"\'@SUM(A1:A2)"');
  });

  it("neutralizes formulas behind leading whitespace or control characters", () => {
    expect(csvCell("  =1+1")).toBe('"\'  =1+1"');
    expect(csvCell("\u0000=1+1")).toBe('"\'\u0000=1+1"');
    expect(csvCell("\tvalue")).toBe('"\'\tvalue"');
    expect(csvCell("\rvalue")).toBe('"\'\rvalue"');
  });

  it("leaves measured numbers unchanged, including negative values", () => {
    expect(csvCell(-0.25)).toBe('"-0.25"');
    expect(csvCell(0.3333333466666667)).toBe('"0.3333333466666667"');
    expect(csvCell(-1e-9)).toBe('"-1e-9"');
  });

  it("does not alter text where the trigger character is not leading", () => {
    expect(csvCell("a=b")).toBe('"a=b"');
    expect(csvCell("run-1")).toBe('"run-1"');
  });
});
