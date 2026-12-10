import { renderToString } from "react-dom/server";
import { MantineProvider } from "@mantine/core";
import { describe, expect, it } from "vitest";
import type { PendingAttachment } from "../lib/attachments";
import { ComposerAttachments, DropOverlay, SentAttachments } from "./Attachments";

const wrap = (node: React.ReactNode) => renderToString(<MantineProvider>{node}</MantineProvider>);

const item = (over: Partial<PendingAttachment>): PendingAttachment => ({
  localId: 1,
  name: "report.pdf",
  size: 2048,
  contentType: "application/pdf",
  status: "done",
  progress: 1,
  ...over,
});

describe("ComposerAttachments", () => {
  it("renders nothing without files", () => {
    expect(wrap(<ComposerAttachments items={[]} onRemove={() => {}} />)).not.toContain("Attached files");
  });

  it("shows a finished file's name and size with a labeled remove button", () => {
    const html = wrap(<ComposerAttachments items={[item({})]} onRemove={() => {}} />);
    expect(html).toContain("report.pdf");
    expect(html).toContain("2.0 KB");
    expect(html).toContain('aria-label="Remove report.pdf"');
    expect(html).toContain('aria-label="Attached files"');
  });

  it("shows upload progress", () => {
    const html = wrap(<ComposerAttachments items={[item({ status: "uploading", progress: 0.4 })]} onRemove={() => {}} />);
    expect(html).toContain("40%");
    expect(html).toContain('aria-label="Uploading report.pdf"');
  });

  it("announces a failed upload's reason", () => {
    const html = wrap(<ComposerAttachments items={[item({ status: "error", error: "upload failed (403)" })]} onRemove={() => {}} />);
    expect(html).toContain('role="alert"');
    expect(html).toContain("upload failed (403)");
  });

  it("escapes a file name instead of rendering it as markup", () => {
    expect(wrap(<ComposerAttachments items={[item({ name: "<img src=x onerror=alert(1)>" })]} onRemove={() => {}} />)).not.toContain("<img");
  });
});

describe("SentAttachments and DropOverlay", () => {
  it("lists a sent message's files", () => {
    const html = wrap(
      <SentAttachments items={[{ uploadId: "a".repeat(32), name: "log.txt", size: 12, contentType: "text/plain" }]} />,
    );
    expect(html).toContain("log.txt");
    expect(html).toContain("12 B");
  });

  it("tells the user where to drop", () => {
    expect(wrap(<DropOverlay />)).toContain("Drop files to attach");
  });
});
