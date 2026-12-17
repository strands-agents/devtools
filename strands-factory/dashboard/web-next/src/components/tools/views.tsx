/**
 * The expanded `Detail` of each tool view (see registry.ts), plus the pieces they share: a labelled
 * path row, a highlighted code block with optional line numbers and +/- marks, and the generic
 * result block. Colors are the `hljs-*` palette in styles.css, shared with Markdown and the PR diff.
 */
import { useMemo } from "react";
import type { DiffLine } from "../../features/pulls/diff";
import { languageForPath, tokenizeLines, type Token } from "../../features/pulls/highlight";
import { clipDetail, DETAIL_MAX_CHARS } from "../chatView";
import chat from "../AgentChat.module.css";
import { editDiff, parseNumbered, readRange, type EditCall, type ReadCall, type WriteCall } from "./files";
import { clipLines, lineCount } from "./parse";
import type { ToolDetailProps, ToolResult } from "./registry";
import { parseShellResult, type ShellCall } from "./shell";
import classes from "./tools.module.css";

// --- Shared pieces --------------------------------------------------------------------------------

function Label({ children }: { children: React.ReactNode }) {
  return <span className={chat.detailLabel}>{children}</span>;
}

/** `LABEL  /dir/to/file.rs`, the file name in full weight. */
function PathRow({ label, path, note }: { label: string; path: string; note?: string }) {
  const slash = path.lastIndexOf("/");
  return (
    <div className={classes.pathRow}>
      <Label>{label}</Label>
      <code>
        {slash >= 0 ? <span className={classes.dir}>{path.slice(0, slash + 1)}</span> : null}
        <span className={classes.base}>{path.slice(slash + 1)}</span>
      </code>
      {note ? <span className={classes.dim}>{note}</span> : null}
    </div>
  );
}

/** The call's input fields a view does not show itself (e.g. `timeout: 600`). */
function Extra({ fields }: { fields: string[] }) {
  return fields.length ? <span className={classes.dim}>{fields.join(" · ")}</span> : null;
}

/** A result shown as is: `RESULT · status` and its text. */
function ResultBlock({ result }: { result: ToolResult }) {
  return (
    <>
      <Label>Result · {result.status}</Label>
      <pre className={chat.pre}>{clipDetail(result.text) || "(empty)"}</pre>
    </>
  );
}

/** For tools whose success result only restates the call (`Edited x.`): show it only when it failed. */
function FailureOnly({ result }: { result?: ToolResult }) {
  return result && result.status !== "success" ? <ResultBlock result={result} /> : null;
}

export interface CodeLine extends DiffLine {
  /** Shown in the gutter when any line has one. */
  no?: number;
}

function Tokens({ text, tokens }: { text: string; tokens: Token[] | null | undefined }) {
  if (!tokens?.length) return <>{text}</>;
  return <>{tokens.map((t, k) => (t.cls ? <span key={k} className={t.cls}>{t.text}</span> : t.text))}</>;
}

/**
 * Code with syntax colors (`language` names a lowlight grammar; null is plain), a line-number
 * gutter when lines carry `no`, and add/del tints and +/- marks for diff lines. Clipped like the
 * other detail blocks so a huge file stays cheap.
 */
export function CodeLines({ lines, language }: { lines: CodeLine[]; language: string | null }) {
  const { shown, cut, clipped } = useMemo(() => clipLines(lines, DETAIL_MAX_CHARS), [lines]);
  const tokens = useMemo(() => tokenizeLines(shown, language), [shown, language]);
  const numbered = shown.some((l) => l.no !== undefined);
  const marked = shown.some((l) => l.type === "add" || l.type === "del");
  const more = [clipped ? "line clipped" : "", cut > 0 ? `${cut} more line${cut === 1 ? "" : "s"}` : ""].filter(Boolean);
  return (
    <div className={classes.code}>
      {shown.map((l, i) =>
        l.type === "hunk" ? (
          // A gap the view left out (an edit's unchanged lines): no number, no mark, dimmed.
          <div key={i} className={`${classes.line} ${classes.gap}`}>
            {l.text}
          </div>
        ) : (
          <div key={i} className={`${classes.line} ${l.type === "add" ? classes.add : l.type === "del" ? classes.del : ""}`}>
            {numbered ? <span className={classes.ln}>{l.no ?? ""}</span> : null}
            {marked ? <span className={classes.mark}>{l.type === "add" ? "+" : l.type === "del" ? "−" : " "}</span> : null}
            <span className={classes.text}>
              <Tokens text={l.text} tokens={tokens?.[i]} />
            </span>
          </div>
        ),
      )}
      {more.length ? <div className={classes.more}>… {more.join("; ")}</div> : null}
    </div>
  );
}

