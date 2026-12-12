import { LiveApi, presignedPost } from "../../api/client";
import { MODEL_SUGGESTIONS } from "../../lib/modelChoice";
import type { ChatAttachment, UploadTicket } from "../../api/types";

export type Host = "cloud" | "local";
export type Status = "Needs review" | "Failed" | "In progress" | "Done";
export type Choice = { model: string; effort: string };
export type Look = { dimension: "2D" | "3D"; color: string; accessory: string };
export type Persona = Choice & {
  id: string;
  version: number;
  name: string;
  instructions: string;
  mode: "append" | "replace";
  personality: string;
  voice: string;
  location: Host;
  appearance: Look;
};
export type Conversation = Choice & {
  origin?: string;
  id: string;
  title: string;
  firstMessage: string;
  location: Host;
  workspace: string;
  audience: "private" | "team";
  persona: Persona;
  lastRun: string;
  created: string;
  updated: string;
  task: boolean;
  brief?: string;
  assignmentModel?: Choice;
  goal?: string;
  attempts?: number;
  status: Status;
  reason: string;
  effective: Choice;
};
export type Turn = Choice & {
  id: string;
  created: string;
  message: string;
  attachments: ChatAttachment[];
  reply?: string;
  status?: Status;
  reason?: string;
  interrupted?: boolean;
  terminal?: boolean;
  effective: Choice;
};
export type Artifact = {
  id: string;
  name: string;
  runId: string;
  type: string;
  size: number;
  attempt: number;
  created: string;
};
export type Capabilities = {
  host: Host;
  owner: string;
  workspace: string;
  connectionId?: string;
  tools: string[];
  models: string[];
  efforts?: Record<string, string[]>;
  defaultModel: string;
  defaultEffort?: string;
  cloud?: boolean;
};
export type Submit = Partial<Choice> & {
  requestId: string;
  message: string;
  attachments?: ChatAttachment[];
  profileId?: string;
  audience?: string;
  location?: Host;
  goal?: string;
  attempts?: number;
  launchProfile?: Persona;
};

export const basePersona: Persona = {
  id: "default",
  version: 1,
  name: "Strandly",
  instructions: "",
  mode: "append",
  personality: "deployment",
  voice: "",
  model: "",
  effort: "",
  location: "cloud",
  appearance: { dimension: "2D", color: "Sprout", accessory: "none" },
};
export const uid = () => crypto.randomUUID().replace(/-/g, "");
export const hintModels = MODEL_SUGGESTIONS;

export function launcherToken() {
  return location.hostname === "127.0.0.1"
    ? sessionStorage.getItem("strandly.launch")
    : null;
}

export class DeskClient extends LiveApi {
  constructor(
    readonly base: string,
    readonly host: Host,
    readonly loopback: boolean,
  ) {
    super(base);
  }

  async all<T>(path: string): Promise<T[]> {
    const items: T[] = [];
    let cursor = "";
    do {
      const page: { items: T[]; next?: string } = await this.req(
        path +
          (cursor
            ? (path.includes("?") ? "&" : "?") +
              "after=" +
              encodeURIComponent(cursor)
            : ""),
      );
      items.push(...page.items);
      cursor = page.next || "";
    } while (cursor);
    return items;
  }
  target(host: Host) {
    if (host === this.host) return this;
    if (!this.loopback)
      throw Error("Open the local launcher to use this machine.");
    return new DeskClient(
      location.origin + (host === "cloud" ? "/cloud" : ""),
      host,
      true,
    );
  }
  caps() {
    return this.req<Capabilities>("/api/capabilities");
  }
  profiles() {
    return this.all<Persona>("/api/profiles");
  }
  save(p: Persona) {
    const creating = p.version === 0;
    return this.req<Persona>("/api/profiles" + (creating ? "" : "/" + p.id), {
      method: creating ? "POST" : "PUT",
      body: JSON.stringify({ ...p, requestId: p.id }),
    });
  }
  sessions(view: string, tasks = false) {
    return this.all<Conversation>(
      "/api/" + (tasks ? "tasks" : "conversations") + "?view=" + view,
    );
  }
  session(id: string) {
    return this.req<Conversation>(
      "/api/conversations/" + encodeURIComponent(id),
    );
  }
  turns(id: string) {
    return this.all<Turn>(
      "/api/conversations/" + encodeURIComponent(id) + "/turns",
    );
  }
  artifacts(id: string) {
    return this.req<{ items: Artifact[] }>(
      "/api/conversations/" + encodeURIComponent(id) + "/artifacts",
    ).then((r) => r.items);
  }
  async file(id: string, a: Artifact): Promise<Blob> {
    if (this.loopback && this.host === "cloud") {
      const response = await fetch(
        this.base + "/api/conversations/" + id + "/files/" + a.id,
        { headers: { authorization: "Bearer " + launcherToken() } },
      );
      if (!response.ok)
        throw Error(
          "Cloud download unavailable. Retry to request a fresh link.",
        );
      return new Blob([await response.arrayBuffer()], { type: a.type });
    }
    const ticket = await this.req<{ url?: string; path?: string }>(
      "/api/conversations/" + id + "/artifacts/" + a.id + "/download",
    );
    const local =
      this.loopback &&
      this.host === "local" &&
      ticket.path?.startsWith("/api/conversations/");
    if (!local && (!ticket.url || new URL(ticket.url).protocol !== "https:"))
      throw Error("Download unavailable");
    const r = await fetch(
      local ? this.base + ticket.path : ticket.url!,
      local ? { headers: { authorization: "Bearer " + launcherToken() } } : {},
    );
    if (!r.ok) throw Error("Download unavailable. Request a fresh link.");
    return new Blob([await r.arrayBuffer()], { type: a.type });
  }
  post<T>(path: string, body: unknown) {
    return this.req<T>("/api/" + path, {
      method: "POST",
      body: JSON.stringify(body),
    });
  }
  async attach(
    sid: string,
    requestId: string,
    file: File,
  ): Promise<ChatAttachment> {
    const body = {
      session_id: sid,
      requestId,
      name: file.name,
      size: file.size,
      contentType: file.type || "application/octet-stream",
    };
    if (this.loopback) {
      const data = await new Promise<string>((resolve, reject) => {
        const r = new FileReader();
        r.onerror = () => reject(r.error);
        r.onload = () => resolve(String(r.result).split(",")[1]);
        r.readAsDataURL(file);
      });
      return this.post("chat/uploads", { ...body, data });
    }
    const t = await this.post<UploadTicket>("chat/uploads", body);
    await presignedPost(t, file);
    return {
      name: t.name,
      uploadId: t.uploadId,
      size: t.size,
      contentType: t.contentType,
    };
  }
}
