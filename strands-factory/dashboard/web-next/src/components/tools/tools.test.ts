import { describe, expect, it } from "vitest";
import { PREVIEW_SOURCE_MAX } from "../chatView";
import {
  EDIT_CONTEXT_LINES,
  editCounts,
  editDiff,
  splitLines,
  parseEditCall,
  parseNumbered,
  parseReadCall,
  parseWriteCall,
  previewEdit,
  previewRead,
  previewWrite,
  readRange,
} from "./files";
import { clipLines, CODE_MAX_LINES, lineCount, parseToolObject, shortPath, TOOL_PARSE_MAX } from "./parse";
import { toolView } from "./registry";
import { parseShellCall, parseShellResult, previewShell, splitLeadingCd } from "./shell";

const FILE = "/mnt/workspace/harness-sdk/harness-rs/strands-harness/src/models.rs";

/** What dashboard/api/handler.py `_clip` does to a long tool input or result. */
const serverClip = (text: string, limit: number) => (text.length <= limit ? text : text.slice(0, limit - 1) + "…");

describe("clipped tool input", () => {
  it("keeps complete fields and the partial last string", () => {
    const json = JSON.stringify({ path: "/w/a.md", content: "# Title\n" + "body line\n".repeat(100) });
    const out = parseToolObject(serverClip(json, 600));
    expect(out?.clipped).toBe("content");
    expect(out?.obj.path).toBe("/w/a.md");
    expect(String(out?.obj.content).startsWith("# Title\nbody line\n")).toBe(true);
    expect(String(out?.obj.content).length).toBeLessThan(600);
  });

  it("decodes escapes and stops cleanly inside one", () => {
    expect(parseToolObject('{"command": "echo \\"hi\\"\\n\\u00e9x…')).toEqual({ obj: { command: 'echo "hi"\néx' }, clipped: "command" });
    expect(parseToolObject('{"command": "a\\…')).toEqual({ obj: { command: "a" }, clipped: "command" });
    expect(parseToolObject('{"command": "a\\u00…')).toEqual({ obj: { command: "a" }, clipped: "command" });
  });

  it("names where the cut fell between and inside other values", () => {
    expect(parseToolObject('{"command": "ls", "timeout": 6…')).toEqual({ obj: { command: "ls" }, clipped: "timeout" });
    expect(parseToolObject('{"command": "ls", "tim…')).toEqual({ obj: { command: "ls" }, clipped: "" });
    expect(parseToolObject('{"command": "ls", …')).toEqual({ obj: { command: "ls" }, clipped: "" });
    expect(parseToolObject('{"a": {"b": [1, "}"]}, "c": "d…')).toEqual({ obj: { a: { b: [1, "}"] }, c: "d" }, clipped: "c" });
  });

  it("refuses text that is not cut-off JSON", () => {
    expect(parseToolObject('{"command": "cd /x && l')).toBeNull(); // streaming partial: no clip mark
    expect(parseToolObject("plain text…")).toBeNull();
    expect(parseToolObject('{"a": nope, "b": "x…')).toBeNull();
    expect(parseToolObject('{"a": "\\q…')).toBeNull();
  });

  it("gives a clipped shell call and result their views", () => {
    const command = "cd /repo && python3 - <<'EOF'\nimport re\n" + "x = 1\n".repeat(200) + "EOF";
    const call = parseShellCall(serverClip(JSON.stringify({ command }), 600));
    expect(call?.cwd).toBe("/repo");
    expect(call?.clipped).toBe(true);
    expect(call && previewShell(call)).toBe("python3 · import re …");
    const result = parseShellResult(serverClip(JSON.stringify({ output: "ok\n".repeat(1000), error: "", exit_code: 0 }), 1500));
    expect(result?.clipped).toBe(true);
    expect(result?.exitCode).toBeNull(); // exit_code comes last, so a clip loses it
    expect(result?.output.startsWith("ok\nok\n")).toBe(true);
  });

  it("gives a clipped write and edit their views, but not a cut path", () => {
    const write = parseWriteCall(serverClip(JSON.stringify({ path: "/w/a.md", content: "line\n".repeat(200) }), 600));
    expect(write?.clipped).toBe(true);
    expect(write && previewWrite(write)).toMatch(/^\/w\/a\.md · \d+\+ lines$/);
    const inOld = parseEditCall(serverClip(JSON.stringify({ path: "/e/a.ts", old_str: "a\n".repeat(400), new_str: "b" }), 600));
    expect(inOld?.newStr).toBeNull();
    expect(inOld && previewEdit(inOld)).toBe("/e/a.ts · clipped");
    const inNew = parseEditCall(serverClip(JSON.stringify({ path: "/e/a.ts", old_str: "a", new_str: "b\n".repeat(400) }), 600));
    expect(inNew?.newStr?.startsWith("b\nb\n")).toBe(true);
    expect(parseReadCall(serverClip(JSON.stringify({ path: "/" + "d/".repeat(400) + "f.rs" }), 600))).toBeNull();
    expect(parseEditCall('{"path": "/e/a.ts", "old_str": "a"}')).toBeNull(); // whole but no new_str
  });

  it("reads a clipped read result, dropping a line cut before its tab", () => {
    const full = Array.from({ length: 200 }, (_, i) => `${String(i + 1).padStart(6)}\tline ${i + 1}`).join("\n");
    const out = parseNumbered(serverClip(full, 1500));
    expect(out?.clipped).toBe(true);
    expect(out?.lines[0]).toEqual({ no: 1, text: "line 1" });
    expect(out?.lines.every((l, i) => l.no === i + 1)).toBe(true);
    expect(parseNumbered("     1\tok\n    …")).toEqual({ lines: [{ no: 1, text: "ok" }], note: null, clipped: true });
  });
});

