import { useSyncExternalStore } from "react";

/**
 * Where the floating chat's button sits on a phone.
 *
 * Floating in the corner, the button covers whatever the page puts there: on
 * a phone that is a game's or an app's own controls. A page with a header row
 * offers a slot in it (`FloatingChatLauncherSlot`), and at phone width the
 * same button is drawn there instead. Wider screens, and pages that offer no
 * slot, keep the corner button.
 */
export const PHONE_WIDTH_QUERY = "(max-width: 767px)";

let slot: HTMLElement | null = null;
const listeners = new Set<() => void>();

export function setFloatingChatLauncherSlot(element: HTMLElement | null): void {
  if (slot === element) return;
  slot = element;
  for (const listener of listeners) listener();
}

function subscribeSlot(listener: () => void): () => void {
  listeners.add(listener);
  return () => listeners.delete(listener);
}

function subscribePhoneWidth(listener: () => void): () => void {
  const media = window.matchMedia(PHONE_WIDTH_QUERY);
  media.addEventListener("change", listener);
  return () => media.removeEventListener("change", listener);
}

/** The header slot to draw the button in, or null to keep it in the corner. */
export function useFloatingChatLauncherSlot(): HTMLElement | null {
  const offered = useSyncExternalStore(subscribeSlot, () => slot, () => null);
  const phone = useSyncExternalStore(
    subscribePhoneWidth,
    () => window.matchMedia(PHONE_WIDTH_QUERY).matches,
    () => false,
  );
  return phone ? offered : null;
}
