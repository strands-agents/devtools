/**
 * The file tools' call and result shapes — PURE (no React). From strands-harness `file_tools.py`:
 *
 * - `read {path, offset?, limit?}` → `cat -n` style lines (`{n:>6}\t{text}`), then a
 *   `[Showing lines a-b of N. …]` note when it is a window; or a one-line `[…]` note / media
 *   placeholder that is not file text.
 * - `write {path, content}` → `Wrote N lines to <path>.`
 * - `edit {path, old_str, new_str}` → `Edited <path>.` (an error when `old_str` is missing or not unique).
 */
import type { DiffLine } from "../../features/pulls/diff";
import { extraFields, int, lineCount, parseObject, shortPath, str, TOOL_PARSE_MAX } from "./parse";

export interface ReadCall {
  path: string;
  offset?: number;
  limit?: number;
  extra: string[];
}
export interface WriteCall {
  path: string;
  content: string;
  extra: string[];
}
export interface EditCall {
  path: string;
  oldStr: string;
  newStr: string;
  extra: string[];
}

/** `obj.path` when it is a non-empty string — every file tool needs one. */
function pathOf(obj: Record<string, unknown> | null): string | null {
  return obj && typeof obj.path === "string" && obj.path ? obj.path : null;
}

export function parseReadCall(input: string | undefined): ReadCall | null {
  const obj = parseObject(input);
  const path = pathOf(obj);
  if (!obj || !path) return null;
  return { path, offset: int(obj.offset), limit: int(obj.limit), extra: extraFields(obj, ["path", "offset", "limit"]) };
}

export function parseWriteCall(input: string | undefined): WriteCall | null {
  const obj = parseObject(input);
  const path = pathOf(obj);
  if (!obj || !path || typeof obj.content !== "string") return null;
  return { path, content: obj.content, extra: extraFields(obj, ["path", "content"]) };
}

export function parseEditCall(input: string | undefined): EditCall | null {
  const obj = parseObject(input);
  const path = pathOf(obj);
  if (!obj || !path || typeof obj.old_str !== "string" || typeof obj.new_str !== "string") return null;
  return { path, oldStr: obj.old_str, newStr: str(obj.new_str), extra: extraFields(obj, ["path", "old_str", "new_str"]) };
}

/** `lines 762–789`, `from line 762`, `first 50 lines`, or "" for the whole file. */
export function readRange(call: Pick<ReadCall, "offset" | "limit">): string {
  const { offset, limit } = call;
  if (offset && offset > 1 && limit) return `lines ${offset}–${offset + limit - 1}`;
  if (offset && offset > 1) return `from line ${offset}`;
  if (limit) return `first ${limit} lines`;
  return "";
}

export function previewRead(call: ReadCall): string {
  const range = readRange(call);
  return range ? `${shortPath(call.path)} · ${range}` : shortPath(call.path);
}

export function previewWrite(call: WriteCall): string {
  const n = lineCount(call.content);
  return `${shortPath(call.path)} · ${n} line${n === 1 ? "" : "s"}`;
}

export function previewEdit(call: EditCall): string {
  const { del, add } = editCounts(call);
  return `${shortPath(call.path)} · −${del} +${add}`;
}

/** One line of a `read` result. */
export interface NumberedLine {
  no: number;
  text: string;
}

const NUMBERED = /^\s*(\d+)\t(.*)$/;
const NOTE = /^\[[^\n]*\]$/;

/**
 * A `read` result as numbered lines plus its trailing `[…]` note, or null when it is not numbered
 * file text (an error, a past-the-end or media note) — then the text is shown as is.
 */
export function parseNumbered(text: string | undefined): { lines: NumberedLine[]; note: string | null } | null {
  // Over the bound the generic result block shows it, clipped, without splitting the whole value.
  if (!text || text.length > TOOL_PARSE_MAX) return null;
  const rows = text.split("\n");
  let note: string | null = null;
  if (rows.length > 1 && NOTE.test(rows[rows.length - 1])) note = rows.pop() ?? null;
  const lines: NumberedLine[] = [];
  for (const row of rows) {
    const m = NUMBERED.exec(row);
    if (!m) return null;
    lines.push({ no: Number(m[1]), text: m[2] });
  }
  return lines.length ? { lines, note } : null;
}

/** Unchanged lines kept on each side of an edit's change, like `git diff`'s default context. */
export const EDIT_CONTEXT_LINES = 3;

/** `text` as lines the way an editor shows them: "" is none, a trailing newline ends the last line. */
export function splitLines(text: string): string[] {
  if (!text) return [];
  return (text.endsWith("\n") ? text.slice(0, -1) : text).split("\n");
}

/**
 * `old_str` → `new_str` as diff lines: the lines both share at the start and end are context, the
 * rest is removed then added. Only EDIT_CONTEXT_LINES of context are kept on each side; the rest
 * becomes one `hunk` line ("… N unchanged lines") so a large shared prefix can't push the change
 * out of the clipped view. An edit carries no line numbers, so none are set.
 */
export function editDiff(call: Pick<EditCall, "oldStr" | "newStr">): DiffLine[] {
  const a = splitLines(call.oldStr);
  const b = splitLines(call.newStr);
  let start = 0;
  while (start < a.length && start < b.length && a[start] === b[start]) start++;
  let end = 0;
  while (end < a.length - start && end < b.length - start && a[a.length - 1 - end] === b[b.length - 1 - end]) end++;
  const ctx = (text: string): DiffLine => ({ type: "ctx", text });
  const skipped = (n: number): DiffLine[] => (n > 0 ? [{ type: "hunk", text: `… ${n} unchanged line${n === 1 ? "" : "s"}` }] : []);
  const before = a.slice(0, start);
  const after = a.slice(a.length - end);
  const keepBefore = before.slice(Math.max(0, before.length - EDIT_CONTEXT_LINES));
  const keepAfter = after.slice(0, EDIT_CONTEXT_LINES);
  return [
    ...skipped(before.length - keepBefore.length),
    ...keepBefore.map(ctx),
    ...a.slice(start, a.length - end).map((text): DiffLine => ({ type: "del", text })),
    ...b.slice(start, b.length - end).map((text): DiffLine => ({ type: "add", text })),
    ...keepAfter.map(ctx),
    ...skipped(after.length - keepAfter.length),
  ];
}

/** How many lines an edit removes and adds (context excluded). */
export function editCounts(call: Pick<EditCall, "oldStr" | "newStr">): { del: number; add: number } {
  const lines = editDiff(call);
  return { del: lines.filter((l) => l.type === "del").length, add: lines.filter((l) => l.type === "add").length };
}
