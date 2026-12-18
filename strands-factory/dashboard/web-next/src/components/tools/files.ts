/**
 * The file tools' call and result shapes — PURE (no React). From strands-harness `file_tools.py`:
 *
 * - `read {path, offset?, limit?}` → `cat -n` style lines (`{n:>6}\t{text}`), then a
 *   `[Showing lines a-b of N. …]` note when it is a window; or a one-line `[…]` note / media
 *   placeholder that is not file text.
 * - `write {path, content}` → `Wrote N lines to <path>.`
 * - `edit {path, old_str, new_str}` → `Edited <path>.` (an error when `old_str` is missing or not unique).
 *
 * Inputs and results may arrive clipped by the server (see `parseToolObject`): the path must be
 * whole; the content, `old_str` / `new_str` and the read lines show as far as they got.
 */
import type { DiffLine } from "../../features/pulls/diff";
import { CLIP_MARK, extraFields, int, lineCount, parseToolObject, shortPath, TOOL_PARSE_MAX, type ToolObject } from "./parse";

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
  /** The server clipped the content: what is shown is its start. */
  clipped: boolean;
}
export interface EditCall {
  path: string;
  oldStr: string;
  /** null when the clip came inside `old_str`, so `new_str` never arrived. */
  newStr: string | null;
  extra: string[];
  clipped: boolean;
}

/** The input's `path` when it is a non-empty string the clip didn't cut — every file tool needs one. */
function pathOf(parsed: ToolObject | null): string | null {
  const path = parsed?.obj.path;
  return typeof path === "string" && path && parsed?.clipped !== "path" ? path : null;
}

export function parseReadCall(input: string | undefined): ReadCall | null {
  const parsed = parseToolObject(input);
  const path = pathOf(parsed);
  if (!parsed || !path) return null;
  const { obj } = parsed;
  return { path, offset: int(obj.offset), limit: int(obj.limit), extra: extraFields(obj, ["path", "offset", "limit"]) };
}

export function parseWriteCall(input: string | undefined): WriteCall | null {
  const parsed = parseToolObject(input);
  const path = pathOf(parsed);
  if (!parsed || !path || typeof parsed.obj.content !== "string") return null;
  const { obj, clipped } = parsed;
  return { path, content: obj.content as string, extra: extraFields(obj, ["path", "content"]), clipped: clipped !== null };
}

export function parseEditCall(input: string | undefined): EditCall | null {
  const parsed = parseToolObject(input);
  const path = pathOf(parsed);
  if (!parsed || !path || typeof parsed.obj.old_str !== "string") return null;
  const { obj, clipped } = parsed;
  const newStr = typeof obj.new_str === "string" ? obj.new_str : null;
  if (newStr === null && clipped === null) return null; // only a clip may leave new_str out
  return { path, oldStr: obj.old_str as string, newStr, extra: extraFields(obj, ["path", "old_str", "new_str"]), clipped: clipped !== null };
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
  if (call.clipped) return `${shortPath(call.path)} · ${n}+ lines`;
  return `${shortPath(call.path)} · ${n} line${n === 1 ? "" : "s"}`;
}

export function previewEdit(call: EditCall): string {
  // A clipped edit's counts would be wrong (the new side is cut short or missing).
  if (call.clipped || call.newStr === null) return `${shortPath(call.path)} · clipped`;
  const { del, add } = editCounts({ oldStr: call.oldStr, newStr: call.newStr });
  return `${shortPath(call.path)} · −${del} +${add}`;
}

/** One line of a `read` result. */
export interface NumberedLine {
  no: number;
  text: string;
}

// `[^\n]`, not `.`: a CRLF file's lines end in `\r`, which `.` doesn't match.
const NUMBERED = /^\s*(\d+)\t([^\n]*)$/;
const NOTE = /^\[[^\n]*\]$/;

/**
 * A `read` result as numbered lines plus its trailing `[…]` note, or null when it is not numbered
 * file text (an error, a past-the-end or media note) — then the text is shown as is.
 */
export function parseNumbered(
  text: string | undefined,
): { lines: NumberedLine[]; note: string | null; clipped: boolean } | null {
  // Over the bound the generic result block shows it, clipped, without splitting the whole value.
  if (!text || text.length > TOOL_PARSE_MAX) return null;
  const clipped = text.length > 1 && text.endsWith(CLIP_MARK);
  const rows = (clipped ? text.slice(0, -CLIP_MARK.length) : text).split("\n");
  let note: string | null = null;
  // A clip can cut the last line before its tab: drop that line, not the whole view.
  if (clipped && rows.length > 1 && !NUMBERED.test(rows[rows.length - 1])) rows.pop();
  if (!clipped && rows.length > 1 && NOTE.test(rows[rows.length - 1])) note = rows.pop() ?? null;
  const lines: NumberedLine[] = [];
  for (const row of rows) {
    const m = NUMBERED.exec(row);
    if (!m) return null;
    lines.push({ no: Number(m[1]), text: m[2] });
  }
  return lines.length ? { lines, note, clipped } : null;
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
export function editDiff(call: { oldStr: string; newStr: string }): DiffLine[] {
  let a = splitLines(call.oldStr);
  let b = splitLines(call.newStr);
  // An edit that only adds or drops a trailing newline: keep the newline as an empty line so it shows.
  if (call.oldStr !== call.newStr && a.join("\n") === b.join("\n")) {
    a = call.oldStr.split("\n");
    b = call.newStr.split("\n");
  }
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
export function editCounts(call: { oldStr: string; newStr: string }): { del: number; add: number } {
  const lines = editDiff(call);
  return { del: lines.filter((l) => l.type === "del").length, add: lines.filter((l) => l.type === "add").length };
}
