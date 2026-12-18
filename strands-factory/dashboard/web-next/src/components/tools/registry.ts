/**
 * Tool views — how one tool's call reads in the chat, keyed by tool name.
 *
 * A tool with no view gets the generic row: `name · key: value · …`, expanding into the raw input
 * and result. A view replaces both halves:
 *
 * - `parse(input)` turns the call's JSON input into the view's own shape. Return null when the
 *   input is not what the view expects (still streaming, an older shape, too big): the row falls
 *   back to the generic view, so a view never has to render something it does not understand.
 * - `preview(call)` is the collapsed row's one line (shown in monospace).
 * - `Detail` renders the expanded row from the parsed call and the result, when there is one.
 *
 * To add one: write the pure parse/preview in `<tool>.ts` (unit-tested, no React), the `Detail`
 * component in `views.tsx`, and register it in TOOL_VIEWS below. See README "Tool views".
 */
import { createElement, type ComponentType, type ReactElement } from "react";
import { parseEditCall, parseReadCall, parseWriteCall, previewEdit, previewRead, previewWrite } from "./files";
import { parseShellCall, previewShell } from "./shell";
import { EditDetail, ReadDetail, ShellDetail, WriteDetail } from "./views";

/** A tool call's result as the chat holds it. */
export interface ToolResult {
  status: string;
  text: string;
}

export interface ToolDetailProps<Call> {
  call: Call;
  result?: ToolResult;
}

export interface ToolView<Call> {
  parse(input: string | undefined): Call | null;
  preview(call: Call): string;
  Detail: ComponentType<ToolDetailProps<Call>>;
}

/** A view applied to one call: its preview line and a renderer for the expanded detail. */
export interface BoundToolView {
  preview: string;
  detail(result?: ToolResult): ReactElement;
}

type Binder = (input: string | undefined) => BoundToolView | null;

/** Erase a view's call type so views of different shapes share one registry. */
export function defineToolView<Call>(view: ToolView<Call>): Binder {
  return (input) => {
    const call = view.parse(input);
    if (call === null) return null;
    return { preview: view.preview(call), detail: (result) => createElement(view.Detail, { call, result }) };
  };
}

const TOOL_VIEWS: Readonly<Record<string, Binder>> = {
  shell: defineToolView({ parse: parseShellCall, preview: previewShell, Detail: ShellDetail }),
  read: defineToolView({ parse: parseReadCall, preview: previewRead, Detail: ReadDetail }),
  write: defineToolView({ parse: parseWriteCall, preview: previewWrite, Detail: WriteDetail }),
  edit: defineToolView({ parse: parseEditCall, preview: previewEdit, Detail: EditDetail }),
};

/** The view for this call, or null for the generic row (no view for the tool, or input it can't read). */
export function toolView(name: string, input: string | undefined): BoundToolView | null {
  const bind = Object.prototype.hasOwnProperty.call(TOOL_VIEWS, name) ? TOOL_VIEWS[name] : undefined;
  return bind ? bind(input) : null;
}
