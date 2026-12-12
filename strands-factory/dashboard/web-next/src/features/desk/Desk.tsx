import { useEffect, useMemo, useState } from "react";
import { Link, useLocation, useNavigate } from "react-router-dom";
import {
  IconAdjustmentsHorizontal,
  IconAlertCircle,
  IconArrowRight,
  IconCheck,
  IconChevronRight,
  IconCircleCheck,
  IconClock,
  IconEdit,
  IconInbox,
  IconMessage,
  IconPlus,
  IconProgress,
  IconSearch,
  IconUsers,
} from "@tabler/icons-react";
import { loadConfig } from "../../api/config";
import { useAuth } from "../../auth/AuthContext";
import { sessionLink } from "../../lib/links";
import {
  DeskClient,
  basePersona,
  type Artifact,
  type Conversation,
  type Host,
  type Persona,
  type Status,
} from "./api";
import { DeskContext, useDesk, useRead, usePosition, Notice } from "./context";
import { Composer, LocationLabel, Thread } from "./Conversation";
import { Studio } from "./Studio";
import { Appearance, readAppearance } from "./Appearance";
import { Frog } from "./Frog";
import "./desk.css";

const statuses: Status[] = ["Needs review", "Failed", "In progress", "Done"];
const icons = [IconClock, IconAlertCircle, IconProgress, IconCircleCheck];
function StatusLabel({ value, count }: { value: Status; count?: number }) {
  const i = Math.max(0, statuses.indexOf(value)),
    Icon = icons[i];
  return (
    <span className={"status status-" + i}>
      <Icon size={15} />
      {value}
      {count !== undefined && <i>{count}</i>}
    </span>
  );
}
function Search({
  value,
  change,
}: {
  value: string;
  change: (v: string) => void;
}) {
  return (
    <label className="search-field">
      <IconSearch size={16} />
      <input
        type="search"
        aria-label="Search conversations"
        placeholder="Search"
        value={value}
        onChange={(e) => change(e.target.value)}
      />
    </label>
  );
}
function Chats({ phone = false }: { phone?: boolean }) {
  const { profiles, sessions, go, scope, api } = useDesk(),
    [q, search] = useState("");
  const legacy = useRead(scope + "legacy", () =>
    api.host === "cloud" ? api.listSessions() : Promise.resolve([]),
  );
  const rows = sessions.filter((s) =>
    (s.title + " " + s.persona.name).toLowerCase().includes(q.toLowerCase()),
  );
  const ref = usePosition(scope + "chats" + phone, true);
  const open = (p: Persona) => {
    const row = sessions.find((s) => s.persona.id === p.id);
    go(row ? "c/" + row.id : "new-chat/" + p.id);
  };
  return (
    <div className="history-list" ref={ref}>
      {phone && (
        <header>
          <h1>Chats</h1>
          <button aria-label="New chat" onClick={() => go("new-chat")}>
            <IconEdit />
          </button>
        </header>
      )}
      <small>Pinned</small>
      <div className="pins">
        {profiles.map((p) => (
          <button key={p.id} onClick={() => open(p)}>
            <span style={{ backgroundColor: "var(--chip)" }}>
              <Frog look={p.appearance} size={46} />
            </span>
            {p.name}
          </button>
        ))}
      </div>
      <h3>Conversations</h3>
      <Search value={q} change={search} />
      {!rows.length && !legacy.data?.length && (
        <p className="muted">
          {q
            ? "No matching conversations."
            : "Your conversations will appear here."}
        </p>
      )}
      {rows.map((s) => (
        <button className="chat-row" key={s.id} onClick={() => go("c/" + s.id)}>
          <Frog look={s.persona.appearance} size={38} />
          <span>
            <b>{s.title}</b>
            <small>{s.reason || s.firstMessage}</small>
          </span>
          <time>
            {new Date(s.updated).toLocaleDateString(undefined, {
              month: "short",
              day: "numeric",
            })}
          </time>
        </button>
      ))}
      {legacy.data
        ?.filter(
          (s) =>
            !s.session_id.startsWith("desk-") &&
            !sessions.some((row) => row.id === s.session_id) &&
            (s.title || s.description || s.session_id)
              .toLowerCase()
              .includes(q.toLowerCase()),
        )
        .map((s) => (
          <Link
            key={s.session_id}
            className="chat-row"
            to={sessionLink(s.session_id)}
          >
            <IconMessage size={20} />
            <span>
              <b>{s.title || s.description || s.session_id}</b>
              <small>
                {"Shared history · " +
                  (s.latest_prompt || "Deployment conversation")}
              </small>
            </span>
          </Link>
        ))}
    </div>
  );
}
function TaskPreview({ row }: { row: Conversation }) {
  const { api, go, scope } = useDesk(),
    files = useRead(scope + "/outputs/" + row.id + "/" + row.lastRun, () =>
      api.artifacts(row.id),
    );
  const a: Artifact | undefined = files.data?.[0];
  const proof = useRead(
    scope + "/excerpt/" + row.id + "/" + (a?.id || ""),
    async () =>
      a && a.type.startsWith("text/")
        ? await (await api.file(row.id, a)).slice(0, 800).text()
        : "",
  );
  return (
    <aside className="task-preview">
      <small>
        <IconInbox size={15} /> Task preview
      </small>
      <h2>{row.title}</h2>
      <div className="byline">
        <Frog look={row.persona.appearance} size={26} />
        {row.persona.name} · <LocationLabel local={row.location === "local"} />
      </div>
      {a && (
        <button
          className="output-cover"
          onClick={() => go("c/" + row.id + "/artifact/" + a.id)}
        >
          <span className="paper">
            <b>{a.name}</b>
            <small>{proof.data || a.type}</small>
          </span>
          <span>
            {a.name} <IconChevronRight />
          </span>
        </button>
      )}
      <StatusLabel value={row.status} />
      <p>{row.reason}</p>
      <button className="primary" onClick={() => go("c/" + row.id)}>
        Review task <IconArrowRight />
      </button>
    </aside>
  );
}
function Inbox({
  view,
  setView,
}: {
  view: string;
  setView: (v: string) => void;
}) {
  const { tasks, go, scope } = useDesk();
  const [selected, select] = useState(""),
    [filter, setFilter] = useState("");
  const row =
    tasks.find((s) => s.id === selected) ||
    statuses
      .map((status) => tasks.find((t) => t.status === status))
      .find(Boolean);
  const ref = usePosition(scope + view, true);
  return (
    <>
      <header className="bar">
        <small>
          <IconInbox /> Workspace <span>/</span> <b>Inbox</b>
        </small>
        <div>
          <button onClick={() => go("appearance")}>
            <IconAdjustmentsHorizontal /> View
          </button>
          <button className="primary" onClick={() => go("new-task")}>
            <IconPlus /> New task
          </button>
        </div>
      </header>
      <div className="inbox-body" ref={ref}>
        <div className="desk-heading">
          <div>
            <small>
              {new Date().toLocaleDateString(undefined, {
                weekday: "long",
                month: "long",
                day: "numeric",
              })}
            </small>
            <h1>Inbox</h1>
          </div>
          <div className="segment">
            {["mine", "team"].map((v) => (
              <button
                key={v}
                aria-pressed={view === v}
                onClick={() => setView(v)}
              >
                {v === "mine" ? "Mine" : "Team"}
              </button>
            ))}
          </div>
        </div>
        <div className="mobile-filters">
          {statuses.map((s) => (
            <button
              key={s}
              aria-pressed={s === filter}
              onClick={() => setFilter(s === filter ? "" : s)}
            >
              <StatusLabel
                value={s}
                count={tasks.filter((t) => t.status === s).length}
              />
            </button>
          ))}
        </div>
        <div className="review-desk">
          <div className="queue">
            {statuses.map((s) => (
              <section
                key={s}
                className={filter && filter !== s ? "filtered" : ""}
              >
                <StatusLabel
                  value={s}
                  count={tasks.filter((t) => t.status === s).length}
                />
                {tasks
                  .filter((t) => t.status === s)
                  .map((t) => (
                    <button
                      key={t.id}
                      className={
                        "queue-row " +
                        (t.id === row?.id
                          ? "selected status-bg-" + statuses.indexOf(s)
                          : "")
                      }
                      onClick={() =>
                        matchMedia("(max-width: 1000px)").matches
                          ? go("c/" + t.id)
                          : select(t.id)
                      }
                    >
                      <span>
                        <b>{t.title}</b>
                        <small>{t.reason}</small>
                      </span>
                      <IconChevronRight size={15} />
                    </button>
                  ))}
                {!tasks.some((t) => t.status === s) && (
                  <p className="empty-group">
                    No tasks{" "}
                    {s === "In progress"
                      ? "in progress"
                      : s === "Done"
                        ? "completed"
                        : s === "Failed"
                          ? "failed"
                          : "to review"}
                    .
                  </p>
                )}
              </section>
            ))}
          </div>
          {row ? (
            <TaskPreview key={row.id} row={row} />
          ) : (
            <aside className="task-preview empty">
              <IconInbox size={35} />
              <h2>No tracked tasks yet</h2>
              <p>
                {view === "team"
                  ? "Shared tasks will appear here."
                  : "Start a task or track a conversation to follow its progress."}
              </p>
              <button className="primary" onClick={() => go("new-task")}>
                New task
              </button>
            </aside>
          )}
        </div>
      </div>
    </>
  );
}
function Track({ id }: { id: string }) {
  const { api, go, scope } = useDesk(),
    state = useRead(scope + "/tracking/" + id, () => api.session(id));
  useEffect(() => {
    if (state.data?.task) go("c/" + id);
  }, [id, state.data, go]);
  return state.data ? (
    <Composer kind="task" session={state.data} tracking />
  ) : (
    <Notice error={state.error} retry={state.retry} />
  );
}

