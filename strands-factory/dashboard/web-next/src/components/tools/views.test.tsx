import { renderToString } from "react-dom/server";
import { MantineProvider } from "@mantine/core";
import { describe, expect, it } from "vitest";
import { ToolLine } from "../AgentChat";
import type { ToolRow } from "../chatView";
import { toolView, type ToolResult } from "./registry";

/** The expanded detail of a call, rendered through the registry like ToolLine does. */
function detail(name: string, input: unknown, result?: ToolResult): string {
  const view = toolView(name, JSON.stringify(input));
  if (!view) throw new Error(`no view for ${name}`);
  return renderToString(<MantineProvider>{view.detail(result)}</MantineProvider>);
}

/** Visible text only, tags stripped, entities decoded for the few React emits. */
function text(html: string): string {
  return html
    .replace(/<[^>]+>/g, "")
    .replace(/&lt;/g, "<")
    .replace(/&gt;/g, ">")
    .replace(/&quot;/g, '"')
    .replace(/&#x27;/g, "'")
    .replace(/&amp;/g, "&");
}

const ok = (text: string): ToolResult => ({ status: "success", text });

describe("shell detail", () => {
  it("shows the directory, the multi-line command and the decoded result", () => {
    const html = detail(
      "shell",
      { command: "cd /repo && python3 - <<'EOF'\nprint('hi')\nEOF", timeout: 60 },
      ok(JSON.stringify({ output: "hi\n", error: "warn: x", exit_code: 3 })),
    );
    const t = text(html);
    expect(t).toContain("Directory/repo");
    expect(t).not.toContain("cd /repo");
    expect(t).toContain("python3 - <<'EOF'print('hi')EOF"); // one row per line
    expect(html.match(/class="[^"]*line[^"]*"/g)?.length).toBe(3);
    expect(t).toContain("timeout: 60");
    expect(t).toContain("exit 3");
    expect(t).toContain("hi\n");
    expect(t).toContain("Error output");
    expect(t).toContain("warn: x");
    expect(t).not.toContain('"exit_code"');
  });

  it("shows a result that is not the shell's JSON as is", () => {
    const t = text(detail("shell", { command: "ls" }, { status: "error", text: "sandbox unavailable" }));
    expect(t).toContain("Result · error");
    expect(t).toContain("sandbox unavailable");
    expect(t).not.toContain("Directory");
  });

  it("escapes untrusted command and output text", () => {
    const html = detail("shell", { command: "echo '<img src=x onerror=alert(1)>'" }, ok(JSON.stringify({ output: "<script>x</script>", exit_code: 0 })));
    expect(html).not.toContain("<img");
    expect(html).not.toContain("<script>");
  });
});

describe("read detail", () => {
  it("shows the file, its range, real line numbers and the window note", () => {
    const html = detail(
      "read",
      { path: "/r/src/a.rs", offset: 41, limit: 2 },
      ok("    41\tfn a() {}\n    42\tfn b() {}\n[Showing lines 41-42 of 90. Use offset/limit to read more.]"),
    );
    const t = text(html);
    expect(t).toContain("File/r/src/a.rs");
    expect(t).toContain("lines 41–42");
    expect(t).toContain("41fn a() {}");
    expect(t).toContain("42fn b() {}");
    expect(t).toContain("[Showing lines 41-42 of 90.");
    expect(html).toContain("hljs-keyword"); // Rust colors from the path
  });

  it("shows an error or a non-file note as is", () => {
    expect(text(detail("read", { path: "/x" }, { status: "error", text: "FileNotFoundError: /x" }))).toContain("FileNotFoundError: /x");
    expect(text(detail("read", { path: "/x", offset: 99 }, ok("[File has 3 lines; offset 99 is past the end.]")))).toContain("Result · success");
  });
});

describe("write detail", () => {
  it("numbers the content from 1 and hides a success result that only restates the call", () => {
    const html = detail("write", { path: "/w/a.md", content: "# A\nbody\n" }, ok("Wrote 3 lines to /w/a.md."));
    const t = text(html);
    expect(t).toContain("2 lines");
    expect(t).toContain("1# A");
    expect(t).toContain("2body");
    expect(html.match(/class="[^"]*line[^"]*"/g)?.length).toBe(2); // no phantom row for the trailing newline
    expect(t).not.toContain("Wrote");
  });

  it("says when the file is empty and shows a failure", () => {
    const t = text(detail("write", { path: "/w/e", content: "" }, { status: "error", text: "PermissionError: /w/e" }));
    expect(t).toContain("(empty file)");
    expect(t).toContain("PermissionError: /w/e");
  });
});

describe("edit detail", () => {
  it("marks removed and added lines and shows a failure", () => {
    const html = detail(
      "edit",
      { path: "/e/a.ts", old_str: "const a = 1;\nkeep();", new_str: "const a = 2;\nkeep();" },
      { status: "error", text: "old_str did not appear verbatim in /e/a.ts." },
    );
    const t = text(html);
    expect(t).toContain("−const a = 1;");
    expect(t).toContain("+const a = 2;");
    expect(t).toContain(" keep();");
    expect(t).toContain("old_str did not appear verbatim");
  });
});

describe("clipped calls", () => {
  const raw = (name: string, input: string, result?: ToolResult) => {
    const view = toolView(name, input);
    if (!view) throw new Error(`no view for ${name}`);
    return text(renderToString(<MantineProvider>{view.detail(result)}</MantineProvider>));
  };

  it("says the command and result were clipped", () => {
    const t = raw("shell", '{"command": "cd /r && python3 - <<\'EOF\'\\nimport re\\nx = 1…', ok('{"output": "a\\nb…'));
    expect(t).toContain("Directory/r");
    expect(t).toContain("import re");
    expect(t).toContain("The command was clipped before it reached the portal");
    expect(t).toContain("The result was clipped");
    expect(t).not.toContain("exit"); // unknown, not shown as 0
  });

  it("shows a clipped write's start and an edit with no new_str as what it replaces", () => {
    expect(raw("write", '{"path": "/w/a.md", "content": "# A\\nbody…')).toContain("The rest of the file was clipped");
    const t = raw("edit", '{"path": "/e/a.ts", "old_str": "const a = 1;\\nkeep();…');
    expect(t).toContain("Replaces");
    expect(t).toContain("const a = 1;");
    expect(t).toContain("The edit was clipped");
    expect(t).not.toContain("−const"); // no misleading all-removed diff
  });
});

describe("ToolLine", () => {
  const render = (row: ToolRow, defaultOpen = false) =>
    text(renderToString(<MantineProvider><ToolLine row={row} streaming={false} defaultOpen={defaultOpen} /></MantineProvider>));

  it("uses the tool's view for the preview and the detail", () => {
    const row: ToolRow = { kind: "tool", name: "shell", input: JSON.stringify({ command: "cd /r && git status" }), result: ok('{"output":"clean","exit_code":0}') };
    expect(render(row)).toContain("git status");
    expect(render(row)).not.toContain("command:");
    expect(render(row, true)).toContain("Directory/r");
  });

  it("falls back to the generic row for input the view can't read", () => {
    const row: ToolRow = { kind: "tool", name: "shell", input: '{"command":"unterminated', result: { status: "error", text: "boom" } };
    expect(render(row)).toContain('{"command":"unterminated');
    const open = render(row, true);
    expect(open).toContain("Input");
    expect(open).toContain('{"command":"unterminated');
    expect(open).toContain("Result · error");
    expect(open).toContain("boom");
  });

  it("keeps the generic row for a tool with no view", () => {
    const row: ToolRow = { kind: "tool", name: "use_github", input: '{"rest_method":"GET"}' };
    expect(render(row)).toContain("rest_method: GET");
  });
});
