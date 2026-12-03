# Example: the craft at the quality bar, in one look

A hand-made 61-second video for a music workspace product, from an approved
six-part script, its measured narration and real screenshots. It is one look for
one product: learn its craft (ideas, beats, real names and images, fill), never
its layout, colours, type or story. Another product gets its own art direction.

It was made before the Skill asked for redrawn screens: where it shows a crop of
a whole screen (m2's Marketplace and Install dialog), redraw the control the
narration names instead. Crops stay right for images: avatars, covers, video
frames.

Every part follows the same recipe, with its own picture:

Each part starts from an idea, a change the viewer feels, and one creative move
that shows it:

| Part | Idea | Move |
|---|---|---|
| m1 | release work scattered everywhere becomes one team in one place | gather |
| m2 | a whole studio is one search and one dialog away | zoom in, reveal |
| m3 | raw material goes in, finished music videos come out | flow, build up |
| m4 | among everything planned, one thing needs you now | spotlight |
| m5 | the work is ready; you decide | reveal, spotlight |
| m6 | the finished work, then the invitation | before and after, end card |

| Part | Narration (sentences) | Beats on the sentence times | Real material |
|---|---|---|---|
| m1 | the problem, then the promise | scattered release files tumble in; on the second sentence they fold into the workspace window and the six roles cascade in with their avatars; a supporting line and two numbers land | avatars cropped from the team screenshot |
| m2 | start in the Marketplace; explore the studio | the real Marketplace in a titled window, the cursor types the search; it opens the blueprint and the real Install dialog comes forward; the roles the narration names arrive as chips | Marketplace and Install dialog crops |
| m3 | bring material together; the team's workflows | three inputs arrive (the song moves); on the second sentence they fly into the workflow window and each workflow turns ready; the finished music videos rise | cover crops |
| m4 | plan and calendar; what needs you | the campaign card and the month; the dated item rings and the warning pulses; Needs you slides in and the cursor goes to Open | rebuilt from the observed texts |
| m5 | watch, read, choose | the real video frame plays (it shows its own lyrics, so nothing is drawn over it); the post types itself in as it is named; the cursor visits Revise, then Accept | video frame crop, exact post texts |
| m6 | the close | the finished work side by side, then the end card alone | one cover crop |

What makes it read as designed (the craft, not the look):

- This video's look: a dark studio stage, a text column with the picture beside
  it, snappy motion. Another product might be light and editorial, full-bleed
  and cinematic, or diagram-led.
- Product screens are titled windows (`.pvk-window` with `.pvk-bar` naming the
  product and the screen); people rows carry their real avatars (`.pvk-row`,
  `.pvk-av` with `PVK.crop`).
- Two or three beats per part, started on the sentence times in `TIMING.md`, so
  the picture changes when the narration moves to a new thing.
- Every image crop uses `PVK.crop(box, src, left, top, width, height)` with
  fractions read off the screenshot; the box has the region's shape.
