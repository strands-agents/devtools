import { describe, expect, it, vi } from "vitest";
import type { PortalApi, UploadTicket } from "../api/types";
import { AttachmentQueue } from "./attachments";
import { formatDuration, MAX_RECORDING_SECONDS, pickRecordingType, recordingName, VoiceRecorder, type RecorderEnv } from "./voice";

const flush = () => new Promise((r) => setTimeout(r, 0));

/**
 * A MediaRecorder stand-in: `start` records, `stop` emits one chunk then `onstop` (at once, or on
 * `fireStop()` when `FakeRecorder.async`, as a real browser does).
 */
class FakeRecorder {
  static supported = ["audio/webm;codecs=opus", "audio/webm"];
  static last: FakeRecorder | null = null;
  static async = false;
  static failStart = false;
  static isTypeSupported = (t: string) => FakeRecorder.supported.includes(t);
  static count = 0;
  state: "inactive" | "recording" = "inactive";
  mimeType: string;
  bits?: number;
  data = `take-${++FakeRecorder.count}`;
  ondataavailable: ((e: { data: Blob }) => void) | null = null;
  onstop: (() => void) | null = null;
  constructor(_stream: MediaStream, options?: MediaRecorderOptions) {
    this.mimeType = options?.mimeType ?? "";
    this.bits = options?.audioBitsPerSecond;
    FakeRecorder.last = this;
  }
  start() {
    if (FakeRecorder.failStart) throw new DOMException("ended", "InvalidStateError");
    this.state = "recording";
  }
  stop() {
    this.state = "inactive";
    if (!FakeRecorder.async) this.fireStop();
  }
  fireStop() {
    this.ondataavailable?.({ data: new Blob([this.data], { type: this.mimeType }) });
    this.onstop?.();
  }
}

function env(over: Partial<RecorderEnv> = {}) {
  const track = { stop: vi.fn() };
  const clock = { now: 0, tick: null as null | (() => void) };
  const e: RecorderEnv = {
    getUserMedia: vi.fn(async () => ({ getTracks: () => [track] }) as unknown as MediaStream),
    MediaRecorder: FakeRecorder as unknown as RecorderEnv["MediaRecorder"],
    now: () => clock.now,
    setInterval: (fn) => {
      clock.tick = fn;
      return 1;
    },
    clearInterval: () => {
      clock.tick = null;
    },
    ...over,
  };
  return { env: e, track, clock };
}

describe("recording helpers", () => {
  it("prefers Opus in WebM and falls back to what the browser has", () => {
    expect(pickRecordingType(() => true)).toBe("audio/webm;codecs=opus");
    expect(pickRecordingType((t) => t === "audio/mp4")).toBe("audio/mp4"); // Safari
    expect(pickRecordingType(() => false)).toBe("");
  });

  it("names the recording by type and time", () => {
    const at = new Date(2030, 0, 2, 9, 5, 7);
    expect(recordingName("audio/webm;codecs=opus", at)).toBe("voice-message-20300102-090507.webm");
    expect(recordingName("audio/mp4", at)).toBe("voice-message-20300102-090507.m4a");
    expect(formatDuration(65)).toBe("1:05");
    expect(MAX_RECORDING_SECONDS).toBe(300);
  });
});

