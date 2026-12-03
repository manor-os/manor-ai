// An App's own look (app_view.theme) as CSS custom properties on the App root.
// Only the accent is a colour the author chooses; every other shade is derived
// here, and the accent is darkened or lightened until text on it and around it
// stays readable, so no theme can make the page unreadable.

export type AppThemeSurface = "neutral" | "tinted" | "deep";
export type AppThemeRadius = "sharp" | "soft" | "round";
export interface AppTheme {
  accent?: string;
  surface?: AppThemeSurface;
  radius?: AppThemeRadius;
}

const RADIUS_SCALE: Record<AppThemeRadius, number> = { sharp: 0.35, soft: 1, round: 1.4 };
const LIGHT_PANEL = "#ffffff";
const DARK_PANEL = "#111111";

type Rgb = [number, number, number];

function parseHex(hex: string): Rgb | null {
  const match = /^#([0-9a-f]{6})$/i.exec(hex.trim());
  if (!match) return null;
  const value = parseInt(match[1], 16);
  return [(value >> 16) & 255, (value >> 8) & 255, value & 255];
}

function toHex([r, g, b]: Rgb): string {
  return `#${[r, g, b].map((part) => Math.round(Math.min(255, Math.max(0, part))).toString(16).padStart(2, "0")).join("")}`;
}

function luminance([r, g, b]: Rgb): number {
  const channel = (value: number) => {
    const c = value / 255;
    return c <= 0.03928 ? c / 12.92 : ((c + 0.055) / 1.055) ** 2.4;
  };
  return 0.2126 * channel(r) + 0.7152 * channel(g) + 0.0722 * channel(b);
}

export function contrastRatio(a: string, b: string): number {
  const [x, y] = [parseHex(a), parseHex(b)];
  if (!x || !y) return 1;
  const [hi, lo] = [luminance(x), luminance(y)].sort((p, q) => q - p);
  return (hi + 0.05) / (lo + 0.05);
}

function mix(color: Rgb, toward: Rgb, amount: number): Rgb {
  return color.map((part, index) => part + (toward[index] - part) * amount) as Rgb;
}

/** ``accent`` moved toward black (on a light panel) or white (on a dark one)
 *  until it reads at ``ratio`` (4.5:1 by default) against that panel. */
export function readableAccent(accent: string, dark: boolean, ratio = 4.5): string {
  const start = parseHex(accent);
  if (!start) return accent;
  const panel = dark ? DARK_PANEL : LIGHT_PANEL;
  const target: Rgb = dark ? [255, 255, 255] : [0, 0, 0];
  for (let step = 0; step <= 20; step += 1) {
    const candidate = toHex(mix(start, target, step / 20));
    if (contrastRatio(candidate, panel) >= ratio) return candidate;
  }
  return toHex(target);
}

// The shop's colour for what a page reads out (numbers, attention marks): deep enough to read as text.
const STRONG_ACCENT_CONTRAST = 7;

function rgba(hex: string, alpha: number): string {
  const rgb = parseHex(hex) ?? [0, 0, 0];
  return `rgba(${rgb[0]}, ${rgb[1]}, ${rgb[2]}, ${alpha})`;
}

/** The accent's hue for covers without a picture; a grey accent has none, so they keep their title's colours. */
function accentHue([r, g, b]: Rgb): number | null {
  const [max, min] = [Math.max(r, g, b), Math.min(r, g, b)];
  const delta = max - min;
  if (delta < 24) return null;
  const sector = max === r ? ((g - b) / delta + 6) % 6 : max === g ? (b - r) / delta + 2 : (r - g) / delta + 4;
  return Math.round(sector * 60);
}

/** Custom properties for the App root; empty for the platform's own look. */
export function appThemeStyle(theme: AppTheme | null | undefined, appearanceDark: boolean): Record<string, string> {
  if (!theme) return {};
  const dark = appearanceDark || theme.surface === "deep";
  const style: Record<string, string> = {};
  if (theme.radius) style["--app-radius-scale"] = String(RADIUS_SCALE[theme.radius]);
  if (theme.accent && parseHex(theme.accent)) {
    const accent = readableAccent(theme.accent, dark);
    const hover = toHex(mix(parseHex(accent)!, dark ? [255, 255, 255] : [0, 0, 0], 0.12));
    Object.assign(style, {
      "--accent": accent,
      "--accent-hover": hover,
      "--accent-soft": rgba(accent, dark ? 0.16 : 0.1),
      "--accent-soft-border": rgba(accent, dark ? 0.28 : 0.22),
      "--accent-ring": rgba(accent, 0.24),
      "--app-accent-strong": readableAccent(theme.accent, dark, STRONG_ACCENT_CONTRAST),
    });
    const hue = accentHue(parseHex(theme.accent)!);
    if (hue !== null) {
      style["--app-cover-hue"] = String(hue);
      style["--app-cover-accent"] = String((hue + 346) % 360);
      style["--app-cover-saturation"] = "48%";
    }
  }
  return style;
}
