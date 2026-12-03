// What a screenshot check needs from the drawn App page: where each surface is
// and what it is, the text on it, and the text that does not fit. Colours are
// judged from the screenshot itself (workspace_page_shot.py); this only says
// where to look, so a tint layered from several rules is seen as it is drawn.

type Rect = [number, number, number, number];

export interface ShotSurface {
  i: number;
  rect: Rect;
  parent: number | null;
  /** cover: the shop's colour band; image: a picture under it; control: a button-sized part; block: the rest. */
  kind: "cover" | "image" | "control" | "block";
  where: string;
  radius: number;
}

export interface ShotText {
  rect: Rect;
  color: string;
  size: number;
  bold: boolean;
  surface: number | null;
  where: string;
  text: string;
}

const SKIP = new Set(["IMG", "SVG", "VIDEO", "CANVAS", "PICTURE", "IFRAME", "svg", "path"]);
const CONTROL_HEIGHT = 56;

function rectOf(element: Element): Rect {
  const box = element.getBoundingClientRect();
  return [box.left + window.scrollX, box.top + window.scrollY, box.width, box.height].map((n) => Math.round(n)) as Rect;
}

function visible(element: Element, style: CSSStyleDeclaration) {
  const box = element.getBoundingClientRect();
  return box.width > 0 && box.height > 0 && style.visibility !== "hidden" && style.display !== "none" && Number(style.opacity) > 0.05;
}

function paints(style: CSSStyleDeclaration) {
  const alpha = style.backgroundColor.match(/rgba?\(([^)]+)\)/)?.[1].split(/[ ,/]+/).filter(Boolean)[3];
  return (style.backgroundColor !== "transparent" && (alpha === undefined || Number(alpha) > 0.02))
    || (style.backgroundImage && style.backgroundImage !== "none");
}

function hasClass(element: Element, ...parts: string[]) {
  return parts.some((part) => element.className && typeof element.className === "string" && element.className.includes(part));
}

/** The name a person reads for the part ``element`` is in: its block's title, else the page. */
function whereOf(element: Element | null): string {
  for (let node = element; node && !hasClass(node, "workspace-app-view--"); node = node.parentElement) {
    if (hasClass(node, "workspace-app-view__tile")) return node.querySelector(".workspace-app-view__tile-name")?.textContent?.trim() || "a function";
    if (hasClass(node, "workspace-app-view__banner", "workspace-app-view__cover", "workspace-app-view__intro")) return "the cover";
    const label = node.getAttribute("aria-label");
    if (label && /^(SECTION|ASIDE|NAV|DIV|UL|OL)$/.test(node.tagName)) return label;
    const heading = /^(SECTION|ARTICLE)$/.test(node.tagName) ? node.querySelector("h2, h3, h4")?.textContent?.trim() : "";
    if (heading) return heading;
  }
  return "the page";
}

