/**
 * Shared parsing for tool views — PURE (no React).
 *
 * Tool views parse a call's input in FULL (unlike chatView `previewInput`'s 2 KB look), because a
 * heredoc script or a written file easily passes 2 KB and a cut JSON string does not parse. Past
 * TOOL_PARSE_MAX the generic view is kept, so a huge payload is still not parsed on every render.
 */

export const TOOL_PARSE_MAX = 256 * 1024;

/** `text` as a JSON object, or null (too big, not JSON, partial input while streaming, not an object). */
export function parseObject(text: string | undefined): Record<string, unknown> | null {
  if (!text || text.length > TOOL_PARSE_MAX) return null;
  const s = text.trim();
  if (!s.startsWith("{")) return null;
  try {
    const v: unknown = JSON.parse(s);
    return v && typeof v === "object" && !Array.isArray(v) ? (v as Record<string, unknown>) : null;
  } catch {
    return null;
  }
}

/** A field as display text: strings as is, null/undefined as "", anything else as JSON. */
export function str(v: unknown): string {
  return typeof v === "string" ? v : v == null ? "" : JSON.stringify(v);
}

/** A field as a whole number, or undefined. */
export function int(v: unknown): number | undefined {
  return typeof v === "number" && Number.isInteger(v) ? v : undefined;
}

/** `key: value` for each field not in `skip`, in order (the fields a view does not show itself). */
export function extraFields(obj: Record<string, unknown>, skip: readonly string[]): string[] {
  return Object.entries(obj)
    .filter(([k]) => !skip.includes(k))
    .map(([k, v]) => `${k}: ${str(v)}`);
}

/** Lines in `text` as an editor counts them ("" is 0, a trailing newline does not add one). */
export function lineCount(text: string): number {
  if (!text) return 0;
  const n = text.split("\n").length;
  return text.endsWith("\n") ? n - 1 : n;
}

/** Code blocks show at most this many lines (the `read` tool's own default window), whatever their size. */
export const CODE_MAX_LINES = 2000;

/**
 * `lines` cut to `maxChars` of text and `maxLines` lines, for a code block that must stay cheap to
 * render (100k empty lines are 100k rows, however few chars they are). The line that crosses
 * `maxChars` is kept up to the limit, so one huge minified line still shows its start. `cut` is how
 * many lines were left out entirely; `clipped` says the last shown line was shortened.
 */
export function clipLines<T extends { text: string }>(
  lines: T[],
  maxChars: number,
  maxLines: number = CODE_MAX_LINES,
): { shown: T[]; cut: number; clipped: boolean } {
  let used = 0;
  for (let i = 0; i < lines.length; i++) {
    if (i >= maxLines) return { shown: lines.slice(0, i), cut: lines.length - i, clipped: false };
    const room = maxChars - used;
    if (lines[i].text.length > room) {
      const shown = room > 0 ? [...lines.slice(0, i), { ...lines[i], text: lines[i].text.slice(0, room) }] : lines.slice(0, i);
      return { shown, cut: lines.length - shown.length, clipped: room > 0 };
    }
    used += lines[i].text.length + 1;
  }
  return { shown: lines, cut: 0, clipped: false };
}

/**
 * `path` clipped from the LEFT to `max` chars, so the file name survives:
 * `/mnt/workspace/harness-sdk/harness-rs/x/src/models.rs` → `…/harness-rs/x/src/models.rs`.
 * Cuts at a `/` when it can.
 */
export function shortPath(path: string, max = 56): string {
  if (path.length <= max) return path;
  const tail = path.slice(path.length - (max - 1));
  const slash = tail.indexOf("/");
  return "…" + (slash >= 0 && slash < tail.length - 1 ? tail.slice(slash) : tail);
}
