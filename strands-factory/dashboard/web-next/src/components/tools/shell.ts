/**
 * The `shell` tool's call and result shapes — PURE (no React). Input `{"command": "...", ...}`,
 * result `{"output", "error", "exit_code"}` (the harness's shell tool).
 */
import { extraFields, parseToolObject, str } from "./parse";

/** A shell call split for display. */
export interface ShellCall {
  /** The directory of a leading `cd <dir> &&`, or null when the command does not start with one. */
  cwd: string | null;
  /** The command after that `cd`, with its real newlines. */
  command: string;
  /** The input's other fields (e.g. `timeout: 300`), in order. */
  extra: string[];
  /** The server clipped the command: what is shown is its start. */
  clipped: boolean;
}

/** A shell result split for display. */
export interface ShellResult {
  output: string;
  error: string;
  /** Null when the result does not say (a clipped result loses it: `exit_code` comes last). */
  exitCode: number | null;
  /** The server clipped the result: output or error is cut short. */
  clipped: boolean;
}

/**
 * A leading `cd <dir> &&` (dir bare, 'single-' or "double-quoted"). Only `&&`: after `cd x;` the
 * rest also runs when the cd fails, so "Directory: x" would not be true. A dir the shell would
 * expand or read as an option is left in the command, because the text would not say where the
 * command ran: `$`, a backtick or a backslash, a glob or brace (`*?[]{}`), or a leading `-`
 * (`cd -` is the previous directory, `cd -P x` an option). `~` is kept: it reads as home.
 */
const LEADING_CD = /^cd\s+(?:'([^'-][^']*)'|"([^"\\$`-][^"\\$`]*)"|([^\s;&|<>'"\\$`()*?[\]{}-][^\s;&|<>'"\\$`()*?[\]{}]*))\s*&&\s*/;

/** `command` split into the directory of a leading `cd <dir> &&` and the rest. */
export function splitLeadingCd(command: string): { cwd: string | null; command: string } {
  const trimmed = command.trimStart();
  const m = LEADING_CD.exec(trimmed);
  if (!m) return { cwd: null, command };
  const rest = trimmed.slice(m[0].length);
  if (!rest.trim()) return { cwd: null, command };
  return { cwd: m[1] ?? m[2] ?? m[3], command: rest };
}

/** A shell tool call as directory + command, or null to keep the generic view. */
export function parseShellCall(input: string | undefined): ShellCall | null {
  const parsed = parseToolObject(input);
  const obj = parsed?.obj;
  if (!obj || typeof obj.command !== "string") return null;
  return { ...splitLeadingCd(obj.command), extra: extraFields(obj, ["command"]), clipped: parsed.clipped !== null };
}

/** A shell tool result as output / error / exit code, or null to show the text as is. */
export function parseShellResult(text: string | undefined): ShellResult | null {
  const parsed = parseToolObject(text);
  const obj = parsed?.obj;
  if (!obj || !("output" in obj || "exit_code" in obj)) return null;
  return {
    output: str(obj.output),
    error: str(obj.error),
    exitCode: typeof obj.exit_code === "number" ? obj.exit_code : null,
    clipped: parsed.clipped !== null,
  };
}

/**
 * A heredoc on the command's first line: `<<EOF`, `<<-EOF`, `<< 'EOF'`, `<<"EOF"`, with a lone `-`
 * (read the script from stdin, as in `python3 - <<'EOF'`) just before it.
 */
const HEREDOC = /\s+(?:-\s+)?<<-?\s*(['"]?)([A-Za-z_][A-Za-z0-9_]*)\1/;

/**
 * The collapsed row's preview of a shell call: the command's first line, `…` when there is more.
 * A heredoc reads as the program and the script's first line (`python3 · import re …`) instead of
 * `python3 - <<'EOF' …`, which is the same for every script.
 */
export function previewShell(call: ShellCall, max = 96): string {
  const all = call.command.split("\n");
  let rest = all.slice(1);
  let first = all[0] ?? "";
  const heredoc = HEREDOC.exec(first);
  if (heredoc) {
    const end = rest.findIndex((l) => l.trim() === heredoc[2]);
    const body = (end < 0 ? rest : rest.slice(0, end)).map((l) => l.trim()).filter(Boolean);
    const head = (first.slice(0, heredoc.index) + first.slice(heredoc.index + heredoc[0].length)).trim();
    if (body.length) {
      first = `${head} · ${body[0]}`;
      rest = [...body.slice(1), ...(end < 0 ? [] : rest.slice(end + 1))];
    }
  }
  const line = first.trim().replace(/\s+/g, " ");
  const more = call.clipped || rest.some((l) => l.trim());
  if (line.length > max - (more ? 2 : 0)) return line.slice(0, max - 1) + "…";
  return more ? `${line} …` : line;
}