describe("VoiceRecorder", () => {
  it("records, ticks the timer, and hands over a typed file on stop", async () => {
    const { env: e, track, clock } = env();
    const recorded = vi.fn();
    const r = new VoiceRecorder(e, () => {}, recorded);
    expect(r.supported).toBe(true);
    await r.start();
    expect(r.state).toEqual({ phase: "recording", seconds: 0 });
    expect(FakeRecorder.last?.mimeType).toBe("audio/webm;codecs=opus");
    expect(FakeRecorder.last?.bits).toBe(64_000);
    clock.now = 42_500;
    clock.tick?.();
    expect(r.state).toEqual({ phase: "recording", seconds: 42 });
    r.stop();
    expect(r.state).toEqual({ phase: "idle" });
    const file: File = recorded.mock.calls[0][0];
    expect(file.type).toBe("audio/webm");
    expect(file.name).toMatch(/^voice-message-\d{8}-\d{6}\.webm$/);
    expect(track.stop).toHaveBeenCalled(); // the microphone is released
    expect(clock.tick).toBeNull();
  });

  it("stops by itself at the maximum duration", async () => {
    const { env: e, clock } = env();
    const recorded = vi.fn();
    const r = new VoiceRecorder(e, () => {}, recorded);
    await r.start();
    clock.now = MAX_RECORDING_SECONDS * 1000;
    clock.tick?.();
    expect(recorded).toHaveBeenCalledTimes(1);
    expect(r.state.phase).toBe("idle");
  });

  it("cancel discards the recording and releases the microphone", async () => {
    const { env: e, track } = env();
    const recorded = vi.fn();
    const r = new VoiceRecorder(e, () => {}, recorded);
    await r.start();
    r.cancel();
    expect(recorded).not.toHaveBeenCalled();
    expect(track.stop).toHaveBeenCalled();
    expect(r.state).toEqual({ phase: "idle" });
  });

  it("Escape in the composer cancels a recording, and is left alone otherwise", async () => {
    const { env: e, track } = env();
    const recorded = vi.fn();
    const r = new VoiceRecorder(e, () => {}, recorded);
    expect(r.escape()).toBe(false); // idle: another handler may want the key
    await r.start();
    expect(r.escape()).toBe(true);
    expect(r.state).toEqual({ phase: "idle" });
    expect(recorded).not.toHaveBeenCalled();
    expect(track.stop).toHaveBeenCalled();
  });

  it("a cancelled take's late stop event neither breaks nor leaks into the next take", async () => {
    FakeRecorder.async = true;
    try {
      const { env: e } = env();
      const recorded = vi.fn();
      const r = new VoiceRecorder(e, () => {}, recorded);
      await r.start();
      const cancelled = FakeRecorder.last!;
      r.cancel();
      await r.start();
      const second = FakeRecorder.last!;
      r.stop();
      cancelled.fireStop(); // the discarded take's event, after the new take stopped
      expect(recorded).not.toHaveBeenCalled();
      second.fireStop();
      expect(recorded).toHaveBeenCalledTimes(1);
      expect(await (recorded.mock.calls[0][0] as File).text()).toBe(second.data);
      expect(r.state).toEqual({ phase: "idle" });
    } finally {
      FakeRecorder.async = false;
    }
  });

  it("a recorder that fails to start reports it and releases the microphone", async () => {
    FakeRecorder.failStart = true;
    try {
      const { env: e, track } = env();
      const r = new VoiceRecorder(e, () => {}, vi.fn());
      await r.start();
      expect(r.state).toEqual({ phase: "error", message: "The recording could not start." });
      expect(track.stop).toHaveBeenCalled();
    } finally {
      FakeRecorder.failStart = false;
    }
  });

  it("a cancel during the permission prompt never starts recording", async () => {
    let grant: (s: MediaStream) => void = () => {};
    const track = { stop: vi.fn() };
    const { env: e } = env({ getUserMedia: () => new Promise((resolve) => (grant = resolve)) });
    const r = new VoiceRecorder(e, () => {}, vi.fn());
    const started = r.start();
    expect(r.state.phase).toBe("starting");
    r.cancel();
    grant({ getTracks: () => [track] } as unknown as MediaStream);
    await started;
    expect(r.state.phase).toBe("idle");
    expect(track.stop).toHaveBeenCalled();
  });

  it("explains a denied permission, a missing microphone, and an unsupported browser", async () => {
    const denied = env({ getUserMedia: async () => Promise.reject(new DOMException("no", "NotAllowedError")) });
    const r1 = new VoiceRecorder(denied.env, () => {}, vi.fn());
    await r1.start();
    expect(r1.state).toMatchObject({ phase: "error", message: expect.stringContaining("Microphone access is blocked") });

    const none = env({ getUserMedia: async () => Promise.reject(new DOMException("no", "NotFoundError")) });
    const r2 = new VoiceRecorder(none.env, () => {}, vi.fn());
    await r2.start();
    expect(r2.state).toMatchObject({ message: "No microphone was found." });

    const old = env({ MediaRecorder: undefined });
    const r3 = new VoiceRecorder(old.env, () => {}, vi.fn());
    expect(r3.supported).toBe(false);
    await r3.start();
    expect(r3.state).toMatchObject({ phase: "error", message: expect.stringContaining("can't record audio") });
    r3.cancel();
    expect(r3.state).toEqual({ phase: "idle" });
  });

  it("uses the browser's default type when none of ours is supported (and still names the file)", async () => {
    FakeRecorder.supported = [];
    try {
      const { env: e } = env();
      const recorded = vi.fn();
      const r = new VoiceRecorder(e, () => {}, recorded);
      await r.start();
      expect(FakeRecorder.last?.mimeType).toBe("");
      r.stop();
      expect((recorded.mock.calls[0][0] as File).type).toBe("audio/webm");
    } finally {
      FakeRecorder.supported = ["audio/webm;codecs=opus", "audio/webm"];
    }
  });
});

describe("a recording in the composer", () => {
  function setup() {
    const api = {
      createUpload: vi.fn(async (_s: string, f: { name: string; size: number; contentType: string }): Promise<UploadTicket> => ({
        ...f,
        uploadId: "a".repeat(32),
        key: "k",
        url: "u",
        fields: {},
      })),
      uploadFile: vi.fn(async () => {}),
    };
    // Only the upload methods exist: any other API call (such as a transcription) would throw.
    const queue = new AttachmentQueue(api as unknown as PortalApi, "s", () => {});
    const { env: e } = env();
    return { api, queue, recorder: new VoiceRecorder(e, () => {}, (file) => queue.add([file])) };
  }

  it("joins the attachments like a picked file, and goes on the message as a plain attachment", async () => {
    const { api, queue, recorder } = setup();
    await recorder.start();
    recorder.stop();
    expect(queue.pending).toEqual([expect.objectContaining({ contentType: "audio/webm", status: "uploading" })]);
    const { name, size } = queue.pending[0];
    expect(name).toMatch(/^voice-message-\d{8}-\d{6}\.webm$/);
    await flush();
    expect(api.createUpload).toHaveBeenCalledTimes(1);
    expect(api.uploadFile).toHaveBeenCalledTimes(1);
    expect(queue.take()).toEqual([{ uploadId: "a".repeat(32), name, size, contentType: "audio/webm" }]);
  });

  it("a cancelled recording attaches nothing", async () => {
    const { api, queue, recorder } = setup();
    await recorder.start();
    recorder.cancel();
    await flush();
    expect(queue.pending).toEqual([]);
    expect(api.createUpload).not.toHaveBeenCalled();
  });
});
