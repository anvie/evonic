# ComfyUI video workflow templates

This directory holds administrator-approved ComfyUI workflow templates for the
Video Generator skill. A template is a single JSON file exported with
**Save (API Format)**.

## Required file

The skill's default template name is **`Anim-H3`**, which resolves to:

```
skills/video-generator/backend/providers/workflows/Anim-H3.json
```

Place the exported file here before enabling the ComfyUI provider. Until the
file exists, `list_providers` reports the provider as not configured.

## Exporting the file

1. In ComfyUI: **Settings → Enable Dev Mode Options**.
2. Open a workflow that already produces a video successfully.
3. **Workflow → Save (API Format)**.
4. Save the result as `Anim-H3.json` (or another name that matches the
   **ComfyUI Workflow Template** setting).

The API format is the flat, node-id keyed JSON object. The UI format (top-level
`nodes`, `links`, `definitions`) is rejected because the provider cannot locate a
prompt input in it.

## What the provider will fill in

Only provider-neutral values are written into the graph:

* prompt text,
* seed,
* width/height on a latent/video node (only when the request supplies a size),
* fps on a frame-rate input (only when the request supplies fps),
* frame count / length (when the request supplies `frame_count` or
  `duration_seconds`).

No agent-supplied node IDs, model names, or arbitrary inputs are ever injected.
If the workflow has no discoverable target for one of these values, the provider
leaves the workflow unchanged and reports a warning.

## Supported output nodes

The first supported file in the history entry is downloaded:

* `VHS_VideoCombine` (VideoHelperSuite) — usually under `gifs`, emitting
  `.mp4`/`.webm`/`.gif`.
* Core `SaveVideo`-style nodes — under `videos`, `video`, or `images`.
* `SaveAnimatedWEBP` — under `images`, emitting `.webp`.

Accepted containers: `.mp4`, `.webm`, `.mov`, `.mkv`, `.gif`, `.webp`.
Workflows that only save PNG/JPEG frames are rejected.

## Version control

Workflow files are specific to one ComfyUI installation (model names, paths,
custom nodes), so never commit your exported template. The skill ships a
`.gitignore` at its root that ignores everything in this directory except this
README:

```gitignore
backend/providers/workflows/*
!backend/providers/workflows/README.md
```

Exported graphs such as `Anim-H3.json` therefore stay local automatically, and
`git status` no longer reports them. Do not force-add them.
