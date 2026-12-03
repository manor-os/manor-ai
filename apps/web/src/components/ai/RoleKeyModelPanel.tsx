import { useState } from "react";
import { Plus } from "lucide-react";
import { useQueryClient } from "@tanstack/react-query";
import { api, ApiError, type CustomEndpointSummary, type ProviderKeySummary } from "../../lib/api";
import { t } from "../../lib/i18n";
import { useToastStore } from "../../stores/toast";
import Button from "../ui/Button";
import Input from "../ui/Input";
import Select from "../ui/Select";
import { hostOf, openKeyEditor, type ProviderKeyOption } from "./ProviderKeysPanel";

interface Props {
  role: string;
  /** Chat roles run any model of a saved chat provider; media roles run the key they pick. */
  kind: "chat" | "media";
  currentModel: string;
  /** Catalog model ids of this role; a catalog model is sized by the catalog. */
  catalogIds: string[];
  providerKeys: ProviderKeySummary[];
  providerOptions: ProviderKeyOption[];
  endpoints: CustomEndpointSummary[];
  /** The saved key this role picked, with the model it runs on it. */
  binding?: { key: string; model: string };
  limits?: { context_window_tokens?: number; max_output_tokens?: number };
  onDone: () => void;
}

const FIELD_STYLE: React.CSSProperties = {
  background: "var(--surface-panel)",
  height: 36,
  borderRadius: "var(--radius-control)",
  boxShadow: "var(--shadow-sm)",
};

/** Provider whose key serves ``model`` (``openai/gpt-…`` → ``openai``), if a key can be saved for it. */
export function providerOfModel(model: string, options: ProviderKeyOption[]): string {
  const prefix = model.includes("/") ? model.split("/", 1)[0].toLowerCase() : "";
  return options.some((option) => option.provider === prefix) ? prefix : "";
}

/** Media models an OpenRouter key runs (mirrors ``openrouter_byok_media_model`` on the server). */
export function openrouterRunsMedia(role: string, model: string): boolean {
  const prefix = model.split("/", 1)[0].toLowerCase();
  return (
    (role === "voice" && (prefix === "sesame" || prefix === "elevenlabs")) ||
    (role === "audio" && model.startsWith("google/lyria-3-"))
  );
}

const parseLimit = (value: string): number | undefined => {
  const digits = value.replace(/[,_\s]/g, "");
  return digits ? Number(digits) : undefined;
};

