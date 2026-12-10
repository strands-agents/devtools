import { describe, expect, it, vi } from "vitest";
import { ApiError } from "../api/errors";
import type { ChatAttachment, TranscriptionJob } from "../api/types";
import {
  formatDuration,
  MAX_RECORDING_SECONDS,
  pickRecordingType,
  recordingName,
  transcribeRecording,
  VoiceInput,
  VoiceRecorder,
  withTranscript,
  type RecorderEnv,
} from "./voice";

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

  it("puts the transcript after what was typed", () => {
    expect(withTranscript("", "hello")).toBe("hello");
    expect(withTranscript("Context: ", "hello")).toBe("Context: hello");
    expect(withTranscript("draft", "")).toBe("draft");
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

const recording: ChatAttachment = { uploadId: "a".repeat(32), name: "voice.webm", size: 9, contentType: "audio/webm", source: "voice" };

function transcribeApi(polls: TranscriptionJob[]) {
  return {
    startTranscription: vi.fn(async (): Promise<TranscriptionJob> => ({ jobId: "j", status: "running" })),
    pollTranscription: vi.fn(async (): Promise<TranscriptionJob> => polls.shift() ?? { jobId: "j", status: "running" }),
  };
}
const noWait = async () => {};

describe("transcribeRecording", () => {
  it("polls until the transcript is done", async () => {
    const api = transcribeApi([{ jobId: "j", status: "running" }, { jobId: "j", status: "done", text: " Fix the build. " }]);
    await expect(transcribeRecording(api, "s", recording, { wait: noWait })).resolves.toBe("Fix the build.");
    expect(api.startTranscription).toHaveBeenCalledWith("s", recording);
    expect(api.pollTranscription).toHaveBeenCalledTimes(2);
  });

  it("rejects with the job's or the server's reason", async () => {
    const failed = transcribeApi([{ jobId: "j", status: "failed", error: "Amazon Transcribe could not transcribe the recording" }]);
    await expect(transcribeRecording(failed, "s", recording, { wait: noWait })).rejects.toThrow("could not transcribe");
    const refused = transcribeApi([]);
    refused.startTranscription.mockRejectedValue(new ApiError("415", 415, undefined, "not an audio upload"));
    await expect(transcribeRecording(refused, "s", recording, { wait: noWait })).rejects.toThrow("not an audio upload");
  });

  it("gives up after the timeout", async () => {
    let t = 0;
    const api = transcribeApi([]);
    const wait = async () => {
      t += 1000;
    };
    await expect(transcribeRecording(api, "s", recording, { wait, now: () => t, timeoutMs: 3000 })).rejects.toThrow("too long");
  });
});

describe("VoiceInput", () => {
  function setup(polls: TranscriptionJob[], attach: ChatAttachment | null = recording) {
    const { env: e } = env();
    const api = transcribeApi(polls);
    const queue = { addRecording: vi.fn(async () => attach) };
    const onTranscript = vi.fn();
    const v = new VoiceInput(api, "s", queue, e, () => {}, onTranscript, { wait: noWait });
    return { v, api, queue, onTranscript };
  }

  it("attaches the recording, transcribes it and hands over the text", async () => {
    const { v, queue, onTranscript } = setup([{ jobId: "j", status: "done", text: "hello" }]);
    await v.start();
    expect(v.busy).toBe(true);
    v.recorder.stop();
    expect(v.stage).toBe("uploading");
    await flush();
    expect(queue.addRecording).toHaveBeenCalledWith(expect.any(File));
    expect(onTranscript).toHaveBeenCalledWith("hello");
    expect(v.busy).toBe(false);
    expect(v.notice).toBeNull();
  });

  it("keeps the recording attached when transcription fails or finds no speech", async () => {
    const failed = setup([{ jobId: "j", status: "failed", error: "boom" }]);
    await failed.v.start();
    failed.v.recorder.stop();
    await flush();
    expect(failed.onTranscript).not.toHaveBeenCalled();
    expect(failed.v.notice).toBe("Couldn't transcribe the recording (boom). It is still attached; type your message.");
    failed.v.dismiss();
    expect(failed.v.notice).toBeNull();

    const silent = setup([{ jobId: "j", status: "done", text: "" }]);
    await silent.v.start();
    silent.v.recorder.stop();
    await flush();
    expect(silent.v.notice).toContain("No speech was found");
  });

  it("does not transcribe a recording that did not attach", async () => {
    const { v, api } = setup([], null);
    await v.start();
    v.recorder.stop();
    await flush();
    expect(api.startTranscription).not.toHaveBeenCalled();
    expect(v.notice).toBe("The recording could not be attached.");
  });

  it("a transcript that arrives after skip never reaches the composer", async () => {
    const { env: e } = env();
    let answer: (job: TranscriptionJob) => void = () => {};
    const api = {
      startTranscription: vi.fn(async (): Promise<TranscriptionJob> => ({ jobId: "j", status: "running" })),
      pollTranscription: vi.fn(() => new Promise<TranscriptionJob>((resolve) => (answer = resolve))),
    };
    const onTranscript = vi.fn();
    const v = new VoiceInput(api, "s", { addRecording: async () => recording }, e, () => {}, onTranscript, { wait: noWait });
    await v.start();
    v.recorder.stop();
    await flush();
    v.skip(); // while a poll is in flight, not during the wait
    answer({ jobId: "j", status: "done", text: "late" });
    await flush();
    expect(onTranscript).not.toHaveBeenCalled();
    expect(v.stage).toBe("idle");
  });

  it("skip stops waiting without a notice", async () => {
    const { env: e } = env();
    const api = transcribeApi([]);
    const v = new VoiceInput(api, "s", { addRecording: async () => recording }, e, () => {}, vi.fn(), { pollMs: 50 });
    await v.start();
    v.recorder.stop();
    await flush();
    expect(v.stage).toBe("transcribing");
    v.skip();
    await flush();
    expect(v.stage).toBe("idle");
    expect(v.notice).toBeNull();
  });

  it("shows the upload first, and skip during it takes effect at once and never transcribes", async () => {
    const { env: e } = env();
    const api = transcribeApi([]);
    let uploaded: (a: ChatAttachment | null) => void = () => {};
    const queue = { addRecording: () => new Promise<ChatAttachment | null>((resolve) => (uploaded = resolve)) };
    const v = new VoiceInput(api, "s", queue, e, () => {}, vi.fn(), { wait: noWait });
    await v.start();
    v.recorder.stop();
    expect(v.stage).toBe("uploading");
    v.skip();
    expect(v.stage).toBe("idle");
    expect(v.busy).toBe(false);
    uploaded(recording);
    await flush();
    expect(api.startTranscription).not.toHaveBeenCalled();
    expect(v.stage).toBe("idle");
  });
});
