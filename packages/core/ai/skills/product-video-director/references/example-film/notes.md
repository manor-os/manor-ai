# Example: the first 28 seconds as one film

The model to follow for how a video looks and moves. It covers three plan parts
of a music workspace product's video (the song, the Marketplace and install,
the AI team), made by hand from the same captured screens a Director gets.
Earlier versions of the same 28 seconds were a slide per part (a headline at the
top left, a block of cards, things fading in place, a hard cut to the next
part); people judged them average. This one was chosen as the quality to aim
for. Learn how it is made; draw your product's own things in your own look.

What makes it a film rather than slides:

- **One world, one camera.** Everything lives in one large space (`#pr-w`); a
  camera puts a world point at the centre of the frame
  (`cam(z, wx, wy) = {x: 960 - wx*z, y: 480 - wy*z, scale: z}`, origin 0 0) and
  travels from one idea to the next: it pulls back as the release work piles
  up, follows that work down into the search, pushes toward the Blueprint's
  art, moves down to the install settings, and drifts toward each team member
  as they are named.
- **Each idea grows out of the last one.** The release tasks are pulled into the
  search box ("On Manor"); the camera zooms through the Blueprint's own art
  into the workspace it sets up ("One Blueprint"); pressing Install Live opens a
  circle that becomes the next space, the team. No part starts on a fresh
  headline layout.
- **Every beat on a word.** The tasks land on "release work", "JR Music" types
  on "find", the listing lands on "Release", the "Blueprint" tag stamps on
  "Blueprint", each workspace part lands on "whole", "music" and "workspace",
  the switch lands on "live", the underline sweeps "runs on its own", and each
  agent lights as its role is said. Times come from `compositions/caps.html`.
- **Concrete from the first frame.** It opens on the song itself (real cover,
  title, artist, a moving waveform), not a title card.
- **Real, distilled, large.** Real names, states and covers only; the listing,
  the workspace, the two install settings and the team are redrawn with just
  what the narration names, at 30 to 92 px.
- **A look from the product.** The product's own art is a warm engraving, so the
  stage is paper (`.warm`): cream surfaces in two steps, ink type, one deep
  teal accent for what to look at. Another product gets its own stage.
- **No headlines needed.** The pictures and the subtitles carry the meaning;
  the frame never repeats the narration as text.

## Building it in Manor

A Manor project is the same shape: `compositions/film.html` is the whole video,
with the world, the `cam()` helper and a set marker and a timeline marker per
plan part. Place each part's set where the camera will travel, replace its
markers part by part with `patch_files`, and make every cut between parts a
camera move as this example does.

The composition is `compositions/film.html`, measured as changing about two
thirds of the time with no stretch of 2 s or more without something new.