/** A chat role's custom model: pick the model, then one of the saved keys it runs on. */
export default function RoleKeyModelPanel({
  role,
  kind,
  currentModel,
  catalogIds,
  providerKeys,
  providerOptions,
  endpoints,
  binding,
  limits,
  onDone,
}: Props) {
  const queryClient = useQueryClient();
  const toast = useToastStore();
  const [model, setModel] = useState(currentModel);
  const [pickedKey, setPickedKey] = useState<string | null>(null);
  const [contextWindow, setContextWindow] = useState(String(limits?.context_window_tokens || ""));
  const [maxOutput, setMaxOutput] = useState(String(limits?.max_output_tokens || ""));
  const [status, setStatus] = useState<{ text: string; error: boolean } | null>(null);
  const [busy, setBusy] = useState(false);

  const trimmed = model.trim();
  const keyProviders = providerOptions.filter((option) => kind === "media" || option.chat);
  const modelProvider = providerOfModel(trimmed, keyProviders);
  const openrouter = kind === "media" && openrouterRunsMedia(role, trimmed);
  // The provider whose key this model asks for, when none is saved yet.
  const provider = modelProvider || (openrouter ? "openrouter" : "");
  const providerName =
    providerOptions.find((option) => option.provider === provider)?.display_name || provider;
  const fitting = providerKeys.filter(
    (key) => key.provider === modelProvider || (openrouter && key.provider === "openrouter"),
  );
  const providerKey = fitting.find((key) => key.provider === provider) || fitting[0];
  const keyOptions = [
    ...fitting.map((key) => ({
      value: `provider:${key.provider}`,
      label: key.relay
        ? t("page.account.role_key_option_relay", { provider: key.display_name, host: hostOf(key.base_url) })
        : key.display_name,
    })),
    ...endpoints.map((endpoint) => ({ value: `endpoint:${endpoint.id}`, label: endpoint.name })),
  ];
  const boundKey = binding && binding.model === trimmed ? binding.key : null;
  const defaultKey = boundKey || keyOptions[0]?.value || "";
  const keyRef =
    pickedKey && keyOptions.some((option) => option.value === pickedKey) ? pickedKey : defaultKey;
  // Only chat models declare limits, and the catalog sizes its own.
  const isCatalogModel = kind === "media" || catalogIds.includes(trimmed);
  const ready = !!trimmed && !!keyRef && !busy;

  const addKey = () => openKeyEditor({ provider: provider || undefined });

  const handleTestAndSave = async () => {
    if (!ready) return;
    const request = {
      role,
      model: trimmed,
      key: keyRef,
      context_window_tokens: isCatalogModel ? undefined : parseLimit(contextWindow),
      max_output_tokens: isCatalogModel ? undefined : parseLimit(maxOutput),
    };
    setBusy(true);
    setStatus({ text: t("page.account.provider_key_testing"), error: false });
    try {
      const tested = await api.auth.testRoleKeyModel(request);
      setStatus({ text: t("page.account.provider_key_saving"), error: false });
      await api.auth.saveRoleKeyModel({ ...request, test_token: tested.test_token });
      queryClient.invalidateQueries({ queryKey: ["llm-config"] });
      queryClient.invalidateQueries({ queryKey: ["my-models"] });
      queryClient.invalidateQueries({ queryKey: ["auth-me"] });
      toast.success(t("page.account.custom_model_settings_saved"));
      onDone();
    } catch (err) {
      setStatus({
        text: err instanceof ApiError ? err.message : t("page.account.model_test_failed"),
        error: true,
      });
    } finally {
      setBusy(false);
    }
  };

  return (
    <div className="account-role-key-panel">
      <div className="account-role-key-fields">
        <label className="account-role-key-field">
          <span>{t("page.account.role_key_model")}</span>
          <Input
            ariaLabel={t("page.account.role_key_model")}
            autoComplete="off"
            value={model}
            onChange={(e) => {
              setModel(e.target.value);
              setStatus(null);
            }}
            placeholder={kind === "chat" ? "openai/gpt-4.1, deepseek/deepseek-chat" : currentModel || "xai/…"}
          />
        </label>
        <div className="account-role-key-field">
          <span>{t("page.account.role_key_use_key")}</span>
          {keyOptions.length > 0 ? (
            <Select
              buttonStyle={FIELD_STYLE}
              ariaLabel={t("page.account.role_key_use_key")}
              value={keyRef}
              onChange={(value) => {
                setPickedKey(value);
                setStatus(null);
              }}
              options={keyOptions}
            />
          ) : (
            <div className="account-role-key-missing">
              <span>
                {provider
                  ? t("page.account.role_key_none_for_provider", { provider: providerName })
                  : t("page.account.role_key_none")}
              </span>
              <Button size="sm" variant="ghost" onClick={addKey}>
                <Plus size={14} aria-hidden="true" />
                {t("page.account.provider_key_add")}
              </Button>
            </div>
          )}
        </div>
        {!isCatalogModel && (
          <>
            <label className="account-role-key-field">
              <span>{t("page.account.model_context_window_tokens")}</span>
              <Input
                ariaLabel={t("page.account.model_context_window_tokens")}
                inputMode="numeric"
                value={contextWindow}
                onChange={(e) => setContextWindow(e.target.value)}
                placeholder="128000"
              />
            </label>
            <label className="account-role-key-field">
              <span>{t("page.account.model_max_output_tokens")}</span>
              <Input
                ariaLabel={t("page.account.model_max_output_tokens")}
                inputMode="numeric"
                value={maxOutput}
                onChange={(e) => setMaxOutput(e.target.value)}
                placeholder="16384"
              />
            </label>
          </>
        )}
      </div>
      {keyOptions.length === 0 && trimmed && (
        <p className="account-role-key-status is-warning">
          {provider
            ? t("page.account.role_key_missing_provider", { provider: providerName })
            : t("page.account.role_key_missing")}
        </p>
      )}
      {keyOptions.length > 0 && provider && !providerKey && (
        <p className="account-role-key-status">
          {t("page.account.role_key_none_for_provider", { provider: providerName })}{" "}
          <button type="button" className="account-role-key-link" onClick={addKey}>
            {t("page.account.provider_key_add")}
          </button>
        </p>
      )}
      {status && (
        <p className={`account-role-key-status${status.error ? " is-error" : ""}`} role="status">
          {status.text}
        </p>
      )}
      <div className="account-provider-key-editor-actions">
        <Button size="sm" variant="ghost" onClick={onDone}>
          {t("action.cancel")}
        </Button>
        <Button size="sm" loading={busy} disabled={!ready} onClick={handleTestAndSave}>
          {t("page.account.provider_key_test_and_save")}
        </Button>
      </div>
    </div>
  );
}
