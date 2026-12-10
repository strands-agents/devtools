/**
 * The composer's voice input for one session (a `VoiceInput`), recording into `queue`. Switching
 * session drops it, like the attachments it adds to.
 */
import { useEffect, useReducer, useRef, useState } from "react";
import { useApi } from "../api/ApiContext";
import type { AttachmentQueue } from "./attachments";
import { browserRecorderEnv, VoiceInput } from "./voice";

export function useVoiceInput(sessionId: string, queue: AttachmentQueue, onTranscript: (text: string) => void) {
  const api = useApi();
  const [, rerender] = useReducer((n: number) => n + 1, 0);
  const handler = useRef(onTranscript);
  handler.current = onTranscript;
  const make = () => ({
    api,
    queue,
    voice: new VoiceInput(api, sessionId, queue, browserRecorderEnv(), rerender, (text) => handler.current(text)),
  });
  const [current, setCurrent] = useState(make);
  let state = current;
  if (current.api !== api || current.queue !== queue) {
    state = make();
    setCurrent(state);
  }
  const { voice } = state;
  useEffect(() => () => voice.dispose(), [voice]);
  return voice;
}
