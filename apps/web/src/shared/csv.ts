// Spreadsheet applications evaluate a cell as a formula when its text starts
// with one of these characters, even after leading spaces or control
// characters. Tab and carriage return are themselves formula triggers in some
// applications.
const FORMULA_PREFIX = /^[\u0000- ]*[=+\-@]|^[\t\r]/;

/**
 * Format one value as a quoted CSV cell that is safe to open in spreadsheet
 * software.
 *
 * Text that a spreadsheet would read as a formula is prefixed with a single
 * quote so it is shown as literal text. Finite numbers are written unchanged,
 * so measured negative values such as -0.25 remain numeric.
 */
export function csvCell(value: unknown): string {
  let text = String(value ?? "");
  if (typeof value !== "number" && FORMULA_PREFIX.test(text)) {
    text = `'${text}`;
  }
  return `"${text.replaceAll('"', '""')}"`;
}
