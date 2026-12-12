import { useEffect, useRef, useState } from "react";
import {
  IconArrowLeft,
  IconArrowUp,
  IconChevronRight,
  IconCloud,
  IconDeviceLaptop,
  IconDownload,
  IconFile,
  IconInfoCircle,
  IconPaperclip,
  IconPlus,
  IconAdjustmentsHorizontal,
  IconPlayerStop,
} from "@tabler/icons-react";
import { useLocation, useNavigate } from "react-router-dom";
import type { WorkProduct } from "../../types/workProduct";
import { Markdown } from "../../components/Markdown";
import {
  type Artifact,
  type Choice,
  type Conversation,
  type Persona,
  type Turn,
  type Submit,
} from "./api";
import { Frog } from "./Frog";
import { ModelLens, modelName, resolveChoice } from "./ModelLens";
import { useDraft } from "./drafts";
import { useDesk, useRead, usePosition, Notice, message } from "./context";

export function LocationLabel({ local }: { local: boolean }) {
  return local ? (
    <>
      <IconDeviceLaptop size={15} /> This machine
    </>
  ) : (
    <>
      <IconCloud size={15} /> Cloud
    </>
  );
}
export function ProfilePick({
  value,
  onChange,
}: {
  value: Persona;
  onChange: (id: string) => void;
}) {
  const { profiles } = useDesk();
  return (
    <label className="profile-pick">
      <Frog look={value.appearance} size={40} />
      <select
        aria-label="Assigned Strandly"
        value={value.id}
        onChange={(e) => onChange(e.target.value)}
      >
        {profiles.map((p) => (
          <option key={p.id} value={p.id}>
            {p.name}
          </option>
        ))}
      </select>
    </label>
  );
}
function FileCard({ item, open }: { item: Artifact; open: () => void }) {
  return (
    <button className="file-card" onClick={open}>
      <span className="file-icon">
        <IconFile />
      </span>
      <span>
        <strong>{item.name}</strong>
        <small>
          {item.type} · {Math.ceil(item.size / 1024)} KB
        </small>
      </span>
      <IconChevronRight size={15} />
    </button>
  );
}

