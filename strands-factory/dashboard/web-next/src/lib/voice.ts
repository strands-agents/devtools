/**
 * Voice messages: record in the browser (`MediaRecorder`) and attach the recording like any other
 * file. The runtime gives it to the model as audio, or as an Amazon Transcribe transcript when the
 * model takes no audio. `MAX_RECORDING_SECONDS` mirrors `strandly.core.uploads.MAX_RECORDING_SECONDS`
 * (tests/test_infra_constants_sync.py pins it).
 */
export const MAX_RECORDING_SECONDS = 5 * 60;

/** What to ask `MediaRecorder` for, best first: Opus in WebM (Chrome, Firefox, Edge), then AAC in MP4 (Safari). */
export const RECORDING_TYPES = ["audio/webm;codecs=opus", "audio/webm", "audio/mp4", "audio/ogg;codecs=opus"];
const EXTENSIONS: Record<string, string> = { "audio/webm": "webm", "audio/mp4": "m4a", "audio/ogg": "ogg" };

export function pickRecordingType(isTypeSupported: (type: string) => boolean): string {
  return RECORDING_TYPES.find((t) => isTypeSupported(t)) ?? "";
}

/** `voice-message-20300101-091500.webm`: a name for the recording that says what it is. */
export function recordingName(type: string, now: Date): string {
  const pad = (n: number) => String(n).padStart(2, "0");
  const stamp = `${now.getFullYear()}${pad(now.getMonth() + 1)}${pad(now.getDate())}-${pad(now.getHours())}${pad(now.getMinutes())}${pad(now.getSeconds())}`;
  return `voice-message-${stamp}.${EXTENSIONS[type.split(";")[0].trim()] ?? "webm"}`;
}

export function formatDuration(seconds: number): string {
  const s = Math.max(0, Math.floor(seconds));
  return `${Math.floor(s / 60)}:${String(s % 60).padStart(2, "0")}`;
}

/** The parts of the browser the recorder uses, injectable for tests. */
export interface RecorderEnv {
  getUserMedia?: (constraints: MediaStreamConstraints) => Promise<MediaStream>;
  MediaRecorder?: {
    new (stream: MediaStream, options?: MediaRecorderOptions): MediaRecorder;
    isTypeSupported(type: string): boolean;
  };
  now: () => number;
  setInterval: (fn: () => void, ms: number) => unknown;
  clearInterval: (id: unknown) => void;
}

export function browserRecorderEnv(): RecorderEnv {
  return {
    getUserMedia: navigator.mediaDevices?.getUserMedia?.bind(navigator.mediaDevices),
    MediaRecorder: typeof MediaRecorder === "undefined" ? undefined : MediaRecorder,
    now: () => Date.now(),
    setInterval: (fn, ms) => window.setInterval(fn, ms),
    clearInterval: (id) => window.clearInterval(id as number),
  };
}

/** Opus at this rate is ~2.4 MB for the longest recording; the runtime takes audio up to `MAX_AUDIO_BYTES`. */
export const RECORDING_BITS_PER_SECOND = 64_000;

export type RecorderState =
  | { phase: "idle" }
  | { phase: "starting" }
  | { phase: "recording"; seconds: number }
  | { phase: "error"; message: string };

function micError(e: unknown): string {
  const name = e instanceof Error || e instanceof DOMException ? e.name : "";
  if (name === "NotAllowedError" || name === "SecurityError")
    return "Microphone access is blocked. Allow it for this site in your browser settings, then try again.";
  if (name === "NotFoundError" || name === "OverconstrainedError") return "No microphone was found.";
  if (name === "NotReadableError") return "The microphone is in use by another app.";
  return "The recording could not start.";
}

interface Take {
  recorder: MediaRecorder;
  stream: MediaStream;
  timer: unknown;
  keep: boolean;
}

/**
 * One recording at a time: `start` asks for the microphone and records; `stop` hands the recording
 * to `onRecorded`; `cancel` (or `escape`) discards it. It stops by itself at `MAX_RECORDING_SECONDS`.
 * The microphone is released whenever recording ends.
 */
