import { useState } from "react";
import {
  IconArrowLeft,
  IconRotate,
  IconDeviceLaptop,
  IconCloud,
} from "@tabler/icons-react";
import { basePersona, uid, type Persona, type Look } from "./api";
import { useDesk, message, Notice } from "./context";
import { colors, Frog } from "./Frog";
import { ModelLens } from "./ModelLens";

const samples: Record<string, string> = {
  deployment: "The patch is ready. All 18 tests passed.",
  Jarvis: "The patch is in place. All 18 tests passed, as requested.",
  Chill: "Looks good. The patch is in and all 18 tests passed.",
  Terse: "Patched. 18 tests passed.",
  Hype: "It’s in! All 18 tests passed.",
};

export function Studio({ initial }: { initial?: Persona }) {
  const { api, caps, go, refresh, connect } = useDesk();
  const [p, set] = useState<Persona>(
    () =>
      initial || {
        ...basePersona,
        id: uid(),
        version: 0,
        name: "",
        location: caps.host,
      },
  );
  const [tab, setTab] = useState("Behavior"),
    [angle, rotate] = useState(0),
    [error, setError] = useState(""),
    [saving, setSaving] = useState(false);
  const look = (update: Partial<Look>) =>
    set({ ...p, appearance: { ...p.appearance, ...update } });
  const save = async () => {
    setSaving(true);
    try {
      await api.save(p);
      refresh();
      go("strandlys");
    } catch (e) {
      setError(message(e));
    } finally {
      setSaving(false);
    }
  };
  return (
    <section className="studio">
      <header className="bar">
        <button onClick={() => go("strandlys")}>
          <IconArrowLeft /> Strandly studio
        </button>
        <button
          className="primary"
          disabled={!p.name.trim() || saving}
          onClick={save}
        >
          Save Strandly
        </button>
      </header>
      <Notice error={error} />
      <div className="studio-grid">
        <section>
          <div
            className="poster"
            style={{
              background:
                "linear-gradient(130deg, color-mix(in srgb," +
                colors[p.appearance.color] +
                " 45%, #ffffdc), " +
                colors[p.appearance.color] +
                ")",
            }}
          >
            <div className="poster-tools">
              <span>
                {p.location === "local" ? <IconDeviceLaptop /> : <IconCloud />}
                {p.location === "local" ? "This machine" : "Cloud"}
              </span>
              <div className="segment">
                {(["2D", "3D"] as const).map((dim) => (
                  <button
                    aria-pressed={p.appearance.dimension === dim}
                    onClick={() => look({ dimension: dim })}
                    key={dim}
                  >
                    {dim}
                  </button>
                ))}
              </div>
            </div>
            <div className="poster-name">{p.name || "Strandly"}</div>
            <div className="poster-frog">
              <Frog look={p.appearance} size={248} yaw={angle} />
            </div>
            <div className="poster-foot">
              <small>{p.appearance.color}</small>
              {p.appearance.dimension === "3D" && (
                <button onClick={() => rotate((a) => (a + 30) % 360)}>
                  <IconRotate /> Rotate
                </button>
              )}
            </div>
          </div>
          <div className="split">
            <b>Body color</b>
            <div className="swatches">
              {Object.entries(colors).map(([name, color]) => (
                <button
                  key={name}
                  aria-label={name}
                  title={name}
                  aria-pressed={p.appearance.color === name}
                  style={{ backgroundColor: color }}
                  onClick={() => look({ color: name })}
                />
              ))}
            </div>
          </div>
          <h3>Accessory</h3>
          <div className="accessories">
            {["none", "glasses", "headphones", "crown", "scarf"].map((a) => (
              <button
                aria-pressed={p.appearance.accessory === a}
                key={a}
                onClick={() => look({ accessory: a })}
              >
                <Frog size={40} look={{ ...p.appearance, accessory: a }} />
                {a}
              </button>
            ))}
          </div>
        </section>
        <section className="studio-fields">
          <div className="segment">
            {["Behavior", "Model & host"].map((t) => (
              <button
                key={t}
                aria-pressed={tab === t}
                onClick={() => setTab(t)}
              >
                {t}
              </button>
            ))}
          </div>
          {tab === "Behavior" ? (
            <>
              <label>
                Name
                <input
                  maxLength={80}
                  placeholder="Name your Strandly"
                  value={p.name}
                  onChange={(e) => set({ ...p, name: e.target.value })}
                />
              </label>
              <h2>Personality</h2>
              <div className="voice-choices">
                {[...Object.keys(samples), "custom"].map((v) => (
                  <button
                    aria-pressed={p.personality === v}
                    key={v}
                    onClick={() =>
                      set({
                        ...p,
                        personality: v,
                        voice:
                          v === "custom"
                            ? p.personality === "custom"
                              ? p.voice
                              : ""
                            : "",
                      })
                    }
                  >
                    {v === "deployment" ? "Default" : v}
                  </button>
                ))}
              </div>
              {p.personality === "custom" ? (
                <label>
                  Custom voice
                  <textarea
                    value={p.voice}
                    onChange={(e) => set({ ...p, voice: e.target.value })}
                  />
                </label>
              ) : (
                <blockquote>{samples[p.personality]}</blockquote>
              )}
              <h2>Instructions</h2>
              <label>
                How should it work?
                <textarea
                  rows={5}
                  maxLength={8000}
                  value={p.instructions}
                  onChange={(e) => set({ ...p, instructions: e.target.value })}
                />
              </label>
              <label>
                Instruction mode
                <select
                  value={p.mode}
                  onChange={(e) =>
                    set({ ...p, mode: e.target.value as Persona["mode"] })
                  }
                >
                  <option value="append">
                    Append to default role instructions
                  </option>
                  <option value="replace">
                    Replace default role instructions
                  </option>
                </select>
              </label>
            </>
          ) : (
            <>
              <label>
                Runs on
                <select
                  value={p.location}
                  onChange={(e) =>
                    set({
                      ...p,
                      location: e.target.value as Persona["location"],
                    })
                  }
                >
                  <option value="cloud">Cloud</option>
                  {(connect ||
                    caps.host === "local" ||
                    p.location === "local") && (
                    <option value="local">This machine</option>
                  )}
                </select>
              </label>
              <h2>Model &amp; reasoning</h2>
              <ModelLens
                caps={caps}
                value={p}
                onChange={(v) => set({ ...p, ...v })}
              />
            </>
          )}
        </section>
      </div>
    </section>
  );
}
