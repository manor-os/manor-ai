/**
 * Turns a machine identifier ("restaurant-health-check", "web_search",
 * "opc-publish-tiktok-v1") into words a person reads: "Restaurant health
 * check", "Web search", "Opc publish tiktok v1". Text that already has spaces
 * or capitals is a name someone wrote, so it comes back unchanged.
 */
export function readableName(value: unknown): string {
  const text = String(value ?? "").trim();
  if (!text) return "";
  if (/\s/.test(text) || /[A-Z]/.test(text) || !/[-_]/.test(text)) return text;
  const words = text.split(/[-_]+/).filter(Boolean).join(" ");
  return words.charAt(0).toUpperCase() + words.slice(1);
}

/** The name a person gave something, else its identifier, made readable either way. */
export function displayNameOf(item: { display_name?: unknown; title?: unknown; name?: unknown; id?: unknown } | null | undefined): string {
  // A display name is sometimes just the slug again ("reply-pricing-email").
  return readableName(item?.display_name) || readableName(item?.title) || readableName(item?.name) || String(item?.id ?? "");
}