export class VoiceRecorder {
  state: RecorderState = { phase: "idle" };
  private take: Take | null = null;
  private startedAt = 0;

  constructor(
    private readonly env: RecorderEnv,
    private readonly onChange: () => void,
    private readonly onRecorded: (file: File) => void,
  ) {}

  get supported(): boolean {
    return Boolean(this.env.getUserMedia && this.env.MediaRecorder);
  }

  async start(): Promise<void> {
    if (this.state.phase === "starting" || this.state.phase === "recording") return;
    const { getUserMedia, MediaRecorder: Recorder } = this.env;
    if (!getUserMedia || !Recorder) {
      this.set({ phase: "error", message: "This browser can't record audio. Type your message instead." });
      return;
    }
    this.set({ phase: "starting" });
    let stream: MediaStream;
    try {
      stream = await getUserMedia({ audio: true });
    } catch (e) {
      return this.fail(e);
    }
    if (this.phase() !== "starting") {
      // Cancelled while the permission prompt was open.
      stream.getTracks().forEach((t) => t.stop());
      return;
    }
    const type = pickRecordingType((t) => Recorder.isTypeSupported(t));
    const chunks: Blob[] = [];
    let take: Take;
    try {
      const recorder = new Recorder(stream, { ...(type ? { mimeType: type } : {}), audioBitsPerSecond: RECORDING_BITS_PER_SECOND });
      take = { recorder, stream, timer: null, keep: false };
      recorder.ondataavailable = (e) => {
        if (e.data.size > 0) chunks.push(e.data);
      };
      // A cancelled take's stop event can land after the next take began: it must not touch that one.
      recorder.onstop = () => {
        if (this.take !== take) return;
        this.release();
        if (!take.keep) return;
        const mime = (recorder.mimeType || type || "audio/webm").split(";")[0].trim();
        const blob = new Blob(chunks, { type: mime });
        if (blob.size === 0) return this.set({ phase: "error", message: "The recording was empty." });
        this.set({ phase: "idle" });
        this.onRecorded(new File([blob], recordingName(mime, new Date(this.env.now())), { type: mime }));
      };
      recorder.start(1000);
    } catch (e) {
      stream.getTracks().forEach((t) => t.stop());
      return this.fail(e);
    }
    this.take = take;
    this.startedAt = this.env.now();
    take.timer = this.env.setInterval(() => this.tick(), 250);
    this.set({ phase: "recording", seconds: 0 });
  }

  /** Finish the recording and hand it over. */
  stop(): void {
    if (this.state.phase !== "recording" || !this.take || this.take.keep) return;
    this.take.keep = true;
    this.take.recorder.stop();
  }

  /** Discard what is being recorded, or close an error. */
  cancel(): void {
    this.dispose();
    this.set({ phase: "idle" });
  }

  /** Escape in the composer: cancels a recording (true), else leaves the key to others (false). */
  escape(): boolean {
    if (this.state.phase !== "starting" && this.state.phase !== "recording") return false;
    this.cancel();
    return true;
  }

  dispose(): void {
    const take = this.take;
    this.release();
    if (take && take.recorder.state !== "inactive") take.recorder.stop();
  }

  private phase(): RecorderState["phase"] {
    return this.state.phase;
  }

  private tick(): void {
    if (this.state.phase !== "recording") return;
    const seconds = Math.floor((this.env.now() - this.startedAt) / 1000);
    if (seconds >= MAX_RECORDING_SECONDS) return this.stop();
    if (seconds !== this.state.seconds) this.set({ phase: "recording", seconds });
  }

  private fail(e: unknown): void {
    this.release();
    this.set({ phase: "error", message: micError(e) });
  }

  private release(): void {
    if (this.take) {
      this.env.clearInterval(this.take.timer);
      this.take.stream.getTracks().forEach((t) => t.stop());
    }
    this.take = null;
  }

  private set(state: RecorderState): void {
    this.state = state;
    this.onChange();
  }
}
