# Building blocks for product shots

These are techniques: cursor and click, crops, redrawn controls, camera. The
look and the way a video moves come from `example-film/`: elements drawn large
on the stage, one camera, no white windows and no headlines. The window pieces
below come from an older product video (`example-coze/`); take a technique from
them, never the window or its layout. Class names refer to
`example-coze/style.css`; the example's `index.html` names scenes `s01`..`s08`,
and the copied files map as hook = `s01`, feature-chat-result = `s04`,
feature-tabs-click = `s06`, cta = `s08`.

## Film structure

The video is one composition, `compositions/film.html` (see SKILL.md,
"Building the film"): a `<template id="film-template">` holding the root
`<div id="film-root" data-composition-id="film" ...>`, the world
`#film-world`, a `<style>`, and one script that builds the paused GSAP
timeline and registers it as `window.__timelines['film']`. Each part's set is
a group inside the world at its own place; its animation uses absolute times
inside the part's window, and the camera moves the world between sets:

```js
tl.to('#film-world', {...cam(1.4, 3200, 1500), duration: 0.9, ease: 'power3.inOut'}, 16.2);
```

Enter by motion (`fromTo` on `x`, `y` or `scale`, not on `opacity`): the
first frame of a part already shows its picture, because the camera arrives
on it.

## Redrawn controls

Draw the part of the screen the beat is about, not the window around it: the
one switch, the three rows, the card and its badge, large and in the video's
look. A drawn surface needs depth in steps or it reads as a placeholder:

```css
.surf-1{background:color-mix(in srgb,var(--stage) 86%,#fff);border:1px solid rgba(255,255,255,.08);
  box-shadow:inset 0 1px 0 rgba(255,255,255,.06),0 24px 60px rgba(0,0,0,.35);border-radius:24px}
.surf-2{background:color-mix(in srgb,var(--stage) 76%,#fff);border:1px solid rgba(255,255,255,.10);border-radius:18px}
```

On a light stage, step darker instead. Keep the accent for the one element the
beat is about: the selected option, the result, the confirmation.

A two-way choice, its knob landing on the spoken word:

```html
<div class="surf-1" style="display:flex;position:relative;height:150px;width:1200px">
  <div id="knob" class="surf-2" style="position:absolute;left:10px;top:10px;width:580px;height:126px;background:var(--accent-deep)"></div>
  <div class="opt">Live</div><div class="opt">Simulation</div>
</div>
```

```js
tl.fromTo('#knob', {opacity: 0, scale: .9}, {opacity: 1, scale: 1, duration: .3, ease: 'back.out(1.8)'}, wordLive - .08);
```

When a beat needs a whole screen (a chat, a feed), use a titled window:
`.win` (rounded panel with shadow) > `.win-bar` (the window title) > `.view`
holding absolutely positioned blocks, laid out at a logical size (about
1060 x 440-680) with the camera scaled instead of the font sizes, and only the
blocks the narration needs.

Blocks redrawn with the screen's exact texts:

- `.ui-title` heading; `.ui-search` with `.q` text and `.caret`
- `.ui-chips` > `.chip` (`.chip.on` selected); select with
  `tl.set(chip, {backgroundColor: 'var(--accent-deep)', color: '#fff'}, at)` and a
  small scale pop (switch at once: a half-faded colour pair fails contrast)
- `.card` with `.thumb` image, `.card-t`, `.card-d`, `.badge`
- `.row` list rows with an image icon (`.ico`) or a brand-tinted initial (`.mono-i`)
- `.ui-chat` > `.msg.m-user` bubble, `.msg.m-agent` with avatar `.av`, `.msg.m-step`
  with a `.tick`, `.msg.m-result` result card with `.r-thumb` image
- `.ui-pics` row of real page images (`.pic-l`) when a screen has no picture

Reveal a block's items in a stagger (`fromTo` opacity 0 to 1 on the items, with
the block itself set visible at the same moment). Reveal soon after the window
lands: an empty window reads as a blank shot.

## Design system (kit.css)

The palette variables and small parts below are yours to use or restyle; the
older layout classes (a text column with a headline, a titled window) belong to
the white-window look of `references/example-music/`, not to the standard.

- `.pvk-chip`s and `.pvk-stat` (`<b>6</b><span>AI roles</span>`) for a real
  label or number.
- `.pvk-pic` the picture area at the right (x 880-1840, y 110-860).
- `.pvk-window` + `.pvk-bar` a titled product window; `.pvk-row` with `.pvk-av`,
  `.n` and `.r` a person or item row; `.pvk-badge` (`.warn`), `.pvk-btn`
  (`.pri`), `.pvk-label` + `.pvk-field`, `.pvk-tag` for rebuilt screens.
