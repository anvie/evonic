# Video Generator Skill

The **Video Generator** skill gives agents two tools:

| Tool | Purpose |
| --- | --- |
| `generate_video` | Generate a validated video artifact through an enabled provider. |
| `list_providers` | List the providers that are currently available and enabled, with their capabilities. |

Providers: `comfyui` (local) and `mock` (development only).

## Availability model

A provider is listed and usable when it is **registered** and its `<id>_enabled`
toggle is **on**. That toggle is the only gate. `list_providers` reports each
provider's `configured` flag and the `missing_config` labels that still need an
administrator value. For ComfyUI this includes the workflow template file: a
template name is not considered configured until the matching JSON file exists
in the provider's `workflows` directory.

---

## ComfyUI provider

ComfyUI is a **local** provider: it submits an administrator-approved workflow
template to your own ComfyUI server, polls the job, and downloads the first video
output.

Unlike the Image Generator, **no default video workflow is bundled**. Video
models and custom nodes vary too much to ship a portable graph, so an
administrator must export one from their own working ComfyUI setup. The default
template name is **`Anim-H3`**.

### Prerequisites

1. A running ComfyUI server that is **reachable from the Evonic host**.
2. A working video workflow, including every model, VAE, text encoder, LoRA and
   custom node it references, already installed on that ComfyUI. The provider
   does not install or validate models.
3. (Optional) An API key if a reverse proxy in front of ComfyUI requires one.

### Step 1 — Export the workflow in **API format**

In ComfyUI:

1. **Settings → Enable Dev Mode Options**.
2. Open the working video workflow, then in the **Workflow** menu choose
   **Save (API Format)**.

The file must be the flat, node-id keyed JSON that looks like this:

```json
{
  "3": { "class_type": "KSampler", "inputs": { "seed": 0, "positive": ["6", 0], "latent_image": ["5", 0] } },
  "5": { "class_type": "EmptyLatentVideo", "inputs": { "width": 832, "height": 480, "length": 81 } },
  "6": { "class_type": "CLIPTextEncode", "inputs": { "text": "a prompt", "clip": ["11", 0] } }
}
```

> ⚠️ The normal **Save / Export** writes the *UI* format (top-level `nodes`,
> `links`, `definitions`). The provider rejects that format with
> `provider_configuration: ... has no prompt input to fill`. Always export with
> **Save (API Format)**.

### Step 2 — Install the workflow template

Place the exported file under the provider's workflow directory:

```
skills/video-generator/backend/providers/workflows/Anim-H3.json
```

* `<name>` must equal the **Workflow Template** setting you configure in Step 3.
  Spaces and hyphens are allowed, so `Anim-H3` maps to `Anim-H3.json`.
* The name is sanitised: path separators, `..` and leading dots are rejected.
* Workflow files are server-specific, so keep them out of version control:

  ```bash
  printf '%s\n' 'skills/video-generator/backend/providers/workflows/Anim-H3.json' >> .git/info/exclude
  ```

### Step 3 — Configure the provider

Open **Settings → Skills → Video Generator**, pick **ComfyUI** in the provider
selector, and fill in:

