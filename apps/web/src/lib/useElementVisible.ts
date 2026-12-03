import { useEffect, useState } from "react";

/** Observe controls only while their row/module is actually on screen. */
export function useElementVisible<T extends Element>() {
  const [element, ref] = useState<T | null>(null);
  const [visible, setVisible] = useState(typeof IntersectionObserver === "undefined");
  useEffect(() => {
    if (!element || typeof IntersectionObserver === "undefined") return;
    const observer = new IntersectionObserver(([entry]) => setVisible(Boolean(entry?.isIntersecting)), { rootMargin: "100px" });
    observer.observe(element);
    return () => observer.disconnect();
  }, [element]);
  return { ref, visible };
}

/**
 * True once the element has come near the screen, and from then on: a picture
 * in a long history is fetched only when someone may look at it, and is kept
 * after it scrolls away.
 */
export function useSeenNearViewport<T extends Element>(rootMargin = "160px") {
  const [element, ref] = useState<T | null>(null);
  const [seen, setSeen] = useState(typeof IntersectionObserver === "undefined");
  useEffect(() => {
    if (seen || !element || typeof IntersectionObserver === "undefined") return;
    const observer = new IntersectionObserver((entries) => {
      if (!entries.some((entry) => entry.isIntersecting)) return;
      observer.disconnect();
      setSeen(true);
    }, { rootMargin });
    observer.observe(element);
    return () => observer.disconnect();
  }, [element, seen, rootMargin]);
  return { ref, seen };
}
