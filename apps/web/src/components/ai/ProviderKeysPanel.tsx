import { useEffect, useRef, useState } from "react";
import { Plus } from "lucide-react";
import { useQueryClient } from "@tanstack/react-query";
import { api, ApiError, type CustomEndpointSummary, type ProviderKeySummary } from "../../lib/api";
import { t } from "../../lib/i18n";
import { useToastStore } from "../../stores/toast";
import Button from "../ui/Button";
import ConfirmDialog from "../ui/ConfirmDialog";
import Input from "../ui/Input";
import Select from "../ui/Select";

export interface ProviderKeyOption {
  provider: string;
  display_name: string;
  endpoints: string[];
  /** A chat provider's key serves its models in every chat role; a media one only where a role picks it. */
  chat?: boolean;
}

interface Props {
  keys: ProviderKeySummary[];
  endpoints: CustomEndpointSummary[];
  options: ProviderKeyOption[];
  canManage: boolean;
}

/** Opens the key editor from elsewhere on the page (a role missing its key). */
export const OPEN_KEY_EDITOR_EVENT = "manor:open-key-editor";
export interface OpenKeyEditorDetail {
  /** Preselect this provider; without it the editor opens on a custom endpoint. */
  provider?: string;
}

export function openKeyEditor(detail: OpenKeyEditorDetail) {
  window.dispatchEvent(new CustomEvent<OpenKeyEditorDetail>(OPEN_KEY_EDITOR_EVENT, { detail }));
}

export const hostOf = (url: string) => {
  try {
    return new URL(url).host;
  } catch {
    return url;
  }
};

type EndpointMode = "official" | "relay" | "endpoint";

interface Draft {
  provider: string;
  apiKey: string;
  endpoint: string;
  /** "relay": a third-party relay that speaks the provider's API at ``relayUrl``.
   *  "endpoint": an OpenAI-compatible custom endpoint (``name`` + ``relayUrl``). */
  mode: EndpointMode;
  relayUrl: string;
  name: string;
}

type TestState =
  | { status: "idle" }
  | { status: "testing" }
  | { status: "failed"; message: string };

// The Select trigger draws no fill of its own; match the text field beside it.
const FIELD_STYLE: React.CSSProperties = {
  background: "var(--surface-panel)",
  height: 36,
  borderRadius: "var(--radius-control)",
  boxShadow: "var(--shadow-sm)",
};

const EMPTY_DRAFT: Draft = { provider: "", apiKey: "", endpoint: "", mode: "endpoint", relayUrl: "", name: "" };