function Inspector({
  session,
  files,
  tab,
  aid,
  close,
}: {
  session: Conversation;
  files: Artifact[];
  tab: string;
  aid?: string;
  close: () => void;
}) {
  const { api, go, scope } = useDesk();
  const item = files.find((a) => a.id === aid);
  const products = useRead(scope + session.id + "products", async () =>
    api.host === "cloud"
      ? (
          await api.req<{ items: WorkProduct[] }>(
            "/api/workproducts?session_id=" + encodeURIComponent(session.id),
          )
        ).items
      : [],
  );
  const preview = useRead(
    scope +
      "/preview/" +
      session.id +
      "/" +
      (aid || "") +
      ":" +
      (item?.id || "pending"),
    async () => {
      if (!item) return null;
      const blob = await api.file(session.id, item);
      const text =
        /^text\//.test(item.type) ||
        /\.(patch|diff|log|json|md|txt)$/i.test(item.name);
      const pdf =
        item.type === "application/pdf" &&
        (await blob.slice(0, 5).text()) === "%PDF-";
      return {
        blob,
        pdf,
        text: text ? await blob.slice(0, 200000).text() : null,
      };
    },
  );
  const [url, setUrl] = useState("");
  useEffect(() => {
    if (!preview.data) {
      setUrl("");
      return;
    }
    const link = URL.createObjectURL(preview.data.blob);
    setUrl(link);
    return () => URL.revokeObjectURL(link);
  }, [preview.data]);
  return (
    <aside className="inspector" aria-label="Conversation details">
      <header>
        <button aria-label="Back to conversation" onClick={close}>
          <IconArrowLeft />
        </button>
        <b>{item?.name || (tab === "brief" ? "Brief" : "Artifacts")}</b>
      </header>
      <div className="inspector-body">
        {tab === "brief" ? (
          <>
            <h2>Brief</h2>
            <p>{session.brief || session.firstMessage}</p>
            <dl>
              {Object.entries({
                Goal: session.goal || "No additional criteria",
                Attempts: session.attempts || 3,
                Strandly: session.persona.name,
                Audience: session.audience === "team" ? "Team" : "Only me",
                Model: (session.assignmentModel || session.effective).model,
                Reasoning: (session.assignmentModel || session.effective)
                  .effort,
                "Runs on": session.workspace || "Cloud",
              }).map(([k, v]) => (
                <div key={k}>
                  <dt>{k}</dt>
                  <dd>{v}</dd>
                </div>
              ))}
            </dl>
          </>
        ) : aid ? (
          <>
            <Notice error={preview.error} retry={preview.retry} />
            {!item ? (
              <p>Output unavailable.</p>
            ) : !preview.data ? (
              <p>Loading file…</p>
            ) : (
              <>
                <small>
                  Attempt {item.attempt} · {item.type}
                </small>
                {preview.data.text !== null ? (
                  <pre>{preview.data.text}</pre>
                ) : /^image\/(png|jpeg|gif|webp)$/.test(item.type) ? (
                  <img src={url} alt={item.name} />
                ) : preview.data.pdf && url ? (
                  <object
                    aria-label={item.name}
                    type="application/pdf"
                    data={url}
                  >
                    <p>Download this PDF to open it in your reader.</p>
                  </object>
                ) : (
                  <p>Download this file to open it.</p>
                )}
                <a className="primary" href={url} download={item.name}>
                  <IconDownload size={16} /> Download
                </a>
              </>
            )}
          </>
        ) : (
          <>
            <h2>
              Artifacts <small>{files.length}</small>
            </h2>
            {files.length === 0 && <p>No outputs yet.</p>}
            {files.map((a) => (
              <FileCard
                key={a.id}
                item={a}
                open={() => go("c/" + session.id + "/artifact/" + a.id)}
              />
            ))}
            <Notice error={products.error} retry={products.retry} />
            {products.data
              ?.filter((w) => /^https:\/\/github\.com\//i.test(w.target_url))
              .map((w) => (
                <a
                  className="file-card"
                  key={w.work_product_id}
                  href={w.target_url}
                  rel="noreferrer"
                  target="_blank"
                >
                  {w.title || w.repo + "#" + w.number} · {w.kind}
                </a>
              ))}
          </>
        )}
      </div>
    </aside>
  );
}

function Bubble({
  turn,
  profile,
  files,
  open,
  live,
}: {
  turn: Turn;
  profile: Persona;
  files: Artifact[];
  open: (a: Artifact) => void;
  live: string;
}) {
  return (
    <article className="turn">
      <div className="outgoing">
        {turn.message}
        {turn.attachments?.map((a) => (
          <small key={a.uploadId}>
            <IconPaperclip size={13} />
            {a.name}
          </small>
        ))}
      </div>
      <div
        className="bubble-meta"
        title={turn.effective.model + " · " + turn.effective.effort}
      >
        {new Date(turn.created).toLocaleTimeString([], {
          hour: "numeric",
          minute: "2-digit",
        })}
      </div>
      <div className="incoming">
        <Frog look={profile.appearance} size={30} />
        <div>
          <strong>{profile.name}</strong>
          {turn.reply || live ? (
            <div className="incoming-body">
              <Markdown text={turn.reply || live} />
            </div>
          ) : (
            <p role="status">{turn.reason || "Working…"}</p>
          )}
          {files.map((a) => (
            <FileCard key={a.id} item={a} open={() => open(a)} />
          ))}
        </div>
      </div>
    </article>
  );
}

export function Composer({
  session,
  kind = "chat",
  initialProfile,
  tracking,
}: {
  session?: Conversation;
  kind?: "task" | "chat";
  initialProfile?: string;
  tracking?: boolean;
}) {
  const { api, caps, scope, profiles, go, refresh, tasks, connect } = useDesk();
  const task = kind === "task",
    fresh = !session || tracking;
  const key =
    scope + ":" + (tracking ? "track:" : "") + (session?.id || "new-" + kind);
  const { draft: d, update, clear, ready } = useDraft(key);
  const route = useLocation(),
    navigate = useNavigate();
  useEffect(() => {
    const first = route.state?.firstMessage;
    if (ready && !session && typeof first === "string" && first) {
      update({ ...d, text: first });
      navigate(route.pathname, { replace: true, state: null });
    }
  }, [ready, route, session, d, update, navigate]);
  const [busy, setBusy] = useState(false),
    busyNow = useRef(false),
    [error, setError] = useState(""),
    [picker, setPicker] = useState(false);
  const [temp, setTemp] = useState<Choice>(d.choice),
    [refs, setRefs] = useState(false);
  const fileInput = useRef<HTMLInputElement>(null),
    entry = useRef<HTMLTextAreaElement>(null);
  const p =
    session?.persona ||
    profiles.find(
      (p) =>
        p.id ===
        (d.profile === "default" && initialProfile
          ? initialProfile
          : d.profile),
    ) ||
    profiles[0];
  const text =
    tracking && !d.text && !d.edited ? session?.firstMessage || "" : d.text;
  const target = session?.location || d.location || p.location;
  const choice =
    !fresh && d.choice.model === "@inherit" && d.choice.effort === "@inherit"
      ? session!.effective
      : d.choice;
  const effective = resolveChoice(choice, p);
  async function send() {
    if (!text.trim() || busyNow.current || !ready) return;
    busyNow.current = true;
    setBusy(true);
    setError("");
    try {
      if (target !== caps.host && !connect)
        throw Error(
          "This location is unavailable. Connect it or choose an available location.",
        );
      const destination = api.target(target);
      const sid =
        session?.id ||
        (
          await destination.post<{ id: string }>("conversations/prepare", {
            requestId: d.requestId,
          })
        ).id;
      const attachments = await Promise.all(
        d.files.map((f) => destination.attach(sid, d.requestId, f)),
      );
      const body: Submit = {
        requestId: d.requestId,
        message: text,
        attachments,
        profileId: target === caps.host ? p.id : "default",
        ...(target !== caps.host && p.id !== "default"
          ? { launchProfile: await api.req<Persona>("/api/profiles/" + p.id) }
          : {}),
        ...(fresh ? effective : {}),
        audience: target === "local" ? "private" : d.audience,
        location: target,
        ...(task ? { goal: d.goal, attempts: d.attempts } : {}),
      };
      const path = tracking
        ? "conversations/" + sid + "/track"
        : session
          ? "conversations/" + sid + "/turns"
          : task
            ? "tasks"
            : "conversations";
      const row = await destination.post<Conversation>(path, body);
      clear();
      refresh();
      go("c/" + row.id, target);
    } catch (e) {
      setError(message(e));
    } finally {
      setBusy(false);
      busyNow.current = false;
    }
  }
  const apply = async () => {
    setError("");
    try {
      if (session && !fresh) {
        await api.post(
          "conversations/" + session.id + "/settings",
          resolveChoice(temp, p),
        );
        refresh();
      }
      update({ ...d, choice: temp });
      setPicker(false);
      entry.current?.focus();
    } catch (e) {
      setError(message(e));
    }
  };
  function files() {
    return (
      <>
        <input
          className="visually-hidden"
          ref={fileInput}
          type="file"
          multiple
          aria-label="Choose attachments"
          onChange={(e) => {
            update({
              ...d,
              files: [...d.files, ...Array.from(e.target.files || [])],
            });
            e.target.value = "";
          }}
        />
        {d.files.map((f, i) => (
          <button
            className="attached"
            key={i}
            onClick={() =>
              update({ ...d, files: d.files.filter((_, j) => j !== i) })
            }
          >
            {f.name} ×
          </button>
        ))}
      </>
    );
  }
  const entryBox = (
    <textarea
      ref={entry}
      aria-label={task ? "Task brief" : "Message"}
      placeholder={task ? "What needs doing?" : "Message " + p.name + "…"}
      value={ready ? text : ""}
      disabled={!ready || busy}
      onChange={(e) => update({ ...d, text: e.target.value, edited: true })}
      onKeyDown={(e) => {
        if (
          !task &&
          e.key === "Enter" &&
          !e.shiftKey &&
          !e.nativeEvent.isComposing
        ) {
          e.preventDefault();
          void send();
        }
      }}
    />
  );
  const locationControl =
    fresh && !tracking && (connect || target !== caps.host) ? (
      <select
        aria-label="Runs on"
        value={target}
        onChange={(e) =>
          update({ ...d, location: e.target.value as "cloud" | "local" })
        }
      >
        <option value="local">This machine</option>
        <option value="cloud">Cloud</option>
      </select>
    ) : (
      <span>
        <LocationLabel local={caps.host === "local"} />
      </span>
    );
  if (task)
    return (
      <div className="task-form">
        <header className="bar">
          <button onClick={() => go(session ? "c/" + session.id : "inbox")}>
            <IconArrowLeft /> {tracking ? "Track as task" : "New task"}
          </button>
          <button
            className="primary"
            disabled={!ready || !text.trim() || busy}
            onClick={send}
          >
            {busy ? "Starting…" : "Start task"}
          </button>
        </header>
        <Notice error={error} />
        <div className="task-columns">
          <div>
            <span className="tile">
              <IconFile />
            </span>
            <h1>Task brief</h1>
            <label>What needs doing?{entryBox}</label>
            <button onClick={() => fileInput.current?.click()}>
              <IconPaperclip /> Attach files
            </button>
            {files()}
            <h2>Goal</h2>
            <label>
              What counts as done?
              <textarea
                value={d.goal}
                onChange={(e) => update({ ...d, goal: e.target.value })}
                placeholder="Optional success criteria"
              />
            </label>
            <label className="split">
              Maximum attempts
              <select
                value={d.attempts}
                onChange={(e) => update({ ...d, attempts: +e.target.value })}
              >
                {[1, 2, 3, 5].map((n) => (
                  <option key={n} value={n}>
                    {n} {n === 1 ? "attempt" : "attempts"}
                  </option>
                ))}
              </select>
            </label>
          </div>
          <section className="assignment">
            <h2>Assignment</h2>
            {tracking ? (
              <strong>{p.name}</strong>
            ) : (
              <ProfilePick
                value={p}
                onChange={(profile) =>
                  update({ ...d, profile, location: undefined })
                }
              />
            )}
            <label>Runs on</label>
            {locationControl}
            <small>
              {caps.workspace ||
                "The deployment runs the agent and keeps its files."}
            </small>
            <label>
              Audience
              <select
                value={
                  target === "local"
                    ? "private"
                    : session?.audience || d.audience
                }
                disabled={target === "local" || tracking}
                onChange={(e) => update({ ...d, audience: e.target.value })}
              >
                <option value="private">Only me</option>
                <option value="team">Team</option>
              </select>
            </label>
            <h3>Model &amp; reasoning</h3>
            <ModelLens
              caps={caps}
              profile={p}
              value={d.choice}
              onChange={(choice) => update({ ...d, choice })}
            />
          </section>
        </div>
      </div>
    );
  return (
    <div className={fresh ? "first-message" : "reply-area"}>
      {fresh && (
        <>
          <Frog look={p.appearance} size={116} />
          <ProfilePick
            value={p}
            onChange={(profile) =>
              update({ ...d, profile, location: undefined })
            }
          />
        </>
      )}
      <div className="compose">
        <Notice error={error} />
        {picker && (
          <div
            className="lens-pop"
            role="dialog"
            aria-label="Configure this conversation"
          >
            <ModelLens
              profile={p}
              caps={caps}
              value={temp}
              onChange={setTemp}
              focus
              onClose={() => setPicker(false)}
              onApply={() => void apply()}
            />
          </div>
        )}
        <div className="compose-line">
          <button aria-label="Reference a task" onClick={() => setRefs(!refs)}>
            <IconPlus />
          </button>
          {entryBox}
          <button
            className="send"
            aria-label="Send message"
            disabled={!ready || busy || !text.trim()}
            onClick={() => void send()}
          >
            <IconArrowUp />
          </button>
        </div>
        {refs && (
          <div className="references">
            {!tasks.length
              ? "No tasks yet."
              : tasks.map((t) => (
                  <button
                    key={t.id}
                    onClick={() => {
                      update({
                        ...d,
                        text:
                          d.text +
                          " [" +
                          t.title +
                          "](" +
                          location.origin +
                          location.pathname +
                          "#/desk/" +
                          caps.host +
                          "/c/" +
                          t.id +
                          ")",
                      });
                      setRefs(false);
                    }}
                  >
                    {t.title}
                  </button>
                ))}
          </div>
        )}
        {files()}
        <div className="compose-tools">
          <button
            aria-label="Model and reasoning"
            onClick={() => {
              setTemp(choice);
              setPicker(!picker);
            }}
          >
            <IconAdjustmentsHorizontal />
            {modelName(effective.model || caps.defaultModel)} ·{" "}
            {effective.effort || "Auto"}
          </button>
          {locationControl}
          <button
            className="attach"
            aria-label="Attach files"
            onClick={() => fileInput.current?.click()}
          >
            <IconPaperclip />
          </button>
        </div>
      </div>
    </div>
  );
}

export function Thread({
  id,
  tab,
  aid,
}: {
  id: string;
  tab?: string;
  aid?: string;
}) {
  const { api, go, scope, refresh } = useDesk();
  const read = useRead(
    scope + "/thread/" + id,
    async () => {
      const [session, turns, files] = await Promise.all([
        api.session(id),
        api.turns(id),
        api.artifacts(id),
      ]);
      const history =
        session.origin === "legacy"
          ? await api.all<{ role: string; text: string; id: string }>(
              "/api/conversations/" + id + "/history",
            )
          : [];
      return {
        session,
        history,
        turns: turns.sort((a, b) => a.created.localeCompare(b.created)),
        files,
      };
    },
    3500,
  );
  const data = read.data,
    last = data?.turns[data.turns.length - 1];
  const [live, setLive] = useState(""),
    [error, setError] = useState("");
  const retryRequest = useRef({ run: "", id: "", busy: false });
  useEffect(() => {
    let active = true,
      timer: ReturnType<typeof setTimeout>;
    const cacheKey = JSON.stringify(["portal-stream", scope, id, last?.id]);
    let cached = { since: 0, text: "" };
    try {
      cached = JSON.parse(sessionStorage.getItem(cacheKey) || "null") || cached;
    } catch {}
    let since = cached.since,
      stream = cached.text;
    setLive(stream);
    const rid = last?.id;
    if (!rid || last?.terminal || last?.interrupted) return;
    const poll = async () => {
      try {
        const r = await api.req<{
          events?: { text?: string; kind: string }[];
          nextSeq?: number;
        }>("/api/conversations/" + id + "/runs/" + rid + "?since=" + since);
        if (active) {
          since = Math.max(since, r.nextSeq ?? 0);
          for (const event of r.events || []) {
            if (event.kind === "turn_start") stream = "";
            if (event.kind === "text") stream += event.text || "";
          }
          setLive(stream);
          try {
            sessionStorage.setItem(
              cacheKey,
              JSON.stringify({ since, text: stream.slice(-80000) }),
            );
          } catch {}
          setError("");
        }
      } catch (e) {
        if (active) setError(message(e));
      } finally {
        if (active) timer = setTimeout(poll, 1300);
      }
    };
    void poll();
    return () => {
      active = false;
      clearTimeout(timer);
    };
  }, [api, scope, id, last?.id, last?.terminal, last?.interrupted]);
  const position = usePosition(scope + id, !!data);
  if (!data)
    return (
      <>
        <Notice error={read.error} retry={read.retry} />
        {!read.error && <p>Loading conversation…</p>}
      </>
    );
  const { session: s, turns, files } = data;
  const action = async (name: string) => {
    try {
      await api.post(
        "conversations/" + id + "/runs/" + s.lastRun + "/" + name,
        {},
      );
      read.retry();
      refresh();
    } catch (e) {
      setError(message(e));
    }
  };
  return (
    <div className={"thread-layout " + (tab ? "inspecting" : "")}>
      <section className="thread">
        <header className="bar">
          <button
            aria-label="Back"
            onClick={() => go(s.task ? "inbox" : "chats")}
          >
            <IconArrowLeft />
          </button>
          <Frog look={s.persona.appearance} />
          <div className="thread-heading">
            <b>{s.persona.name}</b>
            <small>
              {s.origin === "legacy"
                ? "Shared history"
                : s.audience === "team"
                  ? "Team"
                  : "Only me"}{" "}
              · {s.title}
            </small>
          </div>
          {s.task ? (
            <>
              <button onClick={() => go("c/" + id + "/brief")}>Brief</button>
              <button onClick={() => go("c/" + id + "/artifacts")}>
                Artifacts {files.length}
              </button>
            </>
          ) : (
            <>
              <button onClick={() => go("track/" + id)}>Track as task</button>
              <button
                aria-label="Conversation details"
                onClick={() => go("c/" + id + "/artifacts")}
              >
                <IconInfoCircle />
              </button>
            </>
          )}
        </header>
        <Notice error={read.error || error} retry={read.retry} />
        <div className="transcript" ref={position}>
          {data.history.map((m) => (
            <article
              className={m.role === "user" ? "outgoing" : "incoming-body"}
              key={m.id}
            >
              <Markdown text={m.text} />
            </article>
          ))}
          {turns.map((t) => (
            <Bubble
              key={t.id}
              turn={t}
              profile={s.persona}
              files={files.filter((a) => a.runId === t.id)}
              live={t.id === last?.id ? live : ""}
              open={(a) => go("c/" + id + "/artifact/" + a.id)}
            />
          ))}
        </div>
        <div className="run-actions" aria-live="polite">
          {s.task && (
            <span>
              {s.status} · {s.reason}
            </span>
          )}
          {last?.interrupted ? (
            <button onClick={() => void action("resume")}>
              Resume interrupted run
            </button>
          ) : s.status === "In progress" ? (
            <button onClick={() => void action("cancel")}>
              <IconPlayerStop size={13} />
              Stop
            </button>
          ) : s.status === "Failed" || s.status === "Needs review" ? (
            <button
              onClick={async () => {
                if (retryRequest.current.busy) return;
                if (retryRequest.current.run !== s.lastRun)
                  retryRequest.current = {
                    run: s.lastRun,
                    id: crypto.randomUUID().replace(/-/g, ""),
                    busy: false,
                  };
                retryRequest.current.busy = true;
                try {
                  await api.post("conversations/" + id + "/turns", {
                    requestId: retryRequest.current.id,
                    message:
                      "Continue the task: " + (s.brief || s.firstMessage),
                  });
                  read.retry();
                  refresh();
                } catch (e) {
                  setError(message(e));
                } finally {
                  retryRequest.current.busy = false;
                }
              }}
            >
              Try again
            </button>
          ) : null}
        </div>
        <Composer session={s} />
      </section>
      {tab && (
        <Inspector
          key={id + (aid || tab)}
          session={s}
          files={files}
          tab={tab}
          aid={aid}
          close={() => go("c/" + id)}
        />
      )}
    </div>
  );
}
