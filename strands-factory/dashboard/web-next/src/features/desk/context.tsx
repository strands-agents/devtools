import { createContext, useContext, useEffect, useRef, useState } from "react";
import type {
  Capabilities,
  Conversation,
  DeskClient,
  Host,
  Persona,
} from "./api";
export type Desk = {
  api: DeskClient;
  caps: Capabilities;
  profiles: Persona[];
  sessions: Conversation[];
  tasks: Conversation[];
  scope: string;
  go: (path: string, host?: Host) => void;
  refresh: () => void;
  connect: boolean;
};
export const DeskContext = createContext<Desk | null>(null);
export function useDesk() {
  return useContext(DeskContext)!;
}
export function message(e: unknown) {
  return (
    (e as { serverError?: string })?.serverError ||
    (e instanceof Error ? e.message : String(e))
  );
}

const recent = new Map<string, unknown>();
export function useRead<T>(key: string, read: () => Promise<T>, interval = 0) {
  const [data, setData] = useState<T>(),
    [error, setError] = useState(""),
    [revision, bump] = useState(0);
  const latest = useRef(read);
  latest.current = read;
  useEffect(() => {
    let active = true;
    let timer: ReturnType<typeof setTimeout>;
    setData(recent.get(key) as T | undefined);
    setError("");
    async function run() {
      try {
        const result = await latest.current();
        if (active) {
          if (recent.size > 140)
            recent.delete(recent.keys().next().value as string);
          recent.set(key, result);
          setData(result);
          setError("");
        }
      } catch (e) {
        if (active) {
          if ([401, 403, 404].includes((e as { status: number }).status)) {
            recent.delete(key);
            setData(undefined);
          }
          setError(message(e));
        }
      } finally {
        if (active && interval) timer = setTimeout(run, interval);
      }
    }
    void run();
    return () => {
      active = false;
      clearTimeout(timer);
    };
  }, [key, interval, revision]);
  return { data, error, retry: () => bump((n) => n + 1) };
}

const scrollPositions = new Map<string, number>();
export function usePosition(key: string, ready: boolean) {
  const ref = useRef<HTMLDivElement>(null);
  useEffect(() => {
    const el = ref.current;
    if (!ready || !el) return;
    el.scrollTop = scrollPositions.get(key) ?? 0;
    const save = () => scrollPositions.set(key, el.scrollTop);
    el.addEventListener("scroll", save);
    return () => el.removeEventListener("scroll", save);
  }, [key, ready]);
  return ref;
}

export function Notice({
  error,
  retry,
}: {
  error: string;
  retry?: () => void;
}) {
  return error ? (
    <div className="desk-error" role="alert">
      {error} {retry && <button onClick={retry}>Retry</button>}
    </div>
  ) : null;
}
