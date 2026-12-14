import { renderToString } from "react-dom/server";
import { MantineProvider } from "@mantine/core";
import { describe, expect, it } from "vitest";
import { VoiceButton, VoiceStatus } from "./Voice";

const wrap = (node: React.ReactNode) => renderToString(<MantineProvider>{node}</MantineProvider>);
const noop = () => {};

describe("VoiceButton", () => {
  it("starts a recording, then stops it, with a label for each", () => {
    const idle = wrap(<VoiceButton state={{ phase: "idle" }} onStart={noop} onStop={noop} />);
    expect(idle).toContain('aria-label="Record a voice message"');
    expect(idle).not.toContain("aria-pressed");
    const recording = wrap(<VoiceButton state={{ phase: "recording", seconds: 3 }} onStart={noop} onStop={noop} />);
    expect(recording).toContain('aria-label="Stop recording and attach it"');
  });
});

describe("VoiceStatus", () => {
  const status = (over: Partial<Parameters<typeof VoiceStatus>[0]>) =>
    wrap(<VoiceStatus state={{ phase: "idle" }} onCancel={noop} onDismiss={noop} {...over} />);

  it("shows nothing when idle", () => {
    expect(status({})).not.toContain("Recording");
  });

  it("shows the timer against the limit, and a cancel", () => {
    const html = status({ state: { phase: "recording", seconds: 75 } });
    expect(html).toContain("Recording 1:15 / 5:00");
    expect(html).toContain('aria-label="Discard the recording"');
  });

  it("announces an error", () => {
    const html = status({ state: { phase: "error", message: "No microphone was found." } });
    expect(html).toContain('role="alert"');
    expect(html).toContain("No microphone was found.");
  });
});
