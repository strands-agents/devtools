import { describe, expect, it, vi } from "vitest";
import type { UploadTicket } from "../api/types";
import {
  AttachmentQueue,
  attachmentsReady,
  checkFiles,
  contentTypeOf,
  formatBytes,
  MAX_ATTACHMENTS_PER_MESSAGE,
  MAX_ATTACHMENT_BYTES_PER_MESSAGE,
  MAX_UPLOAD_BYTES,
  uploadAttachment,
} from "./attachments";

const MB = 1024 * 1024;
const done = (size: number) => ({ size, status: "done" as const });

describe("checkFiles", () => {
  it("accepts files within the limits", () => {
    expect(checkFiles([], [{ name: "a.txt", size: 10 }, { name: "b.png", size: MAX_UPLOAD_BYTES }])).toEqual({
      accepted: [0, 1],
      rejected: [],
    });
  });

  it("refuses an empty file and one over the per-file size", () => {
    const { accepted, rejected } = checkFiles([], [
      { name: "empty", size: 0 },
      { name: "huge.iso", size: MAX_UPLOAD_BYTES + 1 },
    ]);
    expect(accepted).toEqual([]);
    expect(rejected).toEqual([
      { name: "empty", reason: "it is empty" },
      { name: "huge.iso", reason: "it is over 10.0 MB" },
    ]);
  });

  it("stops at the per-message count, counting what is already attached", () => {
    const current = Array.from({ length: MAX_ATTACHMENTS_PER_MESSAGE - 1 }, () => done(1));
    const { accepted, rejected } = checkFiles(current, [{ name: "a", size: 1 }, { name: "b", size: 1 }]);
    expect(accepted).toEqual([0]);
    expect(rejected[0]).toEqual({ name: "b", reason: `a message takes at most ${MAX_ATTACHMENTS_PER_MESSAGE} files` });
  });

  it("stops at the per-message total and ignores failed uploads", () => {
    const current = [done(MAX_ATTACHMENT_BYTES_PER_MESSAGE - 8 * MB), { size: 8 * MB, status: "error" as const }];
    const { accepted, rejected } = checkFiles(current, [{ name: "fits", size: 8 * MB }, { name: "over", size: 1 }]);
    expect(accepted).toEqual([0]);
    expect(rejected.map((r) => r.name)).toEqual(["over"]);
  });
});

describe("attachmentsReady", () => {
  it("waits for every upload and refuses failed ones", () => {
    expect(attachmentsReady([])).toBe(true);
    expect(attachmentsReady([{ status: "done" }])).toBe(true);
    expect(attachmentsReady([{ status: "done" }, { status: "uploading" }])).toBe(false);
    expect(attachmentsReady([{ status: "error" }])).toBe(false);
  });
});

describe("formatting", () => {
  it("formats sizes and content types", () => {
    expect([formatBytes(12), formatBytes(2048), formatBytes(3 * MB)]).toEqual(["12 B", "2.0 KB", "3.0 MB"]);
    expect(contentTypeOf("")).toBe("application/octet-stream");
    expect(contentTypeOf("Text/Plain; charset=utf-8")).toBe("text/plain");
    // What the server would refuse goes as octet-stream rather than failing the presign.
    expect(contentTypeOf("application/x-" + "a".repeat(70))).toBe("application/octet-stream");
    expect(contentTypeOf("weird")).toBe("application/octet-stream");
    expect(contentTypeOf("a/b/c")).toBe("application/octet-stream");
  });
});

describe("uploadAttachment", () => {
  it("presigns, uploads, and returns the server's sanitized name", async () => {
    const ticket: UploadTicket = {
      uploadId: "a".repeat(32),
      name: "notes_v2.txt",
      size: 5,
      contentType: "text/plain",
      key: "uploads/s/x/notes_v2.txt",
      url: "https://bucket.s3.us-west-2.amazonaws.com/",
      fields: { key: "uploads/s/x/notes_v2.txt" },
    };
    const api = { createUpload: vi.fn(async () => ticket), uploadFile: vi.fn(async () => {}) };
    const blob = new Blob(["hello"], { type: "text/plain" });
    const out = await uploadAttachment(api, "portal-a", blob, "notes/v2.txt");
    expect(api.createUpload).toHaveBeenCalledWith("portal-a", { name: "notes/v2.txt", size: 5, contentType: "text/plain" });
    expect(api.uploadFile).toHaveBeenCalledWith(ticket, blob, undefined, undefined);
    expect(out).toEqual({ uploadId: ticket.uploadId, name: "notes_v2.txt", size: 5, contentType: "text/plain" });
  });

  it("does not send the file when the presign is refused", async () => {
    const api = { createUpload: vi.fn(async () => Promise.reject(new Error("413"))), uploadFile: vi.fn() };
    await expect(uploadAttachment(api, "s", new Blob(["x"]), "x")).rejects.toThrow("413");
    expect(api.uploadFile).not.toHaveBeenCalled();
  });
});