describe("tool view registry", () => {
  it("binds a view for known tools with readable input", () => {
    expect(toolView("shell", '{"command": "ls"}')?.preview).toBe("ls");
    expect(toolView("read", JSON.stringify({ path: "/a/b.rs" }))?.preview).toBe("/a/b.rs");
  });

  it("keeps the generic row for unknown tools and unreadable input", () => {
    expect(toolView("use_github", '{"rest_method": "POST"}')).toBeNull();
    expect(toolView("toString", '{"command": "ls"}')).toBeNull(); // not an inherited key
    expect(toolView("shell", '{"command": "cd /x && l')).toBeNull(); // still streaming
    expect(toolView("edit", JSON.stringify({ path: "/a", old_str: "x" }))).toBeNull(); // no new_str
  });
});

describe("shell", () => {
  const heredoc =
    "cd /mnt/workspace/harness-sdk && python3 - <<'EOF'\np='harness-rs/strands-harness/src/models.rs'\n" +
    "s=open(p).read()\n" +
    "x".repeat(PREVIEW_SOURCE_MAX * 2) +
    "\nEOF\ncargo fmt";

  it("splits a leading cd && into the directory", () => {
    expect(splitLeadingCd("cd /mnt/w && cargo fmt && cargo clippy")).toEqual({ cwd: "/mnt/w", command: "cargo fmt && cargo clippy" });
    expect(splitLeadingCd("  cd 'my dir' && ls")).toEqual({ cwd: "my dir", command: "ls" });
    expect(splitLeadingCd('cd "a b" && ls')).toEqual({ cwd: "a b", command: "ls" });
  });

  it("leaves commands without a plain leading cd && alone", () => {
    for (const c of ["git status", "cd /x; ls", "cd /x", "cd /x && ", "echo hi && cd /x && ls", "cd $(pwd) && ls", "cd $HOME && ls", 'cd "$D" && ls']) {
      expect(splitLeadingCd(c)).toEqual({ cwd: null, command: c });
    }
  });

  it("leaves a dir the shell would expand or read as an option in the command", () => {
    for (const c of ["cd - && pwd", "cd '-' && pwd", "cd -P /x && ls", "cd /tmp/* && ls", "cd /x/{a,b} && ls", "cd /x/[ab] && ls", "cd /x? && ls"]) {
      expect(splitLeadingCd(c)).toEqual({ cwd: null, command: c });
    }
    expect(splitLeadingCd("cd ~/src && ls")).toEqual({ cwd: "~/src", command: "ls" });
    expect(splitLeadingCd("cd /a-b/c-d && ls")).toEqual({ cwd: "/a-b/c-d", command: "ls" });
  });

  it("parses a call past the 2 KB preview window, keeping real newlines", () => {
    const call = parseShellCall(JSON.stringify({ command: heredoc, timeout: 300 }));
    expect(call?.cwd).toBe("/mnt/workspace/harness-sdk");
    expect(call?.command.startsWith("python3 - <<'EOF'\np='harness-rs/")).toBe(true);
    expect(call?.command.endsWith("\nEOF\ncargo fmt")).toBe(true);
    expect(call?.extra).toEqual(["timeout: 300"]);
    expect(previewShell(call!)).toBe("python3 · p='harness-rs/strands-harness/src/models.rs' …");
  });

  it("previews a heredoc as the program and the script's first line", () => {
    const p = (command: string) => previewShell({ cwd: null, command, extra: [], clipped: false });
    expect(p("python3 - <<'EOF'\n\n  import re\nprint(1)\nEOF")).toBe("python3 · import re …");
    expect(p('cat <<"EOF" > out.txt\nhello\nEOF')).toBe("cat > out.txt · hello");
    expect(p("bash <<-END\n\techo hi\n\tEND\nls")).toBe("bash · echo hi …"); // the command after the terminator counts as more
    expect(p("python3 - <<EOF\nonly\n")).toBe("python3 · only"); // no terminator
    expect(p("cat <<'EOF'\nEOF")).toBe("cat <<'EOF' …"); // empty script: nothing better to show
    expect(p("echo '<<EOF' && ls")).toBe("echo '<<EOF' && ls"); // no space before <<: not a heredoc here
  });

  it("refuses partial, mis-shaped and oversized input", () => {
    expect(parseShellCall('{"command": "cd /x && l')).toBeNull();
    expect(parseShellCall('{"cmd": "ls"}')).toBeNull();
    expect(parseShellCall("ls -la")).toBeNull();
    expect(parseShellCall(JSON.stringify({ command: "x".repeat(TOOL_PARSE_MAX) }))).toBeNull();
  });

  it("previews a one-line command as is and clips a long one", () => {
    expect(previewShell({ cwd: null, command: "  git   log -3 ", extra: [], clipped: false })).toBe("git log -3");
    expect(previewShell({ cwd: null, command: "y".repeat(200), extra: [], clipped: false }, 10)).toBe("yyyyyyyyy…");
  });

  it("parses a result into output, error and exit code", () => {
    expect(parseShellResult('{"output": "ok\\n", "error": "", "exit_code": 0}')).toEqual({ output: "ok\n", error: "", exitCode: 0, clipped: false });
    expect(parseShellResult('{"output": "", "error": "boom", "exit_code": 2}')).toEqual({ output: "", error: "boom", exitCode: 2, clipped: false });
    expect(parseShellResult('{"output": "x"}')).toEqual({ output: "x", error: "", exitCode: null, clipped: false });
    expect(parseShellResult('{"exit_code": 3}')).toEqual({ output: "", error: "", exitCode: 3, clipped: false });
    expect(parseShellResult("plain text")).toBeNull();
    expect(parseShellResult('{"status": "ok"}')).toBeNull();
  });
});

