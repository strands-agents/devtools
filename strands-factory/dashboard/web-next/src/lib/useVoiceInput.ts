/**
 * The composer's voice recorder: each recording joins `queue` like a picked file. A new queue (a
 * session switch) gets a new recorder.
 */
import { useEffect, useReducer, useState } from "react";
import type { AttachmentQueue } from "./attachments";
import { browserRecorderEnv, VoiceRecorder } from "./voice";

export function useVoiceInput(queue: AttachmentQueue) {
  const [, rerender] = useReducer((n: number) => n + 1, 0);
  const make = () => ({ queue, recorder: new VoiceRecorder(browserRecorderEnv(), rerender, (file) => queue.add([file])) });
  const [current, setCurrent] = useState(make);
  let state = current;
  if (current.queue !== queue) {
    state = make();
    setCurrent(state);
  }
  const { recorder } = state;
  useEffect(() => () => recorder.dispose(), [recorder]);
  return recorder;
}
