/**
 * Voice input in the composer: the mic button (start, then stop) beside the paperclip, and the
 * line above the input that shows the recording timer, the wait for a transcript, or what went
 * wrong. See lib/voice.ts for the flow.
 */
import { ActionIcon, Alert, Button, Loader, Tooltip } from "@mantine/core";
import { IconMicrophone, IconPlayerStopFilled } from "@tabler/icons-react";
import type { KeyboardEvent } from "react";
import { formatDuration, MAX_RECORDING_SECONDS, type RecorderState } from "../lib/voice";
import classes from "./Voice.module.css";

export function VoiceButton({
  state,
  transcribing,
  onStart,
  onStop,
}: {
  state: RecorderState;
  transcribing: boolean;
  onStart: () => void;
  onStop: () => void;
}) {
  const recording = state.phase === "recording";
  const label = recording ? "Stop recording and transcribe" : "Record a voice message";
  return (
    <Tooltip label={label} withArrow>
      <ActionIcon
        size={40}
        radius="xl"
        variant={recording ? "filled" : "subtle"}
        color={recording ? "red" : "gray"}
        onClick={recording ? onStop : onStart}
        disabled={state.phase === "starting" || transcribing}
        aria-label={label}
        aria-pressed={recording}
      >
        {recording ? <IconPlayerStopFilled size={16} /> : <IconMicrophone size={18} />}
      </ActionIcon>
    </Tooltip>
  );
}

export function VoiceStatus({
  state,
  transcribing,
  notice,
  onCancel,
  onSkip,
  onDismiss,
}: {
  state: RecorderState;
  transcribing: boolean;
  notice: string | null;
  onCancel: () => void;
  onSkip: () => void;
  onDismiss: () => void;
}) {
  const onKey = (e: KeyboardEvent<HTMLDivElement>) => {
    if (e.key === "Escape") onCancel();
  };
  if (state.phase === "starting" || state.phase === "recording") {
    return (
      <div className={classes.bar} role="group" aria-label="Voice recording" onKeyDown={onKey}>
        <span className={classes.dot} aria-hidden />
        <span role="timer" aria-live="off">
          {state.phase === "starting"
            ? "Waiting for the microphone…"
            : `Recording ${formatDuration(state.seconds)} / ${formatDuration(MAX_RECORDING_SECONDS)}`}
        </span>
        <Button size="compact-xs" variant="subtle" color="gray" onClick={onCancel} aria-label="Discard the recording">
          Cancel
        </Button>
      </div>
    );
  }
  if (transcribing) {
    return (
      <div className={classes.bar} role="status">
        <Loader size="xs" aria-hidden />
        <span>Transcribing your recording…</span>
        <Button size="compact-xs" variant="subtle" color="gray" onClick={onSkip} aria-label="Stop waiting for the transcript">
          Skip
        </Button>
      </div>
    );
  }
  const message = state.phase === "error" ? state.message : notice;
  if (!message) return null;
  return (
    <Alert color="orange" variant="light" p="xs" radius="md" role="alert" withCloseButton onClose={onDismiss}
      closeButtonLabel="Dismiss">
      {message}
    </Alert>
  );
}