describe("shared parsing", () => {
  it("clips a path from the left at a slash, keeping the file name", () => {
    expect(shortPath("/a/b.rs")).toBe("/a/b.rs");
    expect(shortPath(FILE, 40)).toBe("…/strands-harness/src/models.rs");
    expect(shortPath("/" + "x".repeat(60) + ".rs", 20)).toBe("…" + "x".repeat(16) + ".rs");
  });

  it("counts lines like an editor", () => {
    expect([lineCount(""), lineCount("a"), lineCount("a\n"), lineCount("a\nb"), lineCount("a\nb\n")]).toEqual([0, 1, 1, 2, 2]);
  });

  it("clips code by chars and by lines, keeping the start of a huge line", () => {
    const t = (text: string) => ({ text });
    expect(clipLines([t("x".repeat(100))], 10)).toEqual({ shown: [t("x".repeat(10))], cut: 0, clipped: true });
    expect(clipLines([t("abc"), t("defgh"), t("ij")], 6)).toEqual({ shown: [t("abc"), t("de")], cut: 1, clipped: true });
    expect(clipLines([t("abc"), t("d")], 4)).toEqual({ shown: [t("abc")], cut: 1, clipped: false }); // no room left
    const empty = Array.from({ length: 100_000 }, () => t(""));
    const out = clipLines(empty, 32 * 1024);
    expect(out.shown).toHaveLength(CODE_MAX_LINES);
    expect(out.cut).toBe(100_000 - CODE_MAX_LINES);
    expect(clipLines([t("a"), t("b")], 100)).toEqual({ shown: [t("a"), t("b")], cut: 0, clipped: false });
  });
});

