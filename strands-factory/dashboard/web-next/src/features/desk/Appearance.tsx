import { useState } from "react";
import { IconArrowLeft } from "@tabler/icons-react";
export const defaults = {
  theme: "system",
  accent: "fern",
  font: "Lato",
  density: "comfortable",
};
type Prefs = typeof defaults;
const options = {
  theme: ["system", "light", "dark"],
  accent: ["fern", "iris", "clay"],
  font: ["Lato", "System", "Georgia", "Monospace"],
  density: ["comfortable", "compact"],
};
export function readAppearance(): Prefs {
  try {
    return {
      ...defaults,
      ...JSON.parse(localStorage.getItem("strandly.appearance") || "{}"),
    };
  } catch {
    return defaults;
  }
}
export function Appearance({
  value,
  onChange,
  back,
}: {
  value: Prefs;
  onChange: (p: Prefs) => void;
  back: () => void;
}) {
  const [saved, setSaved] = useState(readAppearance),
    [request, setRequest] = useState(""),
    [notice, setNotice] = useState("");
  const pending = JSON.stringify(saved) !== JSON.stringify(value);
  const tryRequest = () => {
    const edit = { ...value };
    let found = false;
    for (const key of Object.keys(options) as (keyof Prefs)[])
      for (const v of options[key])
        if (new RegExp("\\b" + v + "\\b", "i").test(request)) {
          edit[key] = v;
          found = true;
        }
    if (found) {
      onChange(edit);
      setNotice("");
    } else setNotice("Choose a theme, accent, font or density shown here.");
  };
  return (
    <>
      <header className="bar">
        <button onClick={back}>
          <IconArrowLeft /> Settings
        </button>
      </header>
      <div className="settings-content">
        <h1>Appearance</h1>
        {Object.entries(options).map(([key, values]) => (
          <label key={key}>
            {key === "font" ? "Typeface" : key}
            <select
              value={value[key as keyof Prefs]}
              onChange={(e) => onChange({ ...value, [key]: e.target.value })}
            >
              {values.map((v) => (
                <option key={v}>{v}</option>
              ))}
            </select>
          </label>
        ))}
        <label>
          Try an appearance request
          <input
            value={request}
            onChange={(e) => setRequest(e.target.value)}
            placeholder="Use a dark theme and compact spacing"
          />
        </label>
        <button onClick={tryRequest}>Preview request</button>
        {notice && <p role="status">{notice}</p>}
        {pending && (
          <div className="preview-actions" aria-live="polite">
            <span>Previewing appearance</span>
            <button onClick={() => onChange(saved)}>Undo</button>
            <button
              className="primary"
              onClick={() => {
                localStorage.setItem(
                  "strandly.appearance",
                  JSON.stringify(value),
                );
                setSaved(value);
              }}
            >
              Keep
            </button>
          </div>
        )}
      </div>
    </>
  );
}
