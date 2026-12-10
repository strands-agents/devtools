/**
 * Chat attachments in the composer: the limits, the checks a file passes before it uploads, and the
 * upload itself (presign, then POST straight to the session bucket). The limits mirror
 * `strandly.core.uploads` (tests/test_infra_constants_sync.py pins them); the server enforces them.
 */
import type { ChatAttachment, PortalApi } from "../api/types";
import { ApiError } from "../api/errors";

export const MAX_UPLOAD_BYTES = 10 * 1024 * 1024;
export const MAX_ATTACHMENTS_PER_MESSAGE = 10;
export const MAX_ATTACHMENT_BYTES_PER_MESSAGE = 25 * 1024 * 1024;

/** One file in the composer, from pick to upload. */
export interface PendingAttachment {
  localId: number;
  name: string;
  size: number;
  contentType: string;
  status: "uploading" | "done" | "error";
  /** 0..1 while uploading. */
  progress: number;
  error?: string;
  /** Set once the upload finished: what the message sends. */
  attachment?: ChatAttachment;
}

export function formatBytes(n: number): string {
  if (n < 1024) return `${n} B`;
  if (n < 1024 * 1024) return `${(n / 1024).toFixed(1)} KB`;
  return `${(n / (1024 * 1024)).toFixed(1)} MB`;
}

// The server's MIME rule (`strandly.core.uploads.content_type_of`): bare `type/subtype`, each part
// at most 64 characters.
const TOKEN = "[a-z0-9][a-z0-9!#$&^_.+-]{0,63}";
const CONTENT_TYPE = new RegExp(`^${TOKEN}/${TOKEN}$`);

/** A browser File's type as the API takes it: bare `type/subtype`, else octet-stream. */
export function contentTypeOf(type: string): string {
  const bare = type.split(";")[0].trim().toLowerCase();
  return CONTENT_TYPE.test(bare) ? bare : "application/octet-stream";
}

/**
 * Which of `files` fit beside the attachments already in the composer: each within the per-file
 * size, and the message within its count and total. The rest come back with the reason.
 */
export function checkFiles(
  current: Pick<PendingAttachment, "size" | "status">[],
  files: { name: string; size: number }[],
): { accepted: number[]; rejected: { name: string; reason: string }[] } {
  const kept = current.filter((a) => a.status !== "error");
  let count = kept.length;
  let total = kept.reduce((sum, a) => sum + a.size, 0);
  const accepted: number[] = [];
  const rejected: { name: string; reason: string }[] = [];
  files.forEach((f, i) => {
    let reason: string | undefined;
    if (f.size === 0) reason = "it is empty";
    else if (f.size > MAX_UPLOAD_BYTES) reason = `it is over ${formatBytes(MAX_UPLOAD_BYTES)}`;
    else if (count >= MAX_ATTACHMENTS_PER_MESSAGE) reason = `a message takes at most ${MAX_ATTACHMENTS_PER_MESSAGE} files`;
    else if (total + f.size > MAX_ATTACHMENT_BYTES_PER_MESSAGE)
      reason = `a message takes at most ${formatBytes(MAX_ATTACHMENT_BYTES_PER_MESSAGE)} of files`;
    if (reason) {
      rejected.push({ name: f.name, reason });
      return;
    }
    accepted.push(i);
    count += 1;
    total += f.size;
  });
  return { accepted, rejected };
}

/** Whether the message can go: no upload still running and none failed (remove those first). */
export function attachmentsReady(pending: Pick<PendingAttachment, "status">[]): boolean {
  return pending.every((a) => a.status === "done");
}

/**
 * Upload one file or recorded blob for `sessionId` and resolve to what a chat message carries.
 * `name` is the file name to ask for; the server returns the sanitized one.
 */
