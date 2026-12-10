import { renderToString } from "react-dom/server";
import { MantineProvider } from "@mantine/core";
import { describe, expect, it } from "vitest";
import { VoiceButton, VoiceStatus } from "./Voice";

const wrap = (node: React.ReactNode) => renderToString(<MantineProvider>{node}</MantineProvider>);
const noop = () => {};

describe("VoiceButton", () => {
  it("starts a recording, then stops it, with a label for each", () => {
    const idle = wrap(<VoiceButton state={{ phase: "idle" }} transcribing={false} onStart={noop} onStop={noop} />);
    expect(idle).toContain('aria-label="Record a voice message"');
    expect(idle).not.toContain("aria-pressed");
    const recording = wrap(<VoiceButton state={{ phase: "recording", seconds: 3 }} transcribing={false} onStart={noop} onStop={noop} />);
    expect(recording).toContain('aria-label="Stop recording and transcribe"');
  });

  it("stays focusable while it waits, and is marked unavailable during a transcript", () => {
    expect(wrap(<VoiceButton state={{ phase: "starting" }} transcribing={false} onStart={noop} onStop={noop} />)).not.toMatch(/ disabled=""/);
    const html = wrap(<VoiceButton state={{ phase: "idle" }} transcribing onStart={noop} onStop={noop} />);
    expect(html).toContain('aria-disabled="true"');
    expect(html).not.toMatch(/ disabled=""/);
  });
});

describe("VoiceStatus", () => {
  const status = (over: Partial<Parameters<typeof VoiceStatus>[0]>) =>
    wrap(<VoiceStatus state={{ phase: "idle" }} stage="idle" notice={null} onCancel={noop} onSkip={noop} onDismiss={noop} {...over} />);

  it("shows nothing when idle", () => {
    expect(status({})).not.toContain("Recording");
  });

  it("shows the timer against the limit, and a cancel", () => {
    const html = status({ state: { phase: "recording", seconds: 75 } });
    expect(html).toContain("Recording 1:15 / 5:00");
    expect(html).toContain('aria-label="Discard the recording"');
  });

  it("shows the upload, then the wait for the transcript, with a skip", () => {
    expect(status({ stage: "uploading" })).toContain("Uploading your recording");
    const html = status({ stage: "transcribing" });
    expect(html).toContain("Transcribing your recording");
    expect(html).toContain('aria-label="Stop waiting for the transcript"');
  });

  it("announces an error or notice", () => {
    expect(status({ state: { phase: "error", message: "No microphone was found." } })).toContain("No microphone was found.");
    const html = status({ notice: "Couldn't transcribe the recording (boom)." });
    expect(html).toContain('role="alert"');
    expect(html).toContain("Couldn&#x27;t transcribe");
  });
});