/** Saved BYOK keys: one per provider plus custom endpoints; each is live-tested before saving. */
export default function ProviderKeysPanel({ keys, endpoints, options, canManage }: Props) {
  const queryClient = useQueryClient();
  const toast = useToastStore();
  const sectionRef = useRef<HTMLElement>(null);
  const [draft, setDraft] = useState<Draft | null>(null);
  const [replacing, setReplacing] = useState<string | null>(null);
  const [editingEndpoint, setEditingEndpoint] = useState<CustomEndpointSummary | null>(null);
  const [testState, setTestState] = useState<TestState>({ status: "idle" });
  const [saving, setSaving] = useState(false);
  const [pendingDelete, setPendingDelete] = useState<
    { kind: "provider"; key: ProviderKeySummary } | { kind: "endpoint"; endpoint: CustomEndpointSummary } | null
  >(null);
  const [deleting, setDeleting] = useState(false);

  const saved = new Set(keys.map((key) => key.provider));
  const addable = options.filter((option) => !saved.has(option.provider));
  const optionFor = (provider: string) =>
    options.find((option) => option.provider === provider);

  const refresh = () => {
    queryClient.invalidateQueries({ queryKey: ["llm-config"] });
    queryClient.invalidateQueries({ queryKey: ["my-models"] });
  };

  const openEditor = (provider: string | null, replace: boolean) => {
    const option = provider ? optionFor(provider) : undefined;
    setDraft(
      option
        ? { ...EMPTY_DRAFT, provider: option.provider, endpoint: option.endpoints[0] || "", mode: "official" }
        : { ...EMPTY_DRAFT, provider: addable[0]?.provider || "", endpoint: addable[0]?.endpoints[0] || "" },
    );
    setReplacing(replace ? provider : null);
    setEditingEndpoint(null);
    setTestState({ status: "idle" });
  };

  const openEndpointEditor = (endpoint: CustomEndpointSummary) => {
    setDraft({ ...EMPTY_DRAFT, name: endpoint.name, relayUrl: endpoint.base_url });
    setReplacing(null);
    setEditingEndpoint(endpoint);
    setTestState({ status: "idle" });
  };

  // A role without a key for its model asks for one here.
  useEffect(() => {
    const onOpen = (event: Event) => {
      if (!canManage) return;
      const { provider } = (event as CustomEvent<OpenKeyEditorDetail>).detail || {};
      const known = provider && !saved.has(provider) && optionFor(provider);
      openEditor(known ? provider! : null, false);
      sectionRef.current?.scrollIntoView({ behavior: "smooth", block: "start" });
    };
    window.addEventListener(OPEN_KEY_EDITOR_EVENT, onOpen);
    return () => window.removeEventListener(OPEN_KEY_EDITOR_EVENT, onOpen);
  });

  const closeEditor = () => {
    setDraft(null);
    setReplacing(null);
    setEditingEndpoint(null);
    setTestState({ status: "idle" });
  };

  const updateDraft = (patch: Partial<Draft>) => {
    if (!draft) return;
    setDraft({ ...draft, ...patch });
    if (testState.status !== "testing") setTestState({ status: "idle" });
  };

  const endpointFor = (current: Draft) => {
    if (current.mode !== "official") return current.relayUrl.trim() || undefined;
    const option = optionFor(current.provider);
    // The provider's default endpoint is sent as none.
    return current.endpoint && current.endpoint !== option?.endpoints[0]
      ? current.endpoint
      : undefined;
  };

  const draftReady = (current: Draft | null) =>
    !!current?.apiKey.trim() &&
    (current.mode === "official" || !!current.relayUrl.trim()) &&
    (current.mode !== "endpoint" || !!current.name.trim()) &&
    (current.mode === "endpoint" || !!current.provider);

  const failed = (err: unknown, fallback: string) =>
    setTestState({ status: "failed", message: err instanceof ApiError ? err.message : fallback });

  /** Live-test the draft, then save it with the test's token in one step. */
  const handleTestAndSave = async () => {
    if (!draft || !draftReady(draft) || testState.status === "testing" || saving) return;
    const tested = { ...draft };
    setTestState({ status: "testing" });
    let token: string;
    try {
      token =
        tested.mode === "endpoint"
          ? (
              await api.auth.testCustomEndpoint({
                name: tested.name.trim(),
                base_url: tested.relayUrl.trim(),
                api_key: tested.apiKey.trim(),
              })
            ).test_token
          : (
              await api.auth.testProviderKey({
                provider: tested.provider,
                api_key: tested.apiKey.trim(),
                base_url: endpointFor(tested),
              })
            ).test_token;
    } catch (err) {
      failed(err, t("page.account.provider_key_test_failed"));
      return;
    }
    setTestState({ status: "idle" });
    setSaving(true);
    try {
      if (tested.mode === "endpoint") {
        await api.auth.saveCustomEndpoint(editingEndpoint?.id || "new", {
          name: tested.name.trim(),
          base_url: tested.relayUrl.trim(),
          api_key: tested.apiKey.trim(),
          test_token: token,
        });
      } else {
        await api.auth.saveProviderKey(tested.provider, {
          api_key: tested.apiKey.trim(),
          base_url: endpointFor(tested),
          test_token: token,
        });
      }
      toast.success(t("page.account.provider_key_saved"));
      closeEditor();
      refresh();
    } catch (err) {
      failed(err, t("page.account.save_failed"));
    } finally {
      setSaving(false);
    }
  };

  const busy = testState.status === "testing" || saving;

  const handleDelete = async () => {
    if (!pendingDelete) return;
    setDeleting(true);
    try {
      if (pendingDelete.kind === "provider") {
        await api.auth.deleteProviderKey(pendingDelete.key.provider);
        if (draft?.provider === pendingDelete.key.provider && replacing) closeEditor();
      } else {
        await api.auth.deleteCustomEndpoint(pendingDelete.endpoint.id);
        if (editingEndpoint?.id === pendingDelete.endpoint.id) closeEditor();
      }
      toast.success(t("page.account.provider_key_deleted"));
      setPendingDelete(null);
      refresh();
    } catch (err) {
      toast.error(
        t("page.account.provider_key_delete_failed"),
        err instanceof ApiError ? err.message : undefined,
      );
    } finally {
      setDeleting(false);
    }
  };

  const draftOption = draft ? optionFor(draft.provider) : undefined;
  const status =
    testState.status === "failed"
      ? { text: testState.message, error: true }
      : saving
        ? { text: t("page.account.provider_key_saving"), error: false }
        : null;
  const editorTitle = replacing
    ? t("page.account.provider_key_replace_title", { provider: draftOption?.display_name || replacing })
    : editingEndpoint
      ? t("page.account.custom_endpoint_edit_title", { name: editingEndpoint.name })
      : null;
  const deleteName =
    pendingDelete?.kind === "provider"
      ? pendingDelete.key.display_name
      : pendingDelete?.kind === "endpoint"
        ? pendingDelete.endpoint.name
        : "";

  return (
    <section ref={sectionRef} className="account-provider-keys" aria-labelledby="account-provider-keys-title">
      <div className="account-provider-keys-heading">
        <div>
          <h4 id="account-provider-keys-title">{t("page.account.provider_keys_title")}</h4>
          <p>{t("page.account.provider_keys_hint")}</p>
        </div>
        {canManage && !draft && (
          <Button size="sm" variant="outline" onClick={() => openEditor(addable[0]?.provider || null, false)}>
            <Plus size={14} aria-hidden="true" />
            {t("page.account.provider_key_add")}
          </Button>
        )}
      </div>

      {(keys.length > 0 || endpoints.length > 0) && (
        <ul className="account-provider-keys-list">
          {keys.map((key) => (
            <li key={key.provider} className="account-provider-key-row">
              <div className="account-provider-key-name">
                <span>{key.display_name}</span>
                {key.source === "legacy_role" && (
                  <small>{t("page.account.provider_key_from_model_role")}</small>
                )}
                {key.base_url && (
                  <small className="account-provider-key-endpoint">
                    {key.relay
                      ? t("page.account.provider_key_via_relay", { host: hostOf(key.base_url) })
                      : hostOf(key.base_url)}
                  </small>
                )}
              </div>
              <code className="mono">{key.masked}</code>
              {canManage && (
                <div className="account-provider-key-actions">
                  <Button size="sm" variant="ghost" onClick={() => openEditor(key.provider, true)}>
                    {t("page.account.provider_key_replace")}
                  </Button>
                  <Button size="sm" variant="ghost" onClick={() => setPendingDelete({ kind: "provider", key })}>
                    {t("action.delete")}
                  </Button>
                </div>
              )}
            </li>
          ))}
          {endpoints.map((endpoint) => (
            <li key={endpoint.id} className="account-provider-key-row">
              <div className="account-provider-key-name">
                <span>{endpoint.name}</span>
                <small className="account-provider-key-endpoint">
                  {t("page.account.custom_endpoint_at", { host: hostOf(endpoint.base_url) })}
                </small>
              </div>
              <code className="mono">{endpoint.masked}</code>
              {canManage && (
                <div className="account-provider-key-actions">
                  <Button size="sm" variant="ghost" onClick={() => openEndpointEditor(endpoint)}>
                    {t("action.edit")}
                  </Button>
                  <Button size="sm" variant="ghost" onClick={() => setPendingDelete({ kind: "endpoint", endpoint })}>
                    {t("action.delete")}
                  </Button>
                </div>
              )}
            </li>
          ))}
        </ul>
      )}

      {draft && (
        <div className="account-provider-key-editor">
          {editorTitle && <p className="account-provider-key-editor-title">{editorTitle}</p>}
          <div className="account-provider-key-fields">
            {!replacing && !editingEndpoint && (
              <Select
                buttonStyle={FIELD_STYLE}
                ariaLabel={t("page.account.provider_key_endpoint")}
                value={draft.mode}
                onChange={(mode) => updateDraft({ mode: mode as EndpointMode })}
                options={[
                  ...(addable.length > 0
                    ? [
                        { value: "official", label: t("page.account.provider_key_mode_official") },
                        { value: "relay", label: t("page.account.provider_key_mode_relay") },
                      ]
                    : []),
                  { value: "endpoint", label: t("page.account.provider_key_mode_endpoint") },
                ]}
              />
            )}
            {replacing && (
              <Select
                buttonStyle={FIELD_STYLE}
                ariaLabel={t("page.account.provider_key_endpoint")}
                value={draft.mode}
                onChange={(mode) => updateDraft({ mode: mode as EndpointMode })}
                options={[
                  { value: "official", label: t("page.account.provider_key_mode_official") },
                  { value: "relay", label: t("page.account.provider_key_mode_relay") },
                ]}
              />
            )}
            {!replacing && draft.mode !== "endpoint" && (
              <Select
                buttonStyle={FIELD_STYLE}
                ariaLabel={t("page.account.provider_key_provider")}
                value={draft.provider}
                onChange={(provider) =>
                  updateDraft({
                    provider,
                    endpoint: optionFor(provider)?.endpoints[0] || "",
                  })
                }
                options={addable.map((option) => ({
                  value: option.provider,
                  label: option.display_name,
                }))}
              />
            )}
            {draft.mode === "endpoint" && (
              <Input
                ariaLabel={t("page.account.custom_endpoint_name")}
                autoComplete="off"
                value={draft.name}
                onChange={(e) => updateDraft({ name: e.target.value })}
                placeholder={t("page.account.custom_endpoint_name_placeholder")}
              />
            )}
            {draft.mode === "official" && draftOption && draftOption.endpoints.length > 1 && (
              <Select
                buttonStyle={FIELD_STYLE}
                ariaLabel={t("page.account.provider_key_region")}
                value={draft.endpoint}
                onChange={(endpoint) => updateDraft({ endpoint })}
                options={draftOption.endpoints}
              />
            )}
            {draft.mode !== "official" && (
              <div className="account-provider-key-wide">
                <Input
                  ariaLabel={t("page.account.provider_key_base_url")}
                  type="url"
                  autoComplete="off"
                  value={draft.relayUrl}
                  onChange={(e) => updateDraft({ relayUrl: e.target.value })}
                  placeholder={
                    draft.mode === "endpoint"
                      ? t("page.account.custom_endpoint_base_url_placeholder")
                      : t("page.account.provider_key_base_url_placeholder")
                  }
                />
                <p className="account-provider-key-hint">
                  {draft.mode === "endpoint"
                    ? t("page.account.custom_endpoint_hint")
                    : t("page.account.provider_key_base_url_hint")}
                </p>
              </div>
            )}
            <div className="account-provider-key-wide">
              <Input
                ariaLabel={t("page.account.provider_key_api_key")}
                type="password"
                autoComplete="off"
                value={draft.apiKey}
                onChange={(e) => updateDraft({ apiKey: e.target.value })}
                onKeyDown={(e) => {
                  if (e.key === "Enter") void handleTestAndSave();
                }}
                placeholder={
                  draft.mode === "official"
                    ? t("page.account.provider_key_official_key_placeholder", {
                        provider: draftOption?.display_name || draft.provider,
                      })
                    : draft.mode === "relay"
                      ? t("page.account.provider_key_relay_key_placeholder")
                      : t("page.account.custom_endpoint_key_placeholder")
                }
              />
            </div>
          </div>
          {status && (
            <p
              className={`account-provider-key-status${status.error ? " is-error" : ""}`}
              role="status"
            >
              {status.text}
            </p>
          )}
          <div className="account-provider-key-editor-actions">
            <Button size="sm" variant="ghost" onClick={closeEditor}>
              {t("action.cancel")}
            </Button>
            <Button size="sm" loading={busy} disabled={!draftReady(draft)} onClick={handleTestAndSave}>
              {busy && testState.status === "testing"
                ? t("page.account.provider_key_testing")
                : t("page.account.provider_key_test_and_save")}
            </Button>
          </div>
        </div>
      )}

      <ConfirmDialog
        open={!!pendingDelete}
        onClose={() => setPendingDelete(null)}
        onConfirm={handleDelete}
        title={t("page.account.provider_key_delete_title", { provider: deleteName })}
        message={
          pendingDelete?.kind === "endpoint"
            ? t("page.account.custom_endpoint_delete_message")
            : t("page.account.provider_key_delete_message")
        }
        confirmLabel={t("action.delete")}
        danger
        loading={deleting}
        closeOnConfirm={false}
      />
    </section>
  );
}
