import { useCallback, useEffect, useState } from "react";
import type { Choice, Host } from "./api";
import { uid } from "./api";
import { inherit } from "./ModelLens";

export type Draft = {
  text: string;
  goal: string;
  attempts: number;
  audience: string;
  profile: string;
  choice: Choice;
  requestId: string;
  files: File[];
  edited?: boolean;
  location?: Host;
};
const memory = new Map<string, Draft>();
let opening: Promise<IDBDatabase> | undefined;
function database() {
  opening ??= new Promise((resolve, reject) => {
    const r = indexedDB.open("strands-factory-portal-drafts", 1);
    r.onupgradeneeded = () => r.result.createObjectStore("drafts");
    r.onsuccess = () => resolve(r.result);
    r.onerror = () => reject(r.error);
  });
  return opening;
}
const fresh = (): Draft => ({
  text: "",
  goal: "",
  attempts: 3,
  audience: "private",
  profile: "default",
  choice: inherit,
  requestId: uid(),
  files: [],
});
export function useDraft(key: string) {
  const [draft, set] = useState(() => memory.get(key) || fresh()),
    [ready, setReady] = useState(false);
  useEffect(() => {
    let live = true;
    setReady(false);
    if (memory.has(key)) {
      set(memory.get(key)!);
      setReady(true);
      return;
    }
    database()
      .then(
        (db) =>
          new Promise<Draft | undefined>((resolve, reject) => {
            const r = db.transaction("drafts").objectStore("drafts").get(key);
            r.onsuccess = () => resolve(r.result);
            r.onerror = () => reject(r.error);
          }),
      )
      .then((saved) => {
        if (live) set(saved || fresh());
      })
      .catch(() => {
        if (live) set(fresh());
      })
      .finally(() => {
        if (live) setReady(true);
      });
    return () => {
      live = false;
    };
  }, [key]);
  const update = useCallback(
    (d: Draft) => {
      memory.set(key, d);
      set(d);
      void database()
        .then((db) =>
          db
            .transaction("drafts", "readwrite")
            .objectStore("drafts")
            .put(d, key),
        )
        .catch(() => {});
    },
    [key],
  );
  return { draft, ready, update, clear: () => update(fresh()) };
}
