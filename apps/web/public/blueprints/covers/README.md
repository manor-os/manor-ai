# Blueprint concept covers

Sixteen AI-generated editorial illustrations. Ten were produced with the built-in
image_gen tool on 2026-09-11; JR AI Music First Release was added on 2026-09-22
Video Studio on 2026-10-02 and Video Series Studio on 2026-10-25 (OpenRouter
`google/gemini-3-pro-image`) in the same visual system. GIF Studio was added on
2026-11-06 using GPT Image 2.6 Sunburst through Manor's image generation flow, and
Image & Video Studio on 2026-11-26 (OpenRouter `google/gemini-3-pro-image-preview`,
LANCZOS-fitted to 1672 × 941).
They identify each Blueprint's purpose; they are
not product screenshots, customer evidence or verified Workspace outputs.

They follow the existing Blueprint visual system:
fine Japanese editorial ink linework, selective crosshatching, aged paper and
one restrained accent hue. Ten covers use relevant work scenes and objects;
five use an optional Manor character. Neither a person nor an M mark is
required for a scene-only cover. The rejected paper-craft batch is not shipped.

Each listing explicitly labels the first gallery item as an AI concept cover.
Existing browser screenshots and finished videos remain unchanged, in their
original order after that cover. Only manifest cover/gallery metadata changes;
no Workflow, Agent, permission, install requirement or runtime state changes.

The images are 1672 × 941 pixels, approximately 16:9. The original ten WebP
files use quality 85 encoding without post-generation resizing, cropping or
compositing. The JR cover was LANCZOS-resized to 1672 × 941 before the same
WebP encoding; the Video Studio and Video Series Studio covers were LANCZOS-resized to 941
pixels high and center-cropped by 7 pixels per side to 1672 × 941. Original PNGs were retained separately. No third-party logos,
real customer data, readable interface text or model-produced claims are used.
The optional character's white M is reference-guided generated artwork, not a
composited logo.

The authoring records retain the full prompts and revision steps, original
image hashes, composition modes, shipped WebP hashes and exact sizes. Each
filename matches its Blueprint slug; the corresponding manifest lives under
`packages/core/blueprints/configs/creative`, `recording`, `solo_company` or
`video_studio`.

Verification: all sixteen images were decoded and visually inspected. Automated
checks preserve the existing evidence galleries and confirm that cover URLs do
not enter the installable runtime sections. JR AI Music First Release and
Video Studio are cloud-only catalogue listings; the remaining covers do not change
public/self-hosted availability of any Blueprint.

## GIF Studio

`creative-gif-v1.webp` replaces the earlier SVG/PNG design with an AI-generated
animation workbench: a loop of sequential drawings, a flipbook and a restrained
vermilion accent. The Podcast and Video Series covers supplied the style
references. The selected 1672 × 941 PNG was encoded at WebP quality 85 without
resizing, cropping, compositing or added text. Its prompt, model, Document
reference and source/final hashes are recorded in `docs/blueprint-cover-prompts.json`.
The cover is a static concept illustration, not evidence of a generated GIF.

## Ad Video Studio

`ad-video-studio-v1.webp` is an AI-generated concept cover (GPT Image 2 through
Manor's image generation, with the Podcast and Video Series covers as style-only
references): a small food-commercial set with a plated brunch dish, a camera on
a slider and three empty frames in the ad formats it delivers (9:16, 4:5, 1:1).
The 1672 × 941 PNG was encoded at WebP quality 85 without resizing, cropping,
compositing or added text. Its prompt, model and source/final hashes are
recorded in `docs/blueprint-cover-prompts.json`. It is a static concept
illustration, not a generated ad or evidence of an output; the Blueprint is a
cloud-only catalogue listing.
