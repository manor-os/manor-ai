# Script template

The script is what the rest of the video follows: the narration is spoken from it,
the director designs every part from it and its material, and the review checks the
video against it. Its structure comes from the story you chose, not from a fixed
list of scene types.

## In chat (what the person reads)

```
Story: <one line: the story you chose and why it explains this product best>

P01 · <the part's job in the story>
  Hear: <the narration>
  See:  <what is on screen and what changes>
  States: <the screens it moves through, in order, each with its screenshot>
  Material: <screenshot files, exact texts, real results, real images>
  Picture: <real screen | product screen rebuilt from its texts | drawing of how parts connect | ...>
  Weak: <what is thin or missing, if anything>
...
```

## As JSON (what production receives)

- `plan_version`: 1, raised by one each time you change the script after the person
  has seen it.
- `storyboard_format`: `script_v1`.
- `story`: the one-line story and why.
- `product_promise`: one sentence.
- `product_model`: the model's one line, problem, concepts and features (short).
- `brand_color`: the colour of the product's primary buttons as `#RRGGBB`, read
  from your screenshots; always give one (the video falls back to a generic blue).
- `scene_ids` and `scenes`, in order. Each part:
  - `scene_id`: a short stable id such as `P01`.
  - `purpose`: the part's job in the story.
  - `canonical_narration`: the spoken lines.
  - `target_duration_seconds`: the time the narration needs.
  - `on_screen`: the idea as a change the viewer sees (from what to what, such as
    scattered files settling into one workspace), then the screens that carry it.
    "Show the screen" alone is material, not an idea.
  - `picture`: how it is made (`real_screen`, `rebuilt_screen`, `drawing`, `title`,
    or a short description).
  - `texts`: the exact product texts shown on screen.
  - `states`: the screen states the part moves through, in order, each
    `{state, material}` with the artifact id of its own screenshot (an empty field,
    the field typed in, the result). Two to four per part; one only when the part is
    a title or a drawing.
  - `interaction` (optional): real interactions in order, each
    `{action, target, value, result}`, when the part replays a use of the product.
  - `material`: the artifact ids of the screenshots and images it uses.
  - `privacy`: what must be hidden on those screens.
  - `notes`: anything the director should know.
- `canonical_narration`: every part's narration joined.
- `must_show_coverage`: for each `request.must_show` item, the part ids that show it
  (an empty list with a reason in `director_notes` when it is left out).
- `listed_side_effects`: every operation you performed that changed saved data.
- `estimated_duration_seconds` and `output_profile` (copied from the request).
- `director_notes`: what the person asked for that the director must keep.

`material` is a separate list: one item per screenshot receipt or real image, with
`artifact_id`, `kind` (`image`), `source` (`browser_capture` or `product_image`),
`mime_type`, `status` (`ready`), `document_id`, `fs_path` or `url`, `scene_id` and a
`provenance.note` saying what it shows.
