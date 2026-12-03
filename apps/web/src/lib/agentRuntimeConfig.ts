// A harness is what runs the agent's requests. "claude_code", "codex" and "gemini" are
// outside engines (config.engine); the other two say where Manor's own loop runs.
export type AgentRuntimeProfile = "hosted" | "https" | "claude_code" | "codex" | "gemini";

/** Harnesses that are an outside engine -> the model provider their model must belong to. */
const ENGINE_MODEL_PROVIDER: Partial<Record<AgentRuntimeProfile, string>> = {
};

/** Engine harness -> the label of "no fixed model", which names whose model that is. */
const ENGINE_DEFAULT_MODEL_KEY: Partial<Record<AgentRuntimeProfile, string>> = {
  claude_code: "ui.harness_default_model_claude",
  codex: "ui.harness_default_model_codex",
  gemini: "ui.harness_default_model_gemini",
};

/** The harness choices, in the order they are shown. Labels are i18n keys. */
export const RUNTIME_PROFILE_OPTIONS: Array<{
  key: AgentRuntimeProfile;
  titleKey: string;
  bodyKey: string;
  badgeKey?: string;
}> = [
  { key: "hosted", titleKey: "ui.harness_manor", bodyKey: "ui.harness_manor_body", badgeKey: "ui.default" },
  { key: "https", titleKey: "ui.harness_https", bodyKey: "ui.harness_https_body", badgeKey: "ui.harness_remote" },
];

/** The model provider a harness's model must belong to; "" for any. */
export function runtimeProfileModelProvider(profile: AgentRuntimeProfile): string {
  return ENGINE_MODEL_PROVIDER[profile] || "";
}

/** The i18n key of the "Default" model choice under a harness. */
export function harnessDefaultModelKey(profile: AgentRuntimeProfile): string {
  return ENGINE_DEFAULT_MODEL_KEY[profile] || "page.api_keys.default";
}

/**
 * Whether Temperature and Max Tokens apply. They are settings of Manor's own
 * model calls; an outside engine makes its own and never reads them.
 */
export function harnessTakesSamplingSettings(profile: AgentRuntimeProfile): boolean {
  return !ENGINE_MODEL_PROVIDER[profile];
}

/** How a provider's own model ids start when the catalog lists them without the provider. */
const BARE_MODEL_PREFIXES: Record<string, string[]> = {
  anthropic: ["claude"],
  openai: ["gpt", "o1", "o3", "o4"],
  google: ["gemini"],
};

/** Whether a catalog model id belongs to a provider ("anthropic/claude-x" and "claude-x" are Anthropic's). */
export function modelBelongsTo(model: string, provider: string): boolean {
  if (!provider) return true;
  const id = model.trim().toLowerCase();
  if (id.includes("/")) return id.startsWith(`${provider}/`);
  return (BARE_MODEL_PREFIXES[provider] || []).some((prefix) => id.startsWith(prefix));
}

export function objectConfig(value: unknown): Record<string, any> {
  if (!value || typeof value !== "object" || Array.isArray(value)) return {};
  return value as Record<string, any>;
}

export function runtimeLearningEnabled(config: unknown): boolean {
  const runtimeLearning = objectConfig(objectConfig(config).runtime_learning);
  return runtimeLearning.enabled !== false;
}

export function mergeRuntimeLearningConfig(config: unknown, enabled: boolean): Record<string, any> {
  const next = { ...objectConfig(config) };
  const runtimeLearning = { ...objectConfig(next.runtime_learning), enabled };
  next.runtime_learning = runtimeLearning;
  return next;
}

export function runtimeProfileFromConfig(config: unknown): AgentRuntimeProfile {
  const connection = objectConfig(objectConfig(config).runtime_connection);
  const source = String(connection.source || "").toLowerCase();
  // Legacy sources ("cli", with optional tool claude_code/codex_cli) collapse
  // to hosted: execution-wise they always were hosted — local capabilities come
  // from the local CLI integration, not from the agent's harness.
  const engine = String(objectConfig(config).engine || "").toLowerCase() as AgentRuntimeProfile;
  if (ENGINE_MODEL_PROVIDER[engine]) return engine;
  if (source === "https") return "https";
  return "hosted";
}

export function runtimeConnectionForProfile(
  profile: AgentRuntimeProfile,
  config: unknown,
): Record<string, unknown> {
  const existing = objectConfig(objectConfig(config).runtime_connection);
  if (profile === "https") {
    return { ...existing, source: "https" };
  }
  return { source: "manor_hosted" };
}

export function mergeAgentConfig(
  config: unknown,
  runtimeLearningEnabled: boolean,
  runtimeProfile: AgentRuntimeProfile,
): Record<string, any> {
  const next = mergeRuntimeLearningConfig(config, runtimeLearningEnabled);
  next.runtime_connection = runtimeConnectionForProfile(runtimeProfile, config);
  // An outside engine is its own setting; Manor's loop is the absence of one.
  if (ENGINE_MODEL_PROVIDER[runtimeProfile]) next.engine = runtimeProfile;
  else delete next.engine;
  return next;
}

// ── Model override (config.model_mode / config.model) ──────────────────────
// Shared by AgentDetail's Config card and the Edit Agent modal so the two
// surfaces can't drift on what "inherit" vs "fixed" means.

export enum AgentModelMode {
  Inherit = "inherit",
  Fixed = "fixed",
}

// Sentinel option value for "use the platform default model".
export const AGENT_MODEL_INHERIT_VALUE = "__agent_model_inherit__";

export function agentModelMode(config: unknown): AgentModelMode {
  const values = objectConfig(config);
  if (values.model_mode === AgentModelMode.Fixed) return AgentModelMode.Fixed;
  if (values.model_mode === AgentModelMode.Inherit) return AgentModelMode.Inherit;
  return String(values.model || "").trim()
    ? AgentModelMode.Fixed
    : AgentModelMode.Inherit;
}

export function fixedAgentModel(config: unknown): string {
  if (agentModelMode(config) !== AgentModelMode.Fixed) return "";
  return String(objectConfig(config).model || "").trim();
}

export function agentModelSelectOptions(
  catalog: Record<string, any[]> | undefined,
  currentFixedModel: string,
  inheritLabel: string,
): Array<{ value: string; label: string }> {
  const seen = new Set<string>();
  const options: Array<{ value: string; label: string }> = [];
  for (const role of ["primary", "worker"]) {
    for (const model of (catalog || {})[role] || []) {
      const value = String(model?.id || "").trim();
      if (!value || seen.has(value)) continue;
      seen.add(value);
      options.push({ value, label: model?.name || value });
    }
  }
  if (currentFixedModel && !seen.has(currentFixedModel)) {
    options.push({ value: currentFixedModel, label: `${currentFixedModel} (custom)` });
  }
  return [{ value: AGENT_MODEL_INHERIT_VALUE, label: inheritLabel }, ...options];
}

/** The model choices a harness offers: all of them, or only its provider's. */
export function modelOptionsForProfile<T extends { value: string }>(options: T[], profile: AgentRuntimeProfile): T[] {
  const provider = runtimeProfileModelProvider(profile);
  return provider
    ? options.filter((option) => option.value === AGENT_MODEL_INHERIT_VALUE || modelBelongsTo(option.value, provider))
    : options;
}