export async function uploadAttachment(
  api: Pick<PortalApi, "createUpload" | "uploadFile">,
  sessionId: string,
  file: Blob,
  name: string,
  onProgress?: (fraction: number) => void,
  signal?: AbortSignal,
): Promise<ChatAttachment> {
  const ticket = await api.createUpload(sessionId, { name, size: file.size, contentType: contentTypeOf(file.type) });
  await api.uploadFile(ticket, file, onProgress, signal);
  return { uploadId: ticket.uploadId, name: ticket.name, size: ticket.size, contentType: ticket.contentType };
}

/**
 * The composer's attachments for one session: `add` checks files and uploads each at once,
 * `remove` cancels one, `take` hands over the finished ones, `dispose` cancels everything.
 * `onChange` fires on every visible change (progress in whole percents).
 */
export class AttachmentQueue {
  pending: PendingAttachment[] = [];
  notice: string | null = null;
  private nextId = 0;
  private readonly uploads = new Map<number, AbortController>();

  constructor(
    private readonly api: Pick<PortalApi, "createUpload" | "uploadFile">,
    private readonly sessionId: string,
    private readonly onChange: () => void,
  ) {}

  add(files: File[]): void {
    const { accepted, rejected } = checkFiles(this.pending, files);
    this.notice = rejected.length ? "Not attached: " + rejected.map((r) => `${r.name} (${r.reason})`).join(", ") : null;
    for (const i of accepted) void this.upload(files[i]);
    this.onChange();
  }

  /**
   * Attach a voice recording: checked and uploaded like a file, marked `source: "voice"`. Resolves
   * to the uploaded attachment, or `null` when it was refused, failed, or removed.
   */
  addRecording(file: File): Promise<ChatAttachment | null> {
    const { rejected } = checkFiles(this.pending, [file]);
    this.notice = rejected.length ? `Recording not attached (${rejected[0].reason})` : null;
    const uploaded = rejected.length ? Promise.resolve(null) : this.upload(file, "voice");
    this.onChange();
    return uploaded;
  }

  private upload(file: File, source?: "voice"): Promise<ChatAttachment | null> {
    const localId = ++this.nextId;
    this.pending = [
      ...this.pending,
      { localId, name: file.name, size: file.size, contentType: contentTypeOf(file.type), status: "uploading", progress: 0 },
    ];
    const upload = new AbortController();
    this.uploads.set(localId, upload);
    const onProgress = (progress: number) => {
      const item = this.pending.find((a) => a.localId === localId);
      if (item && Math.floor(progress * 100) !== Math.floor(item.progress * 100)) this.patch(localId, { progress });
    };
    return uploadAttachment(this.api, this.sessionId, file, file.name, onProgress, upload.signal)
      .then((uploaded) => {
        const attachment = source ? { ...uploaded, source } : uploaded;
        this.patch(localId, { status: "done", progress: 1, name: attachment.name, attachment });
        return this.pending.some((a) => a.localId === localId) ? attachment : null;
      })
      .catch((e: unknown) => {
        if (upload.signal.aborted) return null;
        const reason =
          e instanceof ApiError ? (e.serverError ?? `upload failed (${e.status})`) : e instanceof Error ? e.message : String(e);
        this.patch(localId, { status: "error", error: reason });
        return null;
      })
      .finally(() => this.uploads.delete(localId));
  }

  remove(localId: number): void {
    this.uploads.get(localId)?.abort();
    this.pending = this.pending.filter((a) => a.localId !== localId);
    this.onChange();
  }

  take(): ChatAttachment[] {
    const done = this.pending.flatMap((a) => (a.attachment ? [a.attachment] : []));
    this.pending = [];
    this.notice = null;
    this.onChange();
    return done;
  }

  dispose(): void {
    for (const upload of this.uploads.values()) upload.abort();
    this.uploads.clear();
    this.pending = [];
    this.notice = null;
  }

  private patch(localId: number, change: Partial<PendingAttachment>): void {
    if (!this.pending.some((a) => a.localId === localId)) return;
    this.pending = this.pending.map((a) => (a.localId === localId ? { ...a, ...change } : a));
    this.onChange();
  }
}
