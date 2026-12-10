/**
 * The composer's attachments for one session (an `AttachmentQueue`). Switching session drops them:
 * an upload belongs to the session it was presigned for.
 */
import { useEffect, useReducer, useState } from "react";
import { useApi } from "../api/ApiContext";
import { AttachmentQueue } from "./attachments";

export function useAttachments(sessionId: string) {
  const api = useApi();
  const [, rerender] = useReducer((n: number) => n + 1, 0);
  const [current, setCurrent] = useState(() => ({ api, sessionId, queue: new AttachmentQueue(api, sessionId, rerender) }));
  let state = current;
  if (current.api !== api || current.sessionId !== sessionId) {
    state = { api, sessionId, queue: new AttachmentQueue(api, sessionId, rerender) };
    setCurrent(state);
  }
  const { queue } = state;
  useEffect(() => () => queue.dispose(), [queue]);
  return queue;
}
