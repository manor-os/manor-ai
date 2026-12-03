import { useCallback } from "react";
import { setFloatingChatLauncherSlot } from "../lib/floatingChatLauncherSlot";

/**
 * A place in a page's header row for the floating chat's button. Empty and
 * taking no room until the button is drawn in it (phone widths only).
 */
export default function FloatingChatLauncherSlot() {
  const register = useCallback((element: HTMLSpanElement | null) => {
    setFloatingChatLauncherSlot(element);
  }, []);
  return <span ref={register} className="floating-chat-launcher-slot" />;
}