describe("read", () => {
  it("parses the call and names the range", () => {
    const call = parseReadCall(JSON.stringify({ offset: 762, limit: 28, path: FILE }));
    expect(call).toEqual({ path: FILE, offset: 762, limit: 28, extra: [] });
    expect(previewRead(call!)).toBe("…/harness-sdk/harness-rs/strands-harness/src/models.rs · lines 762–789");
    expect(readRange({ offset: 10 })).toBe("from line 10");
    expect(readRange({ limit: 50 })).toBe("first 50 lines");
    expect(readRange({ offset: 1 })).toBe("");
    expect(parseReadCall('{"offset": 1}')).toBeNull();
    expect(parseReadCall('{"path": ""}')).toBeNull();
  });

  it("parses numbered output and its window note", () => {
    const text = "   762\tstruct A {\n   763\t\tx: u8,\n   764\t}\n[Showing lines 762-764 of 1204. Use offset/limit to read more.]";
    expect(parseNumbered(text)).toEqual({
      lines: [
        { no: 762, text: "struct A {" },
        { no: 763, text: "\tx: u8," },
        { no: 764, text: "}" },
      ],
      note: "[Showing lines 762-764 of 1204. Use offset/limit to read more.]",
      clipped: false,
    });
    expect(parseNumbered("     1\tonly")).toEqual({ lines: [{ no: 1, text: "only" }], note: null, clipped: false });
  });

  it("leaves text that is not numbered file lines alone", () => {
    expect(parseNumbered("[File has 12 lines; offset 40 is past the end.]")).toBeNull();
    expect(parseNumbered("FileNotFoundError: /x")).toBeNull();
    expect(parseNumbered("     1\tok\nnot numbered")).toBeNull();
    expect(parseNumbered("     1 no tab")).toBeNull();
    expect(parseNumbered("     1\tcrlf\r\n     2\tend\r")).toEqual({
      lines: [
        { no: 1, text: "crlf\r" },
        { no: 2, text: "end\r" },
      ],
      note: null,
      clipped: false,
    });
    expect(parseNumbered(undefined)).toBeNull();
    expect(parseNumbered("     1\t" + "x".repeat(TOOL_PARSE_MAX))).toBeNull(); // left to the clipped generic block
  });

  it("names offset 0 and 1 as the start of the file", () => {
    expect(readRange({ offset: 0, limit: 20 })).toBe("first 20 lines");
    expect(readRange({ offset: 0 })).toBe("");
  });
});

