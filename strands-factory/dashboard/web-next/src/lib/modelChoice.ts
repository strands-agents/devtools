/**
 * The chat model a user chose: free text, persisted per browser (localStorage) and sent with each turn.
 *
 * The portal checks nothing beyond trimming: the runtime hands the strings to the harness model
 * resolution, and the chat shows its refusal (dashboard/api handler.py `_chat_model`). The
 * suggestions are examples, not a list of what is allowed.
 */

const STORAGE_KEY = "strandly.chatModel";

/** A chosen model and effort; `""` is the deployment's default for either. */
export interface ModelSelection {
  model: string;
  effort: string;
}

export const DEFAULT_SELECTION: ModelSelection = { model: "", effort: "" };

const FULL_EFFORTS = ["low", "medium", "high", "xhigh", "max", "auto"];

/**
 * Suggested models, each with the efforts to suggest for it: the levels the harness model
 * resolution (strands-harness `_bedrock_levels`) accepts for that model, plus `auto`. The first is
 * the harness default. Amazon Ergo runs only in accounts with access to it. Hints only; any harness
 * model string and effort may be typed.
 */
export const MODEL_EFFORTS: Record<string, string[]> = {
  "bedrock/global.anthropic.claude-opus-5-5": FULL_EFFORTS,
  "bedrock/global.anthropic.claude-opus-5-6": FULL_EFFORTS,
  "bedrock/global.anthropic.claude-sonnet-5-6": FULL_EFFORTS,
  "bedrock/global.anthropic.claude-sonnet-5-5": FULL_EFFORTS,
  "bedrock/global.anthropic.claude-haiku-5-5": FULL_EFFORTS,
  "bedrock/global.anthropic.claude-fable-5-2": FULL_EFFORTS,
  "bedrock/global.openai.gpt-6.2-astra": FULL_EFFORTS,
  "bedrock/global.openai.gpt-6.2-sol": FULL_EFFORTS,
  "bedrock/global.openai.gpt-6.1-terra": FULL_EFFORTS,
  "bedrock/global.amazon.ergo-1.0": FULL_EFFORTS,
  "bedrock/global.amazon.nova-2-lite-v1:0": ["low", "medium", "high", "auto"],
  "bedrock/global.xai.grok-4.7": ["low", "medium", "high", "xhigh", "auto"],
};

export const MODEL_SUGGESTIONS = Object.keys(MODEL_EFFORTS);

/** Harness effort levels to suggest for a model off the list; empty runs the model's default effort. */
export const EFFORT_SUGGESTIONS = FULL_EFFORTS;

/** The efforts to suggest for `model`: its own levels when it is a suggested model. */
export function effortSuggestions(model: string): string[] {
  return MODEL_EFFORTS[model.trim()] ?? EFFORT_SUGGESTIONS;
}

/** `selection` on `model`, dropping an effort that suggested model does not accept. */
export function withModel(selection: ModelSelection, model: string): ModelSelection {
  const offered = MODEL_EFFORTS[model.trim()];
  const effort = selection.effort.trim();
  return { model, effort: offered && effort && !offered.includes(effort) ? "" : selection.effort };
}

/** The saved selection, or the default when nothing (or nothing readable) is saved. */
export function loadModelSelection(): ModelSelection {
  let raw: unknown;
  try {
    raw = JSON.parse(localStorage.getItem(STORAGE_KEY) ?? "null");
  } catch {
    return DEFAULT_SELECTION;
  }
  if (!raw || typeof raw !== "object") return DEFAULT_SELECTION;
  const { model, effort } = raw as { model?: unknown; effort?: unknown };
  return {
    model: typeof model === "string" ? model.trim() : "",
    effort: typeof effort === "string" ? effort.trim() : "",
  };
}

export function saveModelSelection(selection: ModelSelection): void {
  try {
    if (selection.model.trim() || selection.effort.trim()) {
      localStorage.setItem(STORAGE_KEY, JSON.stringify(selection));
    } else {
      localStorage.removeItem(STORAGE_KEY);
    }
  } catch {
    // storage unavailable: the choice holds for this page only
  }
}

/** What a turn sends: each trimmed, non-empty field; nothing for the default. */
export function selectionForTurn(selection: ModelSelection): { model?: string; effort?: string } {
  const model = selection.model.trim();
  const effort = selection.effort.trim();
  return { ...(model ? { model } : {}), ...(effort ? { effort } : {}) };
}

/** A model string without its provider prefix, for a compact label. */
export function modelLabel(id: string | undefined): string {
  if (!id) return "";
  return id.replace(/^[a-z-]+\//, "");
}