- `.pvk-end` the end card: `<b>Product</b><div class="cta">...</div><div class="line">...</div>`.

## Walkthrough kit

`PVK.crop(box, 'assets/references/shot.png', 0.05, 0.10, 0.40, 0.30)` shows the
region that starts 5% from the left and 10% from the top and is 40% wide and 30%
tall, read off the screenshot you looked at; no pixel sizes are needed. Give the
box the region's shape so it is not stretched.

`assets/kit.js` (already linked in `index.html`) gives every scene `PVK`:

- `PVK.cursor(root, x, y)` adds a cursor to the scene root and returns it.
- `PVK.moveTo(tl, cur, selector, at, {duration, dx, dy})` moves it to an
  element's centre; returns the time it arrives.
- `PVK.click(tl, cur, selector, at)` presses with a ripple; returns `at + 0.2`.
- `PVK.type(tl, root, selector, text, at, {cps})` types the text into an element;
  returns the time typing ends.
- `PVK.ring(tl, root, selector, at, hold, pad)` highlights a control.

Targets are measured when the scene builds, so keep a target in place while the
cursor travels (move the camera before or after). Chain the returned times so
each step starts when the previous one ends, and let the screen respond after a
click: a list filters, a dialog slides up, a reply appears.

## Theme

`kit.css` sets `--brand` from the storyboard's `brand_color` and derives
`--stage` and `--stage-2` (deep backgrounds), `--accent` (bright highlight),
`--accent-deep` (buttons), `--card`, `--ink` and `--ink-muted`. Classes:
`pvk-stage` (the scene background with soft brand glows), `pvk-window` and
`pvk-bar` (a product window and its title bar), `pvk-title` (with `.em` in the
accent), `pvk-kicker`, `pvk-caret`. Change `--brand` in `style.css` only when the
storyboard has none.

## Icons and drawings

Every project has `icons.css`: duotone icons as classes, tinted by `color` and
sized by `font-size`:

```html
<span class="ico i-robot" style="font-size:96px;color:var(--accent)"></span>
```

Built-in icons: robot, users-three, user-circle, chat-circle-text, chat-centered-dots,
envelope, paper-plane-tilt, calendar, clock, timer, table, file-text, files,
folder, notebook, book-open, database, brain, lightbulb, magic-wand, sparkle,
lightning, gear, sliders, flow-arrow, tree-structure, graph, kanban,
list-checks, check-circle, seal-check, shield-check, lock, hand-pointing,
cursor-click, storefront, shopping-cart, megaphone, globe, link,
plugs-connected, chart-line-up, chart-bar, chart-pie, trend-up,
currency-dollar, receipt, image, video-camera, film-strip, microphone,
pen-nib, magnifying-glass, rocket-launch, target, trophy, briefcase,
buildings, package, bell, warning, play, cube, stack, squares-four,
puzzle-piece, handshake, arrows-clockwise.

Any other icon this product's world needs (a coffee cup, a parcel, a
stethoscope) comes from the same duotone set at phosphoricons.com: fetch it by
name, save it and push it like a page image, then use it through the same
class:

```bash
curl -sfL -o /tmp/coffee.svg \
  https://cdn.jsdelivr.net/npm/@phosphor-icons/core@2.1.1/assets/duotone/coffee-duotone.svg
```

```html
<span class="ico" style="--i:url(assets/references/coffee.svg);font-size:96px;color:var(--accent)"></span>
```

If a fetch fails, pick the closest built-in icon or draw the shape in SVG.

`example-diagrams/` tells Manor's story (tools pulled into one workspace, a
Blueprint becoming a team, a request flowing to an approved result). Its
pictures fit Manor only; take its techniques for this product's own pictures:

- `d1`: items scattered and tied by dashed lines, then pulled into one place.
- `d2`: a real card with its cover image, a cursor click, an arrow that draws,
  then parts arriving around a centre, their lines drawing one by one.
- `d3`: steps on one rail. Text types itself, checks tick, a bar fills, the
  rail fills to each step, and a click changes a state.

Draw a line by animating `strokeDashoffset` from one more than its length to
0 (exactly the length leaves a dot at its start). Put a label on its own
background so lines never run through text. Keep icons at 56 px or more and a
diagram's labels at 28 px or more.

## Living UI

A redrawn screen should act, not just sit under a camera move:

- Count up a number: tween a plain object and write the rounded value into the
  element on update (`tl.to(o, {v: 38, duration: 1.2, ease: 'power2.out',
  onUpdate: () => el.textContent = Math.round(o.v)}, at)`).
