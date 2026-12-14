/**
 * Voice input in the composer: the mic button (start, then stop) beside the paperclip, and the
 * line above the input that shows the recording timer or what went wrong. See lib/voice.ts.
 */
import { ActionIcon, Alert, Button, Tooltip } from "@mantine/core";
import { IconMicrophone, IconPlayerStopFilled } from "@tabler/icons-react";
import { formatDuration, MAX_RECORDING_SECONDS, type RecorderState } from "../lib/voice";
import classes from "./Voice.module.css";

export function VoiceButton({ state, onStart, onStop }: { state: RecorderState; onStart: () => void; onStop: () => void }) {
  const recording = state.phase === "recording";
  const label = recording ? "Stop recording and attach it" : "Record a voice message";
  return (
    <Tooltip label={label} withArrow>
      <ActionIcon
        size={40}
        radius="xl"
        variant={recording ? "filled" : "subtle"}
        color={recording ? "red" : "gray"}
        onClick={recording ? onStop : onStart}
        aria-label={label}
      >
        {recording ? <IconPlayerStopFilled size={16} /> : <IconMicrophone size={18} />}
      </ActionIcon>
    </Tooltip>
  );
}

export function VoiceStatus({
  state,
  onCancel,
  onDismiss,
}: {
  state: RecorderState;
  onCancel: () => void;
  onDismiss: () => void;
}) {
  if (state.phase === "starting" || state.phase === "recording") {
    return (
      <div className={classes.bar} role="group" aria-label="Voice recording">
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
  if (state.phase !== "error") return null;
  return (
    <Alert color="orange" variant="light" p="xs" radius="md" role="alert" withCloseButton onClose={onDismiss}
      closeButtonLabel="Dismiss">
      {state.message}
    </Alert>
  );
}
