import { useEffect, useId, useRef, useState } from "react";
import { IconCheck, IconSearch, IconX } from "@tabler/icons-react";
import {
  hintModels,
  type Capabilities,
  type Choice,
  type Persona,
} from "./api";

export const inherit: Choice = { model: "@inherit", effort: "@inherit" };
export function resolveChoice(value: Choice, p: Choice): Choice {
  return {
    model: value.model === "@inherit" ? p.model : value.model,
    effort: value.effort === "@inherit" ? p.effort : value.effort,
  };
}
const levels = ["low", "medium", "high", "xhigh", "max"];
const labels: Record<string, string> = {
  low: "Low",
  medium: "Medium",
  high: "High",
  xhigh: "Extra high",
  max: "Max",
  auto: "Auto",
  "": "Auto",
};
export function modelName(id: string) {
  const known = ["Opus", "Fable", "Haiku"];
  const i = hintModels.indexOf(id);
  return i < 0
    ? id.split("/").slice(1).join("/") || id || "Deployment default"
    : "Claude " + known[i] + (i === 1 ? " 5.2" : " 5.5");
}
export function ModelLens({
  value,
  onChange,
  profile,
  caps,
  focus = false,
  onClose,
  onApply,
}: {
  value: Choice;
  onChange: (v: Choice) => void;
  profile?: Persona;
  caps: Capabilities;
  focus?: boolean;
  onClose?: () => void;
  onApply?: () => void;
}) {
  const [query, setQuery] = useState(""),
    [custom, setCustom] = useState(false),
    [cursor, setCursor] = useState(0);
  const input = useRef<HTMLInputElement>(null),
    listId = useId();
  useEffect(() => {
    if (focus && matchMedia("(min-width: 760px)").matches)
      input.current?.focus();
  }, [focus]);
  const ids = Array.from(
    new Set([
      ...caps.models,
      ...hintModels,
      ...(value.model && !value.model.startsWith("@") ? [value.model] : []),
    ]),
  );
  const named = ids.map((id) => ({
    id,
    name: modelName(id),
    group: id.startsWith("bedrock/")
      ? "Anthropic · Amazon Bedrock"
      : id.split("/")[0],
    detail: id,
  }));
  const defaults = [
    ...(profile
      ? [
          {
            id: "@inherit",
            name: profile.name + "’s default",
            group: "Defaults",
            detail: profile.model || caps.defaultModel,
          },
        ]
      : []),
    {
      id: "",
      name: "Deployment default",
      group: "Defaults",
      detail: caps.defaultModel,
    },
  ];
  const rows = [...named, ...defaults].filter((r) =>
    (r.name + " " + r.id + " " + r.group + " " + r.detail)
      .toLowerCase()
      .includes(query.trim().toLowerCase()),
  );
  const selected = resolveChoice(value, profile || { model: "", effort: "" });
  const stops = caps.efforts?.[selected.model || caps.defaultModel] || levels;
  const active = Math.max(0, Math.min(cursor, rows.length - 1));
  function choose(id: string) {
    onChange({ ...value, model: id });
    setCustom(false);
  }
  return (
    <section
      className="lens"
      aria-label="Model and reasoning"
      onKeyDown={(e) => {
        if (e.key === "Escape" && onClose) {
          e.preventDefault();
          onClose();
        }
      }}
    >
      {onClose && (
        <header>
          <strong>Model &amp; reasoning</strong>
          <button aria-label="Close model picker" onClick={onClose}>
            <IconX size={18} />
          </button>
        </header>
      )}
      <div className="lens-list">
        <label className="search-field">
          <IconSearch size={16} />
          <input
            ref={input}
            type="search"
            role="combobox"
            aria-label="Search models"
            aria-expanded="true"
            aria-controls={listId}
            aria-activedescendant={rows.length ? listId + active : undefined}
            value={query}
            placeholder="Search models"
            onChange={(e) => {
              setQuery(e.target.value);
              setCursor(0);
            }}
            onKeyDown={(e) => {
              if (e.key === "Enter" && rows.length) {
                e.preventDefault();
                choose(rows[active].id);
              }
              if (e.key === "ArrowDown" || e.key === "ArrowUp") {
                e.preventDefault();
                setCursor(
                  Math.max(
                    0,
                    Math.min(
                      active + (e.key === "ArrowDown" ? 1 : -1),
                      rows.length - 1,
                    ),
                  ),
                );
              }
            }}
          />
        </label>
        <div role="listbox" id={listId} aria-label="Models">
          {rows.map((r, i) => (
            <div key={r.id}>
              {(i === 0 || rows[i - 1].group !== r.group) && (
                <small className="model-group">{r.group}</small>
              )}
              <button
                type="button"
                role="option"
                aria-selected={value.model === r.id}
                id={listId + i}
                title={r.detail}
                className={query && i === active ? "focused" : ""}
                onClick={() => choose(r.id)}
              >
                {r.name}
                {value.model === r.id && <IconCheck size={16} />}
              </button>
            </div>
          ))}
        </div>
        {!rows.length && <p>No matching models.</p>}
        <button className="custom-id" onClick={() => setCustom(!custom)}>
          ＋ Use a custom model ID
        </button>
        {custom && (
          <input
            aria-label="Custom model ID"
            placeholder="provider/model-id"
            value={value.model.startsWith("@") ? "" : value.model}
            onChange={(e) => onChange({ ...value, model: e.target.value })}
          />
        )}
        <small className="model-id" title={selected.model || caps.defaultModel}>
          {selected.model || caps.defaultModel}
        </small>
      </div>
      <div className="reason">
        <div className="glass" aria-hidden="true">
          {levels.map((l, i) => (
            <i
              key={l}
              style={{
                bottom: i * 4,
                opacity: i <= levels.indexOf(selected.effort) ? 1 : 0.18,
              }}
            />
          ))}
        </div>
        <div>
          <div className="reason-controls">
            <small>Reasoning</small>
            {profile && (
              <button
                aria-pressed={value.effort === "@inherit"}
                onClick={() => onChange({ ...value, effort: "@inherit" })}
              >
                Inherit
              </button>
            )}
            <button
              aria-pressed={value.effort === "auto" || value.effort === ""}
              onClick={() => onChange({ ...value, effort: "auto" })}
            >
              Auto
            </button>
          </div>
          <b>
            {value.effort === "@inherit" ? "Inherited · " : ""}
            {labels[selected.effort || caps.defaultEffort || "auto"] ||
              selected.effort}
          </b>
          {stops.length > 0 && (
            <>
              <input
                type="range"
                aria-label="Reasoning effort"
                aria-valuetext={labels[selected.effort] || "Inherited"}
                min={0}
                max={stops.length - 1}
                value={Math.max(0, stops.indexOf(selected.effort))}
                onChange={(e) =>
                  onChange({ ...value, effort: stops[Number(e.target.value)] })
                }
                onPointerUp={(e) =>
                  onChange({
                    ...value,
                    effort: stops[Number(e.currentTarget.value)],
                  })
                }
              />
              <div className="range-labels">
                <span>{labels[stops[0]]}</span>
                <span>{labels[stops[stops.length - 1]]}</span>
              </div>
            </>
          )}
        </div>
      </div>
      {onApply && (
        <footer>
          <small>{caps.host === "local" ? "This machine" : "Cloud"}</small>
          <button className="primary" onClick={onApply}>
            Apply
          </button>
        </footer>
      )}
    </section>
  );
}