- Type out a message or draft: reveal it character by character the same way
  (`el.textContent = text.slice(0, Math.round(o.n))`) with the `.caret`
  blinking after it.
- Fill a list or board: rows and cards enter one by one (`fromTo` y 18 to 0,
  stagger 0.12 s), newest at the top for a feed.
- Change state: a status chip turns from running to done with a `.tick`, a
  progress bar fills, a toast slides in with the result.
- Take the texts, numbers and results from what discovery read or performed;
  never invent them.

## Camera

Put the window inside a frame-sized `.lens` (overflow hidden) and move a `.cam`
wrapper with `transformOrigin: '0px 0px'`. This pose puts a point of the window
at the picture centre, never shows past the window's edges, and keeps a target
of half-height `halfH` above the subtitle band:

```js
function cameraPose(winW, winH, s, cx, cy, halfH = 0) {
  const W = 1920, top = 44, bottom = 922, bandCy = (top + bottom) / 2;
  const sw = winW * s, sh = winH * s;
  let x = W / 2 - cx * s, y = bandCy - cy * s;
  x = sw <= W - 140 ? (W - sw) / 2 : Math.min(70, Math.max(W - 70 - sw, x));
  y = sh <= bottom - top ? (top + bottom - sh) / 2 : Math.min(top, Math.max(bottom - sh, y));
  y = Math.min(y, bottom - (cy + halfH) * s);
  y = Math.max(y, top - (cy - halfH) * s);
  return {x, y};
}
```

Wide shot: `s = min(1.45, 1740 / winW, 878 / winH)`. Close-up on an action
target: up to 1.25 times the wide scale, small enough that the target stays whole.
Move 0.8-0.9 s before the action with `power3.inOut`; keep moves at least 1.6 s
apart and never overlap two tweens on the same property of one element.

## Cursor, click and highlight

`.cursor` is an SVG arrow positioned inside the window; move it with `tl.to` to
the target, then `.ripple` (scale 0.3 to 1.6, opacity 0.55 to 0) and a cursor
press (`scale 0.85`, yoyo). `.ring` is the highlight: put it on a picture or a
control only, never on plain text.

## Entrances

A picture rises in from below (`y: +900` to its pose, 0.9 s, `expo.out`) or
grows into place (`scale 0.9 to 1`); words grow into place rather than rising
out of a mask, so no frame shows cut glyphs.

## Word cues

`compositions/caps.html` lists when each subtitle word lights up (the `caps`
table: caption, start, end, slide-in, then one time per word). Read the words a
beat lands on and write their times into the scene as scene time (the word's
time minus the scene host's `data-start`):

```js
// "you choose live or simulation": live 14.23, simulation 15.14; scene starts 8.30
const wordLive = 5.93, wordSim = 6.84;
```

A thing starts to arrive 0.2 to 0.3 s before its word; an action lands on it.

## Transitions and exits

- Grow into the next shot: the element the beat ends on scales up (0.45 s,
  `expo.out`) until it is the next shot's frame, or the next shot starts at the
  last focus's place and size.
- Collapse: the frame shrinks into one element (`scale` toward a point,
  `power2.in`, 0.3 s), which then becomes the next thing.
- Put away: pieces leave one per beat (`stagger` 0.06-0.1 s, `power2.in`),
  until one element is left.
- Draw a connecting line between two shots (see "Icons and drawings").

Never fade a whole scene to the background, and never three transitions of one
kind in a row.

## Opening and ending

- Hook: open from the first frame on what the first sentence names: the
  product doing its thing or the problem it solves, redrawn, with no headline.
- End card: first the opening's picture returns with the work done, then the
  product name large, the call to action and the public URL. The end card
  holds; it does not exit, and it may hold a few seconds past the last sentence
  while the music plays. Never reuse a scene's window as the end card.

## Technical rules that review enforces

- Files stay under 300 lines; split long scenes into sub-compositions.
- One `<img>` source may appear once per composition: add `?v=2` to a repeat.
- Contrast is sampled from rendered pixels: small white text on a brand fill
  needs the deep accent (`--accent-deep`); muted text must read on every surface.
- Nothing painted may extend past the 1920 x 1080 canvas: clip camera moves in
  the `.lens` and draw glows as backgrounds of the window, not separate layers.
- Text blocks must not overlap each other in any frame (a title leaving while
  another arrives counts).
- A word or letter reveal keeps punctuation with its word: split on spaces
  only, keep "it's" or "There's" in one span, and set the spans
  `display: inline-block` with `white-space: pre` on the spaces, so no gap
  appears after an apostrophe.
- Use only installed fonts: Roboto, Lato, Noto Sans / Noto Serif, Noto Sans CJK SC.