export function DeskPage() {
  const config = useRead("config", loadConfig),
    auth = useAuth(),
    loc = useLocation();
  const [, prefix, target, ...rest] = loc.pathname.split("/");
  if (!config.data) return <p>Loading portal…</p>;
  if (auth.enabled && !auth.authenticated)
    return (
      <main className="entry-state">
        <h1>Strandly</h1>
        <button onClick={auth.login}>Sign in to your workspace</button>
      </main>
    );
  const loopback = !!config.data.loopback,
    host =
      prefix === "desk" && target === "local"
        ? "local"
        : prefix === "desk" && target === "cloud"
          ? "cloud"
          : loopback
            ? "local"
            : "cloud";
  if ((host === "local" && !loopback) || !config.data.apiBase)
    return (
      <main className="entry-state">
        <h1>Workspace unavailable</h1>
        <p>
          {host === "local"
            ? "Open the local launcher on your machine."
            : "Connect a deployment or open strands-factory ui."}
        </p>
        <Link to="/today">Open dashboard</Link>
      </main>
    );
  return (
    <Workspace
      key={host + auth.identity?.username}
      host={host}
      base={
        config.data.apiBase + (loopback && host === "cloud" ? "/cloud" : "")
      }
      parts={rest}
      loopback={loopback}
    />
  );
}
function Workspace({
  host,
  base,
  parts,
  loopback,
}: {
  host: Host;
  base: string;
  parts: string[];
  loopback: boolean;
}) {
  const navigate = useNavigate(),
    api = useMemo(
      () => new DeskClient(base, host, loopback),
      [base, host, loopback],
    );
  const [view, setView] = useState("mine"),
    [prefs, appearance] = useState(readAppearance);
  const identity =
    useAuth().identity?.username ||
    (loopback ? sessionStorage.getItem("strandly.launch") : "");
  const caps = useRead(base + identity, () => api.caps());
  const list = useRead(
    base + identity + view,
    async () => {
      const [mine, team, profiles] = await Promise.all([
        api.sessions("mine"),
        host === "cloud" ? api.sessions("team") : Promise.resolve([]),
        api.profiles(),
      ]);
      const tasks = (view === "team" ? team : mine).filter((t) => t.task);
      const sorted = (rows: Conversation[]) =>
        rows.sort((a, b) => b.updated.localeCompare(a.updated));
      return {
        sessions: sorted([
          ...new Map([...mine, ...team].map((s) => [s.id, s])).values(),
        ]),
        tasks: sorted(tasks),
        profiles: [{ ...basePersona, location: host }, ...profiles],
      };
    },
    9000,
  );
  const area = parts[0] || "inbox",
    id = parts[1] || "",
    go = (p: string, h = host) => navigate("/desk/" + h + "/" + p);
  const prefsChange = (next: typeof prefs) => appearance(next);
  useEffect(() => {
    if (area !== "appearance") appearance(readAppearance());
  }, [area]);
  const data = list.data,
    profileList = data?.profiles || [{ ...basePersona, location: host }];
  const connect = loopback && (!!caps.data?.cloud || host === "cloud"),
    scope =
      base + ":" + caps.data?.owner + ":" + (caps.data?.connectionId || "");
  const ctx = {
    api,
    caps: caps.data!,
    profiles: profileList,
    sessions: data?.sessions || [],
    tasks: data?.tasks || [],
    scope,
    go,
    refresh: list.retry,
    connect,
  };
  if (!caps.data)
    return (
      <main className="entry-state">
        <h1>Workspace</h1>
        {caps.error ? (
          <>
            <Notice error={caps.error} retry={caps.retry} />
            {loopback && (
              <button onClick={() => go("inbox", "local")}>
                Open local workspace
              </button>
            )}
          </>
        ) : (
          <p>Connecting…</p>
        )}
      </main>
    );
  const nav = (path: string, label: string, Icon: typeof IconInbox) => (
    <button
      aria-current={area === path ? "page" : undefined}
      onClick={() => go(path)}
    >
      <Icon size={19} />
      {label}
    </button>
  );
  return (
    <DeskContext.Provider value={ctx}>
      <div
        className="workspace"
        data-theme={prefs.theme}
        data-accent={prefs.accent}
        data-font={prefs.font}
        data-density={prefs.density}
      >
        <aside className="desk-sidebar">
          <header>
            <span className="brand-icon">
              <Frog size={30} look={basePersona.appearance} />
            </span>
            <b>Strandly</b>
            <button aria-label="New chat" onClick={() => go("new-chat")}>
              <IconEdit size={18} />
            </button>
          </header>
          <nav>
            {nav("inbox", "Inbox", IconInbox)}
            {nav("strandlys", "Strandlys", IconUsers)}
          </nav>
          <Chats />
          <footer>
            <div className="account-dot">
              <IconCheck size={16} />
            </div>
            <div>
              <b>{host === "local" ? "Local workspace" : "My workspace"}</b>
              <small>
                {host === "local" ? "This machine" : "Cloud deployment"}
              </small>
            </div>
            <button
              aria-label="Appearance and settings"
              onClick={() => go("appearance")}
            >
              <IconAdjustmentsHorizontal />
            </button>
          </footer>
        </aside>
        <main className="desk-main">
          <Notice error={list.error} retry={list.retry} />
          {!data && !list.error ? (
            <p role="status">Loading workspace…</p>
          ) : area === "new-chat" ? (
            <>
              <header className="bar">
                <button onClick={() => go("chats")}>‹ Chats</button>
                <span>New chat</span>
              </header>
              <Composer key={area + id} initialProfile={id} />
            </>
          ) : area === "new-task" ? (
            <Composer key={area} kind="task" />
          ) : area === "c" ? (
            <Thread key={id} id={id} tab={parts[2]} aid={parts[3]} />
          ) : area === "track" ? (
            <Track key={id} id={id} />
          ) : area === "chats" ? (
            <Chats phone />
          ) : area === "edit" ? (
            id && !profileList.find((p) => p.id === id) ? (
              <p>Strandly unavailable.</p>
            ) : (
              <Studio key={id} initial={profileList.find((p) => p.id === id)} />
            )
          ) : area === "strandlys" ? (
            <>
              <header className="bar">
                <span>Library</span>
                <button className="primary" onClick={() => go("edit")}>
                  <IconPlus /> Create Strandly
                </button>
              </header>
              <div className="library">
                <h1>Strandlys</h1>
                <div className="gallery">
                  {profileList.map((p) => (
                    <article key={p.id}>
                      <div className={"portrait " + p.appearance.color}>
                        <Frog look={p.appearance} size={135} />
                      </div>
                      <h2>{p.name}</h2>
                      <small>
                        <LocationLabel local={p.location === "local"} />
                      </small>
                      <div>
                        <button onClick={() => go("new-chat/" + p.id)}>
                          New chat
                        </button>
                        {p.id !== "default" && (
                          <button onClick={() => go("edit/" + p.id)}>
                            Edit
                          </button>
                        )}
                      </div>
                    </article>
                  ))}
                </div>
              </div>
            </>
          ) : area === "appearance" ? (
            <>
              <Appearance
                value={prefs}
                onChange={prefsChange}
                back={() => go("inbox")}
              />
              <div className="other-pages">
                {connect && (
                  <button
                    onClick={() =>
                      go("inbox", host === "cloud" ? "local" : "cloud")
                    }
                  >
                    Open {host === "cloud" ? "local" : "cloud"} workspace
                  </button>
                )}
                {host === "cloud" &&
                  [
                    "today",
                    "strandly",
                    "schedules",
                    "issues",
                    "pulls",
                    "settings",
                  ].map((p) => (
                    <Link key={p} to={"/" + p}>
                      {p === "strandly" ? "Session history" : p}
                    </Link>
                  ))}
              </div>
            </>
          ) : (
            <Inbox view={view} setView={setView} />
          )}
        </main>
        <nav
          className={
            "phone-nav " +
            (["c", "new-chat", "edit", "track"].includes(area) ? "drilled" : "")
          }
        >
          {nav("inbox", "Inbox", IconInbox)}
          {nav("new-task", "New task", IconPlus)}
          {nav("chats", "Chats", IconMessage)}
          {nav("strandlys", "Strandlys", IconUsers)}
        </nav>
      </div>
    </DeskContext.Provider>
  );
}
