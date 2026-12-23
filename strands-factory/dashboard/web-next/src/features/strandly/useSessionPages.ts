import { useCallback, useEffect, useRef, useState } from "react";
import type { PortalApi, SessionSummary } from "../../api/types";
import { mergeSessionPages } from "./filters";

const message = (e: unknown) => (e instanceof Error ? e.message : String(e));

/** GET /api/sessions newest page first; `loadOlder` appends the next older page, one at a time. */
export function useSessionPages(api: PortalApi) {
  const [data, setData] = useState<SessionSummary[] | null>(null);
  const [cursor, setCursor] = useState<string | null>(null);
  const [loading, setLoading] = useState(true);
  const [error, setError] = useState<string | null>(null);
  const [busy, setBusy] = useState(false);
  const [olderError, setOlderError] = useState<string | null>(null);
  const inFlight = useRef(false);
  const current = useRef(api);
  current.current = api;

  useEffect(() => {
    let live = true;
    api
      .listSessions()
      .then((page) => {
        if (!live) return;
        setData(page.sessions);
        setCursor(page.nextCursor);
      })
      .catch((e) => live && setError(message(e)))
      .finally(() => live && setLoading(false));
    return () => {
      live = false;
    };
  }, [api]);

  const loadOlder = useCallback(() => {
    if (!cursor || inFlight.current) return;
    inFlight.current = true;
    setBusy(true);
    setOlderError(null);
    api
      .listSessions(cursor)
      .then((page) => {
        if (current.current !== api) return;
        setData((d) => mergeSessionPages(d ?? [], page.sessions));
        setCursor(page.nextCursor);
      })
      .catch((e) => current.current === api && setOlderError(message(e)))
      .finally(() => {
        inFlight.current = false;
        setBusy(false);
      });
  }, [api, cursor]);

  return { data, loading, error, busy, olderError, hasMore: cursor !== null, loadOlder };
}
