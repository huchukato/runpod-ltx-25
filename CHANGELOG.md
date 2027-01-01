# Changelog

## v1.2.9

- Branding: worker renamed to "LTX 2.3 | LTX 2.5 - Video & Audio Generation" (hub title, README H1) to reflect both bundled model stacks; new media banner; Ko-fi badge aligned to shields.io for-the-badge style

## v1.2.8

- `live_preview.enabled: false` now strips the baked `LTXPreviewOverride` node — previously it only skipped the KJ injection, so the baked node still decoded previews every step and emitted `ltx_preview` events; consumers rewire to the model passthrough, and `preview_fps`/`max_resolution` job overrides apply when enabled (same behavior as the MMH3 worker)

## v1.2.7

- 10Eros bumped to v1.5: `10Eros_v1.5_INT8_DMD_TFO` (transformer-only, DMD hybrid v2 baked) replaces `10Eros_v1.4_DMD_int8_convrot` — LTX23 API workflows now reference it; v1.4 moved to `models-deprecated.txt` for GC (~29 GB reclaimed on the shared volume)

## v1.2.6

- Fixed the LTX 2.3 spatial upscaler manifest URL — the file lives at the repo root of `Lightricks/LTX-2.3`, not under `latent_upscale_models/` (populate 404'd and preflight rejected LTX23 jobs)

## v1.2.5

- LTX 2.3 stack added to `models-manifest.txt`: 10Eros v1.4 DMD merged int8 DiT, gemma-3-12b biproj fp8 text encoder + `ltx-2.3_text_projection_bf16`, official `LTX23` video/audio VAEs and the 2.3 spatial latent upscaler — the same endpoint now serves both 2.3 and 2.5 workflows (~47 GB extra on the shared volume)
- `/api/view` prefixed endpoints (unprefixed `/view` is deprecated upstream)

## v1.2.4

- Temporal latent upscaler dropped: removed from `models-manifest.txt` (the WFs no longer use it) and added to `models-deprecated.txt` so existing volumes GC it on the next cold boot

## v1.2.3

- `camera_tag` job param writes the Qwen Forge camera-move dropdown (structured [TAG] overrides instead of camera wildcards)

## v1.2.2

- Temporal latent upscaler: keeps the 50fps saver even without RIFE (the x2 is temporal, not spatial) and neutralizes the a/2 halving so the base latent generates at full PVR resolution

## v1.2.1

- Prompt-trace label renamed to "Qwen Forge Prompt" (was "Final prompt (QwenVL)")

## v1.2.0

Forge stack: the 4 API workflows move to ForgePack — `ForgeEnhance` (RelayVSR x2 + RIFE v4.26 in one node, `job.post_processing` = passthrough/upscale/rife/upscale_rife, legacy `upscale`/`rife` bools still map) replaces the TRT upscale+RIFE chain, `LTXPreviewOverride` (native in the graphs) streams `ltx_preview` ws events to the live-preview reporter, `PixaromaSaveVideo` dual savers are pruned to the fps the chosen mode actually produces (linked fps resolved through the Director's frame_rate), `PixaromaSeed` runSeed is rewritten per job, `bypass_nodes` drops nodes with same-index-link rewiring, `seconds` also covers the PrimitiveFloat Duration, and the Director timeline builder syncs the canvas widgets (end_frame/end_second/duration_seconds/guide_strength) and honors string "off" for `enhance`. Nodes: VideoHelperSuite, Easy-Use, KJNodes and both TRT packs out; ForgePack in. Models: rife_v4.26 added (frame_interpolation), TRT/onnx engines moved to models-deprecated.txt, entrypoint yaml gains frame_interpolation and drops the tensorrt symlink.

## v1.1.10

Fix live preview: `kj_preview_override` ws events carry no `prompt_id` and were dropped by the prompt filter before reaching the preview reporter — video live previews (ModelPreviewOverrideKJ) now actually stream to ForgeHub.

## v1.1.9

Live preview: `ModelPreviewOverrideKJ` + taeltx2_3 injected in-memory into the sampler chain (auto mode — LTX-aware fps, taeltx VAE wired when needed) and preview frames stream to the job status as throttled `preview` objects (keep-latest, 1/s, inline ≤512KB else S3 offload). Both ComfyUI binary ws frames and `kj_preview_override` events are captured. Config via `job.live_preview` ({enabled, mode, target_node_id, taehv_model, preview_frames, preview_fps, max_resolution}) — default auto, `enabled: false` opts out. ForgeHub's job card shows the video while it generates; cancel mid-job works as before.

## v1.1.8

V2 media patching (ported from IVIAI, credited to Marcos Monteiro): `v2_patch.py` adds explicit `media_targets` bindings (`{"images": ["<node_id>:<widget>"]}` — uploads patch the declared loader nodes instead of the temporal-order slot mapping), `{{media:images[i]}}/{{media:video}}` placeholders inside any string widget, and an `/object_info` preflight that fails the job with a clean message when the graph references missing custom nodes or model files. The inline `%date:` expansion moved to the shared module (identical behavior). The LTX-specific unfed-loader fixpoint (chain nodes, latent forwarding) is unchanged — legacy jobs are unaffected.

## v1.1.7

handler: live execution progress — `_watch_progress` opens a ComfyUI `/ws` channel alongside each job and forwards node/step progress to `runpod.serverless.progress_update` as {pct, stage, step, of, done, total}. Job status polls now carry a real percent (graph nodes done + current node progress), so ForgeHub can show an actual progress bar instead of a shimmer.

## v1.1.6

handler: new `complete` op — proxies the ComfyUI `/qwenvl/complete` route (QwenVL-Mod), a plain system+prompt completion lane for ForgeHub Prompt Assist / `review_output`. Distinct from `chat`, which keeps the ComfyUI copilot protocol.

## v1.1.5

handler: `chat` op now forwards `graph` (workflow snapshot) to `/qwenvl/chat` — the route requires it; defaults to an empty node list so graph-less callers (ForgeHub Prompt Assist, `review_output`) work.

## v1.1.4

handler: new `chat` op — forwards Prompt Assist chat requests to the in-worker ComfyUI's `/qwenvl/chat` route (QwenVL-Mod, Heretic Forge GGUF + mmproj on the volume). Lets ForgeHub use our own VL model as the Prompt Assist backend — sees reference images, uncensored, no external LLM key.

## v1.1.3

populate: `mmproj-BF16.gguf` sat in both the manifest and the deprecated list — every cold boot GC deleted it then populate re-downloaded it. Removed from deprecated; the GC now also skips any entry still present in the manifest so the collision can't recur.

## v1.1.2

Node pack cache-bust (same stale-`dl` layer issue as mmh3 — the image shipped a pre-Heretic-Forge catalog, rejecting `GGUF: qwen35-9b-heretic-forge-Q6_K.gguf` at prompt validation). Worker boot now logs every custom_nodes commit.

## v1.1.1

Enhancer LLM swapped to our own finetune — `qwen35-9b-heretic-forge-Q6_K.gguf`, `mmproj-BF16.gguf` now fetched from `huchukato/qwen35-9b-heretic-forge-GGUF`; both old DavidAU files moved to `models-deprecated.txt` so existing volumes GC them.

## v1.1.0

Re-release of the v1.0.15 contents after the failed Hub test build: ComfyUI-HuggingFace 1.1.5 baked in — `lora_download`/`ckpt_download`/`dm_download` accept external URLs (Civitai `api/download` and Civitai model-page links with `?modelVersionId=` + optional `&token=`).

## v1.0.15

Volume ops download external URLs: the baked ComfyUI-HuggingFace node (1.1.5) accepts direct links from any host — Civitai `api/download` and Civitai model-page links (`?modelVersionId=` + optional `&token=`) included — so `lora_download`/`ckpt_download`/`dm_download` can pull gated Civitai LoRAs straight to the network volume.

## v1.0.14

Idempotent delete — `lora_delete` on an already-absent file returns `already_gone: true` instead of raising, so a stale panel list or a retry no longer surfaces a 502.

## v1.0.13

LoRA management + injection: ships the ComfyUI-HuggingFace node in custom_nodes and handler ops to manage the volume's loras dir — `lora_list`/`lora_delete` hit `/runpod-volume/models/loras` directly (no ComfyUI cold start), `lora_repo`/`lora_download` go through the node's API (HF repo browse + download onto the volume). Jobs can now also pass `loras: [{name, weight}]` — the handler injects a LoraLoader/LoraLoaderModelOnly chain after the model loaders and rewires consumers, so any workflow gains optional LoRA support without baking loader nodes into the graph.

## v1.0.12

Add the deprecated-model GC to populate (models-deprecated.txt allowlist + orphan .tmp/.tmp_hf_* partial cleanup) — the same self-healing the MMH3 worker got, on the same shared volume. The list ships empty for now; any model retired from the manifest later gets cleaned on the next cold boot instead of orphaning tens of GB.


## v1.0.10

Fast worker registration: entrypoint materialization/volume-populate moved to a background subshell — handler.py starts immediately and ComfyUI boot waits on a prep-done marker, so cold starts and the Hub test deadline no longer include image prep

## v1.0.0

LTX 2.5 serverless worker — initial commit: handler (adapted from runpod-minimax-h3: temporal image fill with palindrome mirroring for the pose-loop slots, T2V/I2V switch drive, targeted duration patch), entrypoint + volume populate, models manifest (~61GB), Dockerfile (8 node packs), three baked API workflows, Hub manifest + README


## v1.0.1

Restore Hub tests.json — required for first listing approval (health-check smoke test, no volume needed)
Remove Hub tests.json — the automatic Hub test burns releases when no test GPU is available (same reason runpod-minimax-h3 and runpod-qwen21 ship without one); the health action stays in the handler for manual smoke tests
Hub tests.json: health-check smoke test (the handler answers without touching ComfyUI or models, so the test passes on a volume-less environment)


## v1.0.2

Style param, dual prompt trace, Loop-ABCBA audio
Fix first-job failures: chain order, filename_prefix fallback, hf %20
Single QwenVL_Unified enhancer + latent upscaler selection
Replace native LTX prompt enhancer with QwenVL_Unified_PromptEnhancer


## v1.0.3

handler: passthrough follows the enhance flag in both directions


## v1.0.4

handler: Director timeline builder (stills + | segments -> timeline_data) + workflow


## v1.0.5

boot: --enable-triton-backend (safe on int8-convrot, pods run it)


## v1.0.6

drop baked workflows-api (ForgeHub sync is the only source), manifest: taeltx2_3 + normal video VAE


## v1.0.7

Image: add ComfyUI-KJNodes (LTX2AttentionTunerPatch — the Director workflow needs it) and clone ComfyUI-LTX-Director-Enhanced explicitly so the node tracks main instead of the baked base-image copy (picks up the auto-split enhancement)
Drop empty HF_TOKEN env var (warning noise; all manifest models are public)



## v1.0.8

RelayVSR x2 video upscale: new ForgeHub workflow (VHS_LoadVideo → RelayVSRConditioning/KSampler/VSRDecode → VHS_VideoCombine) + manifest entries for the x2 DiT (4.81GB) and Flash VAE
handler: core LoadVideo input key is "file" (was "video" — VHS_LoadVideo keeps "video"); workflow sync honors meta.remote_file so one json can serve several endpoints

## v1.0.9

handler: URL-encode workflow sync paths (filenames with spaces broke the whole sync)