| Field | Required | Description |
| --- | --- | --- |
| **Enabled** | yes | Turns the provider on. This is the only availability gate. |
| **ComfyUI Endpoint** | yes | Base URL of the ComfyUI API, e.g. `http://127.0.0.1:8188` (ComfyUI's default port) or `http://comfyui-host:8188`. HTTP and private hosts are allowed for local providers. It must be reachable **from the Evonic host**. |
| **ComfyUI Workflow Template** | yes | Template name resolved to `providers/workflows/<name>.json`. Defaults to `Anim-H3`. |
| **ComfyUI Job Timeout (seconds)** | no | Overall deadline for one job, `1`–`3600`. Default `900`. Raise it for long video renders or busy queues. |
| **ComfyUI Polling Interval (seconds)** | no | How often the job history is checked, `1`–`15`. Default `3`. |
| **ComfyUI API Key** | no | If set, sent as `Authorization: Bearer <key>` on every request. |

Global settings that affect all providers:

| Field | Description |
| --- | --- |
| **Default Provider** | Provider used by `generate_video` when the call omits `provider`. Set it to `comfyui` to make ComfyUI the default. |
| **Maximum Videos Per Request** | Videos made in one provider request, `1`–`4`. Default `1`. A call may ask for up to `8`: the ones over this limit are **queued** and made in batches of this size, one after another (never refused). |
| **Requests Per Minute Per Agent** | Rolling per-agent request cap. Default `4`. A request over the cap waits in the queue until the window frees up. |
| **Maximum Concurrent Requests Per Agent** | In-flight cap, `1`–`4`. Default `1`. Other requests of the agent (for example several `generate_video` calls started in parallel) wait first come first served until a running one finishes. |
| **Videos Per Day Per Agent** | Rolling quota. Default `10`. A request that would pass it waits until enough videos leave the window. |
| **Queue Wait (seconds)** | How long a request may wait in the queue before it is refused as rate limited, `1`–`86400`. Default `3600`. |
| **Maximum Output Size (MB)** | Accepted artifact size, `1`–`512`. Default `200`. |

> A setting above its cap (for example Maximum Concurrent Requests above `4`) is held to the cap instead of making every
> request fail; a value that is not a positive number is still reported, naming the setting.

> A queued call blocks until its turn comes and its videos are made, so the caller should run it in the background
> (the Videra App plugin's `start_video` does) rather than hold a chat turn open.

> After changing provider **code**, restart Evonic so the provider package is
> reloaded. Changing `skill.json` settings only needs a page refresh.

### How the provider injects your request

The adapter only writes provider-neutral values into your approved graph —
agent input never reaches arbitrary nodes.

| Input | Target selection |
| --- | --- |
| Prompt | The text node linked from the first sampler's `positive` input; else the first text-encoding node with a literal `text`; else a string node titled **"User Prompt"** (or an unambiguous single string node). |
| Negative prompt | The text node linked from the first sampler's `negative` input; else a text-encoding node titled **"Negative"** with literal text; else a string primitive titled **"Negative"**. When the graph has no negative conditioning target, the prompt is not applied and a warning is returned. |
| Seed | The first sampler / seed / noise node exposing `seed` or `noise_seed`. If the request omits a seed, one is generated per requested video. |
| Size | The first latent/video node exposing `width`/`height`. If the request omits `size`, the workflow's own dimensions are used. |
| FPS | The first node exposing `frame_rate`, `fps`, `frame_rate_value`, `fps_value`, or `frame_rate_float`, preferring video/create/combine nodes. |
| Frame count | The first node exposing `length`, `frame_count`, `num_frames`, `video_frames`, `frame_num`, `frames`, `video_length`, or `num_video_frames`, preferring video/latent/sampler nodes. `duration_seconds` is converted to a frame count using the requested fps or the workflow's frame rate. |
| Duration | When no literal frame-count input exists, a numeric `value` on a node titled with **"Duration"** (for example `Float (Duration)` in MiniMax H3 graphs) receives the requested seconds. A request that only sets `frame_count` is converted back to seconds using the workflow's frame rate. |

If a requested value has no discoverable target, the provider leaves the
workflow untouched and returns a `warnings` entry in the tool result rather than
guessing at an unrelated node.

> **Negative prompt availability depends on the template.** The adapter accepts
> `negative_prompt`, but it can only apply it when the approved graph exposes a
> negative conditioning input. Single-conditioning graphs such as the bundled
> `Anim-H3` (MiniMax H3 with `BasicGuider`) have no negative target, so the
> request succeeds with a warning and the graph is submitted unchanged.

Known ComfyUI quirks handled automatically:

* `SaveImageExtended` metadata saving is disabled (avoids `KeyError: 'workflow'`).

### Reference images (image-conditioned video)

A workflow can condition a generation on stills: a character sheet, a location
plate, or a style frame. Pass up to **9** paths in `generate_video`'s
`reference_images` argument:

```json
{
  "prompt": "<Picture 1> walks through <Picture 2>, saying \"Subhanallah...\"",
  "reference_images": ["data/attachments/<agent>/.../location.png"],
  "duration_seconds": 8,
  "fps": 24,
  "seed": 42
}
```

The adapter then:

1. validates each file (PNG, JPEG or WebP, ≤ 10 MB, magic-byte checked),
2. uploads it to ComfyUI with `POST /upload/image`, storing it under a
   content-hashed name (`evonic-ref-<n>-<hash>.<ext>`) so repeated runs reuse the
   same upload,
3. wires the uploaded name into the conditioning node:
   * `MiniMaxH3ReferenceToVideo` → `ref_images.ref_image_<n>`,
   * `MiniMaxH3ImageToVideo` → `first_frame`.

Uploaded images are **appended after** the reference slots the template already
wires, so an administrator-provided character reference keeps `<Picture 1>` and
the first agent image becomes `<Picture 2>`. Reference tags in the prompt must
match that order.

Two constraints matter:

* **Path confinement.** Agents may only reference their own chat attachments
  (`data/attachments/<agent>/`) or their own artifact directory. Absolute paths
  elsewhere, `..` traversal, and other agents' files are rejected with
  `permission_denied`. Paths are resolved on the **Evonic host**: a relative
  path is taken from the repository root and a bare filename is looked up inside
  the agent's own roots, so agents can pass either the path they were shown or
  just the attachment's filename.
* **Template support.** If the workflow has neither a
  `*ReferenceToVideo` nor a `*ImageToVideo` node, the request fails with
  `invalid_request` instead of silently dropping the images. Providers without
  the `supports_reference_images` capability reject the argument outright.

### Supported output nodes

The provider reads the first supported file from the ComfyUI history entry under
any of these keys:

* `videos` / `video` — newer core `SaveVideo`-style nodes.
* `gifs` — VideoHelperSuite `VHS_VideoCombine`.
* `images` — nodes such as `SaveAnimatedWEBP`, and core video nodes that reuse
  the `images` key.

Accepted extensions: `.mp4`, `.webm`, `.mov`, `.mkv`, `.gif`, `.webp`. PNG/JPEG
frame dumps are ignored; if no video container is produced the job fails with
`generation_failed: ComfyUI completed the job without returning a supported
video file.`

### How it talks to ComfyUI

| Call | Purpose |
| --- | --- |
| `POST /prompt` with `{"prompt": <api workflow>, "client_id": <uuid>}` | Queue the job. |
| `GET /history/<prompt_id>` | Poll until the job completes (bounded by the job timeout). |
| `GET /view?filename=&subfolder=&type=` | Download the first video output. |

### Example: the `Anim-H3` template

1. Export the working Anim-H3 workflow with **Save (API Format)**.
2. Save it as `skills/video-generator/backend/providers/workflows/Anim-H3.json`.
3. Configure ComfyUI: Endpoint `http://<comfyui-host>:8188`, Workflow Template
   `Anim-H3`, Enabled on.
4. Make sure the referenced models/LoRAs/custom nodes exist on the ComfyUI server.
5. Call `generate_video(prompt="a paper boat drifting down a rainy street",
   provider="comfyui", size="832x480", fps=24, frame_count=81)`.

### Troubleshooting

| Symptom | Cause / fix |
| --- | --- |
| Provider missing from `list_providers` | Its `comfyui_enabled` toggle is off, or Evonic is still running old provider code — restart Evonic. |
| `configured: false` with "ComfyUI Workflow Template" | The `Anim-H3.json` file is missing or its name does not match the configured template. |
| `provider_unavailable`: "could not be reached within the configured timeout" | The endpoint is wrong or not reachable from the Evonic host. Verify with `curl <endpoint>/system_stats` **on the Evonic host**. |
| `provider_unavailable`: "did not complete the job within the configured timeout" | The queue is long or the model is slow. Raise **Job Timeout** (up to 3600s). |
| `provider_configuration`: "workflow template is not available" | The JSON file is missing or its name does not match the **Workflow Template** setting. |
| `provider_configuration`: "has no prompt input to fill" | The workflow was exported in **UI format**. Re-export with **Save (API Format)**. |
| `generation_failed`: "ComfyUI failed to execute the workflow" | Check the ComfyUI console. Usually a missing model/LoRA/custom node. |
| `generation_failed`: "without returning a supported video file" | The workflow's output node wrote PNG/JPEG frames instead of a video. Use `VHS_VideoCombine`, `SaveVideo`, or `SaveAnimatedWEBP`, or set the node to a supported container. |
| Artifact MIME/container errors | The output file's real bytes do not match its declared type, or the file exceeds **Maximum Output Size**. |

### Security notes

* The endpoint must be an administrator-configured URL; agents cannot override it.
* Local providers may use HTTP and private addresses directly.
* Every outbound call goes through a bounded client: no redirects, size-capped
  responses, and same-origin paths only.
* The workflow graph is administrator-approved. Agents can only supply prompt,
  negative prompt, seed, size, fps and frame count — never node IDs, arbitrary
  inputs, or graph structure.
* Returned artifacts are MIME/container-sniffed before they are written to
  `shared/agents/<agent>/artifacts/`.

---

## Mock provider

The **Deterministic Mock** provider is for automated tests and local development
only. It never contacts the network and produces a small animated GIF whose
colors are derived from the prompt, negative prompt, size, frame count and seed.
It is disabled by default and must be enabled explicitly.
