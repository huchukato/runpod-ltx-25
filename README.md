![LTX 2.3 | 2.5 — pose loops and AV generation](https://raw.githubusercontent.com/huchukato/runpod-ltx-25/main/media/banner.jpeg)

# LTX 2.3 | LTX 2.5 — ComfyUI Serverless Worker

[![Runpod](https://api.runpod.io/badge/huchukato/runpod-ltx-25)](https://get.runpod.io/huchukato-wrk-ltx?sid1=github)
[![Discord](https://img.shields.io/discord/1578889783093231737?style=for-the-badge&logo=discord&logoColor=white&label=Discord&color=5865F2)](https://discord.gg/kFJ26Hvazm) <a href="https://ko-fi.com/S6S21U9QDE"><img src="https://img.shields.io/badge/Support%20me%20on%20Ko--fi-FF5E5B?style=for-the-badge&logo=kofi&logoColor=white" alt="ko-fi"></a>

A production-ready [Runpod Serverless](https://docs.runpod.io/serverless/overview) worker running **LTX 2.3 and 2.5** (2.5: 22B distilled INT8 ConvRot · 2.3: 10Eros DMD merged) on ComfyUI — text/image/first-last-frame-to-video **with synchronized audio**, a **Director** keyframe timeline for multi-scene videos, Forge post-processing (RelayVSR x2 upscale + RIFE frame interpolation), wildcards and an uncensored Qwen3-VL enhancer. Built for [ForgeHub](https://github.com/huchukato/ForgeHub), but the endpoint speaks plain Runpod API.

## Deploy

1. **Storage first**: create a [network volume](https://console.runpod.io/user/storage) (≥80GB) in a datacenter with 96GB Pro GPUs — e.g. `US-NE-1`.
2. Click **Deploy** → endpoint → **Edit** → set **Max workers = 1** + attach your volume. Cold start is heavy (~60GB of models on first boot, big model loads after), so one warm worker with jobs queued beats N cold workers — Runpod's deploy default is 3, lower it. Workers auto-download the models on first boot (once). No volume = every job fails on missing models.
3. Call it via the Runpod API or ForgeHub below — workflows, wildcards, job queue and outputs included; paste your API key and it detects the endpoint by itself.

[![Download ForgeHub](https://raw.githubusercontent.com/huchukato/runpod-ltx-25/main/media/forgehub-release.jpeg)](https://github.com/huchukato/ForgeHub/releases/latest)

## Workflows included

| Workflow | Description |
| --- | --- |
| `LTX25-I2VA-T2VA.json` | Text OR image → video + audio (2-stage: base pass → 2x latent upscale → refine); the worker switches I2V/T2V automatically from the presence of `images` |
| `LTX25-FL2VA.json` | First/last frame → video + audio — a closed A→A loop when both slots carry the same still |
| `LTX25-Director.json` | **Director**: keyframe stills + per-segment prompts (or one idea auto-split by the enhancer) → multi-scene timeline with synchronized audio, any duration |
| `LTX25-RelayVSR-Upscale-x2.json` | **Video x2 upscale**: RelayVSR 1-step DiT + Flash VAE — any input clip, exact 2x, audio passthrough |

## Requirements

- **GPU**: 96GB class (`BLACKWELL_96` pool). The I2VA 2-stage loads both text encoders (Gemma-4 12B heretic INT8 + E2B BF16) plus the 22B DiT — 48GB-class cards are at the limit.
- **Network volume**: ≥80GB at `/runpod-volume`. Models auto-download from `models-manifest.txt` (~60GB). Disable with `VOLUME_AUTOPOPULATE=false`.
- **CUDA**: 13.0+ hosts.

## Model stack (auto-provisioned)

- DiT: `ltx-2.5-22b-distilled-transformer` INT8 ConvRot
- Text encoders: `gemma4-12b-uncensored-heretic` INT8 (main) + `gemma4_e2b_it_bf16` (T2V prompt generator)
- VAEs: `ltx-2.5-video-vae-conv` + `ltx-2.5-audio-vae` (synchronized audio)
- Latent upscaler: `ltx-2.5-latent-spatial-upscaler-x2` (2-stage refine)
- Post-processing: `relayvsr_x2_lightx2v` DiT + `relayvsr_flash_vae_x2` + `rife_v4.26` (ForgeEnhance)
- LoRA: `LTX_10Eros-v15` (uncensored style, strength 0.7 in the graphs)
- Enhancer LLM: Qwen3.5-9B Heretic Forge Q6_K GGUF + mmproj

## Job input

```json
{
  "input": {
    "workflow": "LTX25-FL2VA.json",
    "prompt": "A dancer spins in a neon-lit studio, camera orbiting slowly...",
    "seconds": 5,
    "images": ["<first frame>", "<last frame>"],
    "vl_preset": "LTX › NSFW FL2VA",
    "image_size": "1344x768",
    "post_processing": "upscale_rife"
  }
}
```

- `prompt` — enhancer text; `__ltx/...__` wildcards expand inside ForgeHub before the job runs. The LTX presets want ONE flowing paragraph: motion arc, one continuous camera move that returns to the starting framing, audio cues
- `images` — filled into the LoadImage slots in **temporal order** (sorted by each slot's keyframe `frame_idx`); a single still into FL2VA closes an A→A loop
- `seconds` — any whole number of seconds: drives the video length and the QwenVL preset duration variant (clamped to the preset's own durations); the Director node snaps to its 8n+1 frame grid
- `vl_preset` — `LTX › Director` / `LTX › SFW T2V` / `LTX › NSFW T2V` / I2V / FL2VA variants (the enhancer's guidance preset)
- **Director** (`LTX25-Director.json`): `images` = keyframe stills in order; `segments` = one prompt per still, `|`-separated (empty = the enhancer auto-splits `prompt` into one scene per still); `segment_seconds` = comma list or empty for an even split of `seconds`; `fps` = 24/25
- `enhance: false` — skip the QwenVL, use the prompt verbatim (passthrough)
- `image_size` — explicit `WxH` pins the PVR tier; omit for the baked default
- **RelayVSR** (`LTX25-RelayVSR-Upscale-x2.json`): `video` = input clip (required); output is exactly 2x, frames/audio pass through — no prompt needed
- `post_processing` — `passthrough` / `upscale` (RelayVSR x2) / `rife` (48→50fps interp) / `upscale_rife` — the ForgeEnhance node does both on one pass; legacy `upscale`/`rife` bools still work
- `seed`, `live_preview` — per-job seed; live preview rides the baked `LTXPreviewOverride` node (disabling bypasses it) · `"action": "health"` — status + workflow list, no generation

## Custom nodes baked in

`ComfyUI-QwenVL-Mod` · `ComfyUI-ForgePack` (ForgeEnhance, ForgeDetailer, ForgeHiRes) · `ComfyUI-TagForge` · `ComfyUI-PerfectVideoResolution` · `ComfyUI-Pixaroma` · `ComfyUI-LTX-Director-Enhanced` (LTXPreviewOverride) · `ComfyUI-HuggingFace`

## Companion stack

- 🎥 Video sibling: [huchukato/runpod-minimax-h3](https://github.com/huchukato/runpod-minimax-h3) (MiniMax H3 + Director)
- 🖼 Image sibling: [huchukato/runpod-qwen21](https://github.com/huchukato/runpod-qwen21) (Qwen Image 2.1 T2I/Edit + Pony)
