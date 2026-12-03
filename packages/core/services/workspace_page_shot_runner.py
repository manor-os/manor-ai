"""Draw an App page and read it back, inside a sandbox with no network.

Shipped into a one-shot sandbox by ``workspace_page_shot.py`` beside the page
bundle (``app-page-shot.js`` / ``.css``) and ``shot-input.json``. For each
width it opens the page in headless Chromium once to measure it, once more at
its full height for a screenshot, and reads each surface's colour off the
screenshot. Prints one JSON object. Only the standard library and Pillow.
"""
from __future__ import annotations

import html
import json
import os
import subprocess
import sys
import tempfile
from collections import Counter
from pathlib import Path

CHROMIUM = os.environ.get("PAGE_SHOT_CHROMIUM") or "/usr/bin/chromium"
# Each Chromium start gets this much page time; the page reports when it has settled.
BUDGET_MS = 20_000
TIMEOUT_SECONDS = 150
MAX_HEIGHT = 9_000
# The narrowest window headless Chromium opens.
MIN_WINDOW = 500


def _page(here: Path, shot_input: dict, width: int) -> Path:
    data = json.dumps(shot_input, ensure_ascii=False).replace("</", "<\\/")
    page = here / f"page-{width}.html"
    page.write_text(
        "<!doctype html><html><head><meta charset=\"utf-8\">"
        "<meta name=\"viewport\" content=\"width=device-width,initial-scale=1\">"
        "<link rel=\"stylesheet\" href=\"app-page-shot.css\">"
        # The page as it rests: no entrance animation, and as long as it is, not a scrolling window.
        "<style>*,*::before,*::after{animation:none!important;transition:none!important}"
        # Headless windows are never narrower than 500px, so the page itself is held at the width it is read at.
        f"html,body{{margin:0}}#root{{display:flex;flex-direction:column;width:{width}px}}"
        ".workspace-app-view__scroll{overflow-y:visible!important;flex:none!important}</style>"
        f"<title>{html.escape(str(shot_input.get('title') or 'App page'))}</title></head><body><div id=\"root\"></div>"
        f"<script>window.__MANOR_PAGE_SHOT__={data};</script>"
        "<script src=\"app-page-shot.js\"></script></body></html>",
        encoding="utf-8",
    )
    return page


def _chromium(page: Path, width: int, height: int, *extra: str) -> subprocess.CompletedProcess:
    profile = tempfile.mkdtemp(prefix="page-shot-")
    try:
        return _run_chromium(page, profile, width, height, *extra)
    except subprocess.TimeoutExpired as exc:
        # A start that never finishes is one width not looked at, not a failed check.
        return subprocess.CompletedProcess(exc.cmd, 124, "", f"Chromium did not finish in {TIMEOUT_SECONDS}s")


def _run_chromium(page: Path, profile: str, width: int, height: int, *extra: str) -> subprocess.CompletedProcess:
    # Chromium's crash reporter wants a home it can write; without one it never draws.
    return subprocess.run(
        [CHROMIUM, "--headless", "--no-sandbox", "--no-zygote", "--disable-gpu", "--disable-dev-shm-usage",
         "--disable-crash-reporter", "--disable-breakpad", "--allow-file-access-from-files",
         "--hide-scrollbars", "--force-device-scale-factor=1", "--no-first-run", "--disable-extensions",
         f"--user-data-dir={profile}", f"--window-size={width},{height}", f"--virtual-time-budget={BUDGET_MS}",
         *extra, page.as_uri()],
        capture_output=True, text=True, timeout=TIMEOUT_SECONDS, check=False,
        env={**os.environ, "HOME": profile},
    )


def _measured(dom: str) -> dict | None:
    start = dom.find('id="manor-page-shot"')
    if start < 0:
        return None
    body = dom[dom.index(">", start) + 1:dom.index("</script>", start)]
    return json.loads(html.unescape(body))


def _inside(point: tuple[int, int], rect: list[int]) -> bool:
    x, y, w, h = rect
    return x <= point[0] < x + w and y <= point[1] < y + h


def _edge_points(rect: list[int], radius: int) -> list[tuple[int, int]]:
    """Points just inside a surface's edge, clear of its rounded corners."""
    x, y, w, h = rect
    inset = 3
    corner = min(radius + 2, w // 2, h // 2)
    points: list[tuple[int, int]] = []
    for i in range(12):
        fx = x + corner + (w - 2 * corner) * (i + 0.5) / 12
        fy = y + corner + (h - 2 * corner) * (i + 0.5) / 12
        points += [(int(fx), y + inset), (int(fx), y + h - 1 - inset), (x + inset, int(fy)), (x + w - 1 - inset, int(fy))]
    return points


def _colours(image, measured: dict) -> None:
    """Each surface's colour as drawn: the commonest pixel on its inner edge, where nothing covers it."""
    surfaces = measured.get("surfaces") or []
    covers: dict[int, list[list[int]]] = {s["i"]: [] for s in surfaces}
    for surface in surfaces:
        parent = surface.get("parent")
        while parent is not None:
            covers[parent].append(surface["rect"])
            parent = surfaces[parent].get("parent")
    for text in measured.get("texts") or []:
        surface = text.get("surface")
        while surface is not None:
            covers[surface].append(text["rect"])
            surface = surfaces[surface].get("parent")
    width, height = image.size
    for surface in surfaces:
        counted: Counter = Counter()
        for point in _edge_points(surface["rect"], int(surface.get("radius") or 0)):
            if not (0 <= point[0] < width and 0 <= point[1] < height):
                continue
            if any(_inside(point, rect) for rect in covers[surface["i"]]):
                continue
            counted[image.getpixel(point)[:3]] += 1
        surface["color"] = "#%02x%02x%02x" % counted.most_common(1)[0][0] if counted else None


def shoot(here: Path) -> dict:
    from PIL import Image

    shot_input = json.loads((here / "shot-input.json").read_text(encoding="utf-8"))
    results = []
    for width in shot_input.get("widths") or [390, 1280]:
        page = _page(here, shot_input, width)
        window = max(width, MIN_WINDOW)
        # The page's layout does not follow the window's height (its scroller is let out), so it is
        # measured in a short window and drawn in one as tall as it is.
        measured, dumped = None, None
        for _ in range(2):
            # A cold Chromium now and then returns the page before its script has run; once more is enough.
            dumped = _chromium(page, window, 900, "--dump-dom")
            measured = _measured(dumped.stdout)
            if measured is not None:
                break
        if measured is None:
            results.append({"width": width, "error": "the page did not finish drawing",
                            "stderr": (dumped.stderr if dumped else "")[-1500:]})
            continue
        if measured.get("error"):
            results.append({"width": width, **measured})
            continue
        height = max(200, min(int(measured.get("height") or 900), MAX_HEIGHT))
        picture = here / f"shot-{width}.png"
        drawn = _chromium(page, window, height, f"--screenshot={picture}")
        if not picture.exists():
            results.append({"width": width, **measured, "error": "the screenshot was not taken",
                            "stderr": drawn.stderr[-1500:]})
            continue
        with Image.open(picture) as image:
            _colours(image.convert("RGB"), measured)
        results.append({"width": width, **measured, "screenshot": picture.name})
    return {"widths": results}


if __name__ == "__main__":
    folder = Path(sys.argv[1] if len(sys.argv) > 1 else ".").resolve()
    print(json.dumps(shoot(folder), ensure_ascii=False))