describe("AttachmentQueue", () => {
  const file = (name: string, size = 3) => new File(["x".repeat(size)], name, { type: "text/plain" });
  function fakeApi() {
    const uploads: { resolve: () => void; reject: (e: Error) => void; progress?: (f: number) => void; signal?: AbortSignal }[] = [];
    const api = {
      createUpload: vi.fn(async (_s: string, f: { name: string; size: number; contentType: string }): Promise<UploadTicket> => ({
        ...f,
        uploadId: "a".repeat(32),
        name: f.name.replace("/", "_"),
        key: "k",
        url: "u",
        fields: {},
      })),
      uploadFile: vi.fn(
        (_t: UploadTicket, _f: Blob, progress?: (f: number) => void, signal?: AbortSignal) =>
          new Promise<void>((resolve, reject) => {
            uploads.push({ resolve, reject, progress, signal });
            signal?.addEventListener("abort", () => reject(new DOMException("Upload cancelled", "AbortError")));
          }),
      ),
    };
    return { api, uploads };
  }
  const flush = () => new Promise((r) => setTimeout(r, 0));

  it("uploads each file, reports whole-percent progress, and hands over only finished ones", async () => {
    const { api, uploads } = fakeApi();
    const onChange = vi.fn();
    const q = new AttachmentQueue(api, "portal-a", onChange);
    q.add([file("a.txt"), file("b.txt")]);
    expect(q.pending.map((a) => a.status)).toEqual(["uploading", "uploading"]);
    await flush();
    expect(uploads).toHaveLength(2);
    const before = onChange.mock.calls.length;
    uploads[0].progress?.(0.501);
    uploads[0].progress?.(0.505); // same whole percent: no re-render
    expect(onChange.mock.calls.length).toBe(before + 1);
    expect(attachmentsReady(q.pending)).toBe(false);
    uploads[0].resolve();
    await flush();
    expect(q.take().map((a) => a.name)).toEqual(["a.txt"]);
    expect(q.pending).toEqual([]);
  });

  it("counts files added moments apart against the per-message cap", () => {
    const { api } = fakeApi();
    const q = new AttachmentQueue(api, "s", () => {});
    q.add(Array.from({ length: MAX_ATTACHMENTS_PER_MESSAGE }, (_, i) => file(`${i}.txt`)));
    q.add([file("one-too-many.txt")]);
    expect(q.pending).toHaveLength(MAX_ATTACHMENTS_PER_MESSAGE);
    expect(q.notice).toContain("one-too-many.txt");
  });

  it("shows why a file is refused or fails, and blocks sending until it is removed", async () => {
    const { api, uploads } = fakeApi();
    const q = new AttachmentQueue(api, "s", () => {});
    q.add([file("big.iso", 0), file("a.txt")]);
    expect(q.notice).toBe("Not attached: big.iso (it is empty)");
    await flush();
    uploads[0].reject(new Error("upload failed (403 AccessDenied)"));
    await flush();
    expect(q.pending[0]).toMatchObject({ status: "error", error: "upload failed (403 AccessDenied)" });
    expect(attachmentsReady(q.pending)).toBe(false);
    q.remove(q.pending[0].localId);
    expect(attachmentsReady(q.pending)).toBe(true);
  });

  it("attaches a recording marked voice and resolves to it", async () => {
    const { api, uploads } = fakeApi();
    const q = new AttachmentQueue(api, "s", () => {});
    const recording = q.addRecording(new File(["ogg"], "voice.webm", { type: "audio/webm;codecs=opus" }));
    await flush();
    uploads[0].resolve();
    await expect(recording).resolves.toMatchObject({ name: "voice.webm", contentType: "audio/webm", source: "voice" });
    expect(q.take()).toEqual([expect.objectContaining({ source: "voice" })]);
  });

  it("resolves a refused, failed or removed recording to null", async () => {
    const { api, uploads } = fakeApi();
    const q = new AttachmentQueue(api, "s", () => {});
    await expect(q.addRecording(new File([], "voice.webm", { type: "audio/webm" }))).resolves.toBeNull();
    expect(q.notice).toBe("Recording not attached (it is empty)");
    const failed = q.addRecording(new File(["x"], "voice.webm", { type: "audio/webm" }));
    await flush();
    uploads[0].reject(new Error("upload failed (403)"));
    await expect(failed).resolves.toBeNull();
    const removed = q.addRecording(new File(["x"], "voice.webm", { type: "audio/webm" }));
    await flush();
    q.remove(q.pending[1].localId);
    await expect(removed).resolves.toBeNull();
  });

  it("remove and dispose cancel uploads without leaving an error behind", async () => {
    const { api, uploads } = fakeApi();
    const q = new AttachmentQueue(api, "s", () => {});
    q.add([file("a.txt"), file("b.txt")]);
    await flush();
    q.remove(q.pending[0].localId);
    expect(uploads[0].signal?.aborted).toBe(true);
    q.dispose();
    expect(uploads[1].signal?.aborted).toBe(true);
    await flush();
    expect(q.pending).toEqual([]);
  });
});