describe("write", () => {
  it("parses the call and counts its lines", () => {
    const call = parseWriteCall(JSON.stringify({ path: "/w/notes.md", content: "# Title\n\nBody\n" }));
    expect(call).toEqual({ path: "/w/notes.md", content: "# Title\n\nBody\n", extra: [], clipped: false });
    expect(previewWrite(call!)).toBe("/w/notes.md · 3 lines");
    expect(previewWrite({ path: "/e", content: "", extra: [], clipped: false })).toBe("/e · 0 lines");
    expect(parseWriteCall(JSON.stringify({ path: "/w" }))).toBeNull();
  });
});

describe("edit", () => {
  it("turns old_str → new_str into context, removed and added lines", () => {
    const call = parseEditCall(
      JSON.stringify({ path: FILE, old_str: "fn a() {\n    old();\n}", new_str: "fn a() {\n    new();\n    more();\n}" }),
    );
    expect(editDiff({ oldStr: call!.oldStr, newStr: call!.newStr! })).toEqual([
      { type: "ctx", text: "fn a() {" },
      { type: "del", text: "    old();" },
      { type: "add", text: "    new();" },
      { type: "add", text: "    more();" },
      { type: "ctx", text: "}" },
    ]);
    expect(previewEdit(call!)).toBe("…/harness-sdk/harness-rs/strands-harness/src/models.rs · −1 +2");
  });

  it("treats an empty side as no lines and a shared trailing newline as no line", () => {
    expect(editDiff({ oldStr: "", newStr: "x" })).toEqual([{ type: "add", text: "x" }]);
    expect(editDiff({ oldStr: "x\n", newStr: "" })).toEqual([{ type: "del", text: "x" }]);
    expect(editDiff({ oldStr: "a\n", newStr: "b\n" })).toEqual([
      { type: "del", text: "a" },
      { type: "add", text: "b" },
    ]);
    expect(editCounts({ oldStr: "a", newStr: "a\n" })).toEqual({ del: 0, add: 1 }); // only a newline added
    expect(editCounts({ oldStr: "a\n", newStr: "a" })).toEqual({ del: 1, add: 0 });
    expect(splitLines("")).toEqual([]);
    expect(splitLines("a\n\n")).toEqual(["a", ""]);
  });

  it("keeps only a few context lines, so a long shared prefix can't hide the change", () => {
    const same = Array.from({ length: 7000 }, (_, i) => `same ${i}`).join("\n");
    const lines = editDiff({ oldStr: `${same}\nold\ntail`, newStr: `${same}\nnew\ntail` });
    expect(lines[0]).toEqual({ type: "hunk", text: `… ${7000 - EDIT_CONTEXT_LINES} unchanged lines` });
    expect(lines.slice(1, 1 + EDIT_CONTEXT_LINES).map((l) => l.text)).toEqual(["same 6997", "same 6998", "same 6999"]);
    expect(lines.slice(-3)).toEqual([
      { type: "del", text: "old" },
      { type: "add", text: "new" },
      { type: "ctx", text: "tail" },
    ]);
    const tail = Array.from({ length: 5 }, (_, i) => `t${i}`).join("\n");
    const short = editDiff({ oldStr: `a\n${tail}`, newStr: `b\n${tail}` });
    expect(short[short.length - 1]).toEqual({ type: "hunk", text: "… 2 unchanged lines" });
  });

  it("handles a one-line edit, a pure insert and a pure delete", () => {
    expect(editDiff({ oldStr: "a", newStr: "b" })).toEqual([
      { type: "del", text: "a" },
      { type: "add", text: "b" },
    ]);
    expect(editCounts({ oldStr: "a\nc", newStr: "a\nb\nc" })).toEqual({ del: 0, add: 1 });
    expect(editCounts({ oldStr: "a\nb\nc", newStr: "a\nc" })).toEqual({ del: 1, add: 0 });
    expect(editCounts({ oldStr: "x\nx", newStr: "x" })).toEqual({ del: 1, add: 0 }); // prefix and suffix never overlap
  });
});