function kindOf(element: Element, style: CSSStyleDeclaration, rect: Rect): ShotSurface["kind"] {
  if (/url\(/.test(style.backgroundImage) || hasClass(element, "--image", "cover-image", "cover-video", "media__frame", "gallery-tile"))
    return "image";
  if (hasClass(element, "workspace-app-view__cover--color", "workspace-app-view__banner")) return "cover";
  const control = /^(BUTTON|A|INPUT|SELECT|LABEL|TEXTAREA)$/.test(element.tagName) || element.getAttribute("role") === "button";
  // A chip, a dot or a small button may carry the shop's colour; a card-sized part may not.
  if (rect[3] <= CONTROL_HEIGHT || rect[2] * rect[3] < 6000 || (control && rect[3] <= CONTROL_HEIGHT * 1.5)) return "control";
  return "block";
}

export function measurePage() {
  const root = document.querySelector(".workspace-app-view");
  if (!root) return { error: "the App page did not draw" };
  const surfaces: ShotSurface[] = [];
  const surfaceOf = new Map<Element, number>();
  const nearest = (element: Element | null): number | null => {
    for (let node = element; node; node = node.parentElement) {
      const index = surfaceOf.get(node);
      if (index !== undefined) return index;
      if (node === root.parentElement) break;
    }
    return null;
  };
  const walker = document.createTreeWalker(root, NodeFilter.SHOW_ELEMENT);
  for (let node: Node | null = root; node; node = walker.nextNode()) {
    const element = node as Element;
    if (SKIP.has(element.tagName)) continue;
    const style = getComputedStyle(element);
    if (!visible(element, style) || !paints(style)) continue;
    const rect = rectOf(element);
    const index = surfaces.length;
    surfaces.push({ i: index, rect, parent: nearest(element.parentElement), kind: kindOf(element, style, rect),
      where: whereOf(element), radius: Math.round(parseFloat(style.borderTopLeftRadius) || 0) });
    surfaceOf.set(element, index);
  }

  const texts: ShotText[] = [];
  const truncated: { where: string; text: string; rect: Rect }[] = [];
  const squeezed: { where: string; text: string; rect: Rect; lines: number }[] = [];
  const seen = new Set<Element>();
  const words = document.createTreeWalker(root, NodeFilter.SHOW_TEXT);
  for (let node = words.nextNode(); node; node = words.nextNode()) {
    const element = node.parentElement;
    const text = (node.textContent || "").trim();
    if (!element || !text || seen.has(element)) continue;
    seen.add(element);
    const style = getComputedStyle(element);
    if (!visible(element, style) || style.color === "transparent") continue;
    const range = document.createRange();
    range.selectNodeContents(node);
    const box = range.getBoundingClientRect();
    if (box.width < 1 || box.height < 1) continue;
    const size = parseFloat(style.fontSize) || 14;
    const full = (element.textContent || "").trim();
    if (texts.length < 600) {
      texts.push({ rect: [box.left + scrollX, box.top + scrollY, box.width, box.height].map(Math.round) as Rect,
        color: style.color, size, bold: Number(style.fontWeight) >= 600, surface: nearest(element),
        where: whereOf(element), text: full.slice(0, 60) });
    }
    // A line written to fit that does not: the end of it is hidden.
    for (let clip: Element | null = element; clip && clip !== root; clip = clip.parentElement) {
      const clipStyle = getComputedStyle(clip);
      const clamps = clipStyle.textOverflow === "ellipsis" || clipStyle.webkitLineClamp !== "none" && clipStyle.webkitLineClamp !== "";
      if (!clamps) continue;
      if (clip.scrollWidth > clip.clientWidth + 1 || clip.scrollHeight > clip.clientHeight + 1)
        truncated.push({ where: whereOf(clip), text: (clip.textContent || "").trim().slice(0, 80), rect: rectOf(clip) });
      break;
    }
    // Words pushed into a column a few letters wide.
    const lineHeight = parseFloat(style.lineHeight) || size * 1.3;
    const lines = Math.round(box.height / lineHeight);
    if (full.length >= 4 && box.width < size * 3 && lines >= 3) {
      squeezed.push({ where: whereOf(element), text: full.slice(0, 40), rect: rectOf(element), lines });
    }
  }

  // Parts reaching past the page's edge, where they are cut off, outside anything that scrolls
  // sideways on purpose. The page's own scroller is the edge, not such a part.
  const wide: { where: string; rect: Rect }[] = [];
  const width = Math.round(root.getBoundingClientRect().width);
  const page = root.querySelector(".workspace-app-view__scroll") || root;
  const edge = page.getBoundingClientRect().right;
  page.querySelectorAll("*").forEach((element) => {
    if (wide.length >= 8 || SKIP.has(element.tagName)) return;
    const box = element.getBoundingClientRect();
    if (box.right <= edge + 1 || box.width === 0) return;
    for (let up = element.parentElement; up && up !== page; up = up.parentElement) {
      if (/(auto|scroll|hidden|clip)/.test(getComputedStyle(up).overflowX)) return;
    }
    wide.push({ where: whereOf(element), rect: rectOf(element) });
  });

  return {
    width,
    height: Math.ceil(document.documentElement.scrollHeight),
    scroll_width: Math.round(page.scrollWidth),
    layout: [...root.classList].find((name) => /^workspace-app-view--(feature|cover|list)$/.test(name))?.split("--")[1] || null,
    surfaces, texts, truncated, squeezed, wide,
  };
}