/** Says the server cut this part short, so nobody reads a partial script or file as the whole thing. */
function Clipped({ what }: { what: string }) {
  return <span className={classes.dim}>… {what} was clipped before it reached the portal</span>;
}

const ctxLines = (text: string, from?: number): CodeLine[] =>
  text.split("\n").map((t, i) => ({ type: "ctx", text: t, no: from === undefined ? undefined : from + i }));

/** The grammar for a file, or null (unknown kind of file: plain text). */
const langOf = (path: string) => languageForPath(path);

// --- shell -----------------------------------------------------------------------------------------

/**
 * The directory of a leading `cd … &&` on its own line, the rest as shell source with real
 * newlines, then the decoded result (output, error output, exit code). A result that is not the
 * shell's `{output, error, exit_code}` JSON is shown as is.
 */
export function ShellDetail({ call, result }: ToolDetailProps<ShellCall>) {
  const parsed = useMemo(() => parseShellResult(result?.text), [result?.text]);
  const command = useMemo(() => ctxLines(call.command), [call.command]);
  const exitFailed = parsed?.exitCode != null && parsed.exitCode !== 0;
  return (
    <div className={chat.detail}>
      {call.cwd ? <PathRow label="Directory" path={call.cwd} /> : null}
      <Label>Command</Label>
      <CodeLines lines={command} language="bash" />
      {call.clipped ? <Clipped what="The command" /> : null}
      <Extra fields={call.extra} />
      {result && parsed ? (
        <>
          <Label>
            Result · {result.status}
            {parsed.exitCode != null ? <span className={exitFailed ? chat.err : undefined}> · exit {parsed.exitCode}</span> : null}
          </Label>
          {parsed.output || !parsed.error ? <pre className={chat.pre}>{clipDetail(parsed.output) || "(no output)"}</pre> : null}
          {parsed.error ? (
            <>
              <Label>Error output</Label>
              <pre className={chat.pre}>{clipDetail(parsed.error)}</pre>
            </>
          ) : null}
          {parsed.clipped ? <Clipped what="The result" /> : null}
        </>
      ) : result ? (
        <ResultBlock result={result} />
      ) : null}
    </div>
  );
}

// --- read / write / edit ---------------------------------------------------------------------------

/** The file and range read, then the lines with their real line numbers and the file's colors. */
export function ReadDetail({ call, result }: ToolDetailProps<ReadCall>) {
  const parsed = useMemo(() => parseNumbered(result?.text), [result?.text]);
  const lines = useMemo(() => parsed?.lines.map((l): CodeLine => ({ type: "ctx", text: l.text, no: l.no })) ?? [], [parsed]);
  return (
    <div className={chat.detail}>
      <PathRow label="File" path={call.path} note={readRange(call)} />
      <Extra fields={call.extra} />
      {result && parsed && result.status === "success" ? (
        <>
          <CodeLines lines={lines} language={langOf(call.path)} />
          {parsed.note ? <span className={classes.dim}>{parsed.note}</span> : null}
          {parsed.clipped ? <Clipped what="The rest of the result" /> : null}
        </>
      ) : result ? (
        <ResultBlock result={result} />
      ) : null}
    </div>
  );
}

/** The file written and its full content, numbered from 1. */
export function WriteDetail({ call, result }: ToolDetailProps<WriteCall>) {
  const lines = useMemo(() => ctxLines(call.content.replace(/\n$/, ""), 1), [call.content]);
  const n = lineCount(call.content);
  const count = call.clipped ? `${n}+ lines` : `${n} line${n === 1 ? "" : "s"}`;
  return (
    <div className={chat.detail}>
      <PathRow label="File" path={call.path} note={count} />
      <Extra fields={call.extra} />
      {call.content ? <CodeLines lines={lines} language={langOf(call.path)} /> : <span className={classes.dim}>(empty file)</span>}
      {call.clipped ? <Clipped what="The rest of the file" /> : null}
      <FailureOnly result={result} />
    </div>
  );
}

/** The file edited and `old_str` → `new_str` as a diff (shared first and last lines as context). */
export function EditDetail({ call, result }: ToolDetailProps<EditCall>) {
  const { oldStr, newStr } = call;
  // With no new_str (clipped away) there is no diff to draw: show what was being replaced.
  const lines = useMemo(() => (newStr === null ? ctxLines(oldStr) : editDiff({ oldStr, newStr })), [oldStr, newStr]);
  return (
    <div className={chat.detail}>
      <PathRow label="File" path={call.path} />
      <Extra fields={call.extra} />
      {newStr === null ? <Label>Replaces</Label> : null}
      <CodeLines lines={lines} language={langOf(call.path)} />
      {call.clipped ? <Clipped what={newStr === null ? "The edit" : "The new text"} /> : null}
      <FailureOnly result={result} />
    </div>
  );
}
