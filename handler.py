"""RunPod serverless handler for the LTX 2.5 ComfyUI stack.

Boots ComfyUI once per worker, then each job picks a workflow template by name,
patches its widgets (prompt / vl_preset / duration / size), uploads any input
media, queues the prompt, and returns the produced media as base64.

Job input:
  {
    "workflow": "LTX25-I2VA-T2VA.json",            # synced from ForgeHub at boot
    "prompt":   "...",                             # enhancer text (wildcards ok)
    "seconds":  5,                                 # 5 | 10 | 20
    "images":   ["https://... or base64"],         # optional, fills LoadImage nodes in id order
    "vl_preset": "LTX › NSFW I2V",                 # optional QwenVL preset override
    "enhance":  false,                             # optional, skips the QwenVL (passthrough)
    "image_size": "1344x768",                      # optional explicit size
    "post_processing": "upscale_rife",             # ForgeEnhance mode
    "upscale_model": "...",                        # optional ForgeEnhance override
    "bypass_nodes": ["715"],                       # optional node ids to drop
    "params": {"724:frame_rate": 30}               # generic node:widget patches
  }

The I2VA-T2VA template serves both modes: images present → QwenVL I2V path,
no images → the same QwenVL text-only with the image re-injections dropped
(T2V). The "Switch to Text to Video?" boolean carries the mode on canvas.
"""

import asyncio
import base64
import glob
import json
import os
import random
import re
import shutil
import subprocess
import threading
import time
import urllib.request
import urllib.parse
import uuid
from pathlib import Path

import runpod

import v2_patch as v2

COMFY_DIR = os.environ.get("COMFYUI_DIR", "/workspace/runpod-slim/ComfyUI")
COMFY_URL = "http://127.0.0.1:8188"
WORKFLOWS_DIR = Path(os.environ.get("WORKFLOWS_DIR", "/opt/workflows"))
JOB_TIMEOUT_S = int(os.environ.get("JOB_TIMEOUT_S", "1800"))

# Workflows boot-synced from the ForgeHub repo override the baked copies, so a
# workflow edit lands at the next cold boot without rebuilding the image.
FH_REPO = os.environ.get("FORGEHUB_REPO", "huchukato/ForgeHub")
FH_BRANCH = os.environ.get("FORGEHUB_BRANCH", "main")
FH_ENDPOINT = os.environ.get("FORGEHUB_ENDPOINT_NAME", "LTX 2.5")
WF_SYNC_DIR = Path(os.environ.get("WF_SYNC_DIR", "/tmp/forgehub-workflows"))
WF_SYNC_MANIFEST = WF_SYNC_DIR / ".manifest"

# Output delivery: base64 inline under these limits, S3 offload above them.
# RunPod's job-done callback drops results over ~20MB, so keep headroom.
INLINE_MAX = int(os.environ.get("OUTPUT_INLINE_MAX_MB", "10")) * 1024 * 1024
INLINE_BUDGET = int(os.environ.get("OUTPUT_INLINE_BUDGET_MB", "15")) * 1024 * 1024
S3_PREFIX = os.environ.get("S3_OUTPUT_PREFIX", "outputs")

# serverless-entrypoint.sh materializes ComfyUI and populates the volume in a
# background subshell so this worker registers immediately; ComfyUI boot waits
# for the prep-done marker it drops. Set COMFY_PREP_TIMEOUT_S=0 to skip the wait
# (e.g. running handler.py directly without the entrypoint).
PREP_DONE = os.environ.get("PREP_DONE", "/tmp/comfy-prep.done")
PREP_TIMEOUT_S = int(os.environ.get("COMFY_PREP_TIMEOUT_S", "900"))


def _http(path, payload=None, timeout=30):
    url = COMFY_URL + path
    try:
        if payload is None:
            return urllib.request.urlopen(url, timeout=timeout).read()
        req = urllib.request.Request(url, data=json.dumps(payload).encode(), headers={"Content-Type": "application/json"})
        return urllib.request.urlopen(req, timeout=timeout).read()
    except urllib.error.HTTPError as e:
        body = e.read().decode(errors="replace")[:2000]
        raise RuntimeError(f"ComfyUI {path} → HTTP {e.code}: {body}") from e


_BOOT_DONE = threading.Event()
_BOOT_ERR = None


def _boot_comfy():
    # Extra flags come from COMFYUI_EXTRA_ARGS (space-separated). Keep the
    # default empty: --fast/--use-sage-attention/--async-offload corrupt the
    # int8-convrot stacks (flat garbage output).
    cmd = [
        "python3", "main.py",
        "--listen", "127.0.0.1", "--port", "8188",
        "--disable-auto-launch",
        # triton kernels (kitchen) — safe on the int8-convrot stacks (NOT in the
        # corruption list, and the pods run these same models with it) — the
        # sage/fast/async-offload flags stay out, those corrupt the quantized
        # weights into flat garbage.
        "--enable-triton-backend",
    ] + os.environ.get("COMFYUI_EXTRA_ARGS", "").split()
    comfy_log = open("/workspace/comfy.log", "ab", buffering=0)
    proc = subprocess.Popen(cmd, cwd=COMFY_DIR, stdout=comfy_log, stderr=subprocess.STDOUT)
    deadline = time.time() + 600
    while time.time() < deadline:
        if proc.poll() is not None:
            raise RuntimeError("ComfyUI exited during boot")
        try:
            _http("/system_stats", timeout=5)
            return proc
        except Exception:
            time.sleep(2)
    raise RuntimeError("ComfyUI did not become ready in 600s")


def _sync_workflows():
    try:
        req = urllib.request.Request(
            f"https://api.github.com/repos/{FH_REPO}/git/trees/{FH_BRANCH}?recursive=1",
            headers={"Accept": "application/vnd.github+json", "User-Agent": "forgehub-worker"})
        tree = json.loads(urllib.request.urlopen(req, timeout=60).read())
        raw = lambda p: f"https://raw.githubusercontent.com/{FH_REPO}/{FH_BRANCH}/{urllib.parse.quote(p, safe='/')}"
        wanted = []
        for entry in sorted(tree.get("tree", []), key=lambda e: e["path"]):
            mp = entry["path"]
            if not (mp.startswith("workflows/") and mp.endswith(".meta.json")):
                continue
            meta = json.loads(urllib.request.urlopen(raw(mp), timeout=60).read())
            if meta.get("endpoint_name") == FH_ENDPOINT:
                rf = str(meta.get("remote_file") or "").strip()
                wanted.append(mp.rsplit("/", 1)[0] + "/" + rf if rf.endswith(".json")
                              else mp[:-len(".meta.json")] + ".json")
        WF_SYNC_DIR.mkdir(parents=True, exist_ok=True)
        names = set()
        for wp in wanted:
            name = Path(wp).name
            tmp = WF_SYNC_DIR / f"{name}.tmp"
            tmp.write_bytes(urllib.request.urlopen(raw(wp), timeout=120).read())
            os.replace(tmp, WF_SYNC_DIR / name)
            names.add(name)
        if WF_SYNC_MANIFEST.is_file():
            for stale in set(WF_SYNC_MANIFEST.read_text().split()) - names:
                (WF_SYNC_DIR / stale).unlink(missing_ok=True)
        WF_SYNC_MANIFEST.write_text("\n".join(sorted(names)) + "\n")
        print(f"[handler] workflow sync: {sorted(names)}", flush=True)
    except Exception as exc:
        print(f"[handler] workflow sync failed: {exc}", flush=True)


def _wait_prep():
    deadline = time.time() + PREP_TIMEOUT_S
    while not os.path.exists(PREP_DONE) and time.time() < deadline:
        time.sleep(2)


def _boot_in_bg():
    # ComfyUI boots on a daemon thread so the runpod handler is live (and the
    # `health` action answers) even while ComfyUI is still starting — or on
    # machines where it can't start at all (e.g. Hub test pods without the
    # network volume). Real jobs wait on _BOOT_DONE via _ensure_comfy().
    global _BOOT_ERR
    try:
        _sync_workflows()
        _wait_prep()
        _boot_comfy()
    except Exception as exc:
        _BOOT_ERR = exc
        print(f"[handler] ComfyUI boot failed: {exc}", flush=True)
    finally:
        _BOOT_DONE.set()


async def _ensure_comfy():
    await asyncio.to_thread(_BOOT_DONE.wait)
    if _BOOT_ERR is not None:
        raise RuntimeError(f"ComfyUI failed to boot: {_BOOT_ERR} (see /workspace/comfy.log)")


def _media_bytes(value):
    if isinstance(value, str) and value.startswith("http"):
        return urllib.request.urlopen(value, timeout=120).read()
    return base64.b64decode(value)


def _upload(filename, data):
    boundary = uuid.uuid4().hex
    body = (
        f"--{boundary}\r\nContent-Disposition: form-data; name=\"image\"; filename=\"{filename}\"\r\n"
        f"Content-Type: application/octet-stream\r\n\r\n"
    ).encode() + data + f"\r\n--{boundary}--\r\n".encode()
    req = urllib.request.Request(
        COMFY_URL + "/upload/image", data=body,
        headers={"Content-Type": f"multipart/form-data; boundary={boundary}"})
    resp = json.loads(urllib.request.urlopen(req, timeout=300).read())
    return resp.get("name", filename)


def _load_workflow(name):
    """Workflow templates must be saved in ComfyUI *API format* (Export API),
    where every node is keyed by id and inputs carry widget names — the UI
    format's positional widgets_values can't be patched reliably."""
    dirs = [d for d in ([WF_SYNC_DIR, WORKFLOWS_DIR] if WF_SYNC_MANIFEST.is_file() else [WORKFLOWS_DIR]) if d.is_dir()]
    for base in dirs:
        path = base / name
        if not path.is_file():
            path = base / f"{name}.json"
        if path.is_file():
            break
    else:
        raise RuntimeError(f"workflow template not found: {name} (available: {sorted(p.name for d in dirs for p in d.glob('*.json'))})")
    wf = json.loads(path.read_text())
    if "nodes" in wf:
        raise RuntimeError(f"{name} is a UI-format graph; re-export it with 'Export API' so widgets are named")
    return wf


def _job_style_text(job):
    style_raw = str(job.get("style") or "").strip()
    return re.sub(r"^\[[^\]]*\]\s*-\s*", "", style_raw) if style_raw and style_raw != "None" else ""


def _patch(prompt, job):
    base = re.sub(r"[^\w.-]+", "-", str(job.get("job_name") or f"job_{uuid.uuid4().hex[:8]}")).strip("-")
    # I2VA-T2VA: the "Switch to Text to Video?" boolean chain bypasses the two
    # LTXVImgToVideoInplace re-injections. With images the graph runs as baked
    # (I2V); without, the image chain (loader → ImageInfo → resize → preprocess
    # → both re-injections) is dead weight with required inputs ComfyUI would
    # reject — drop it and rewire each re-injection's consumers to its latent
    # source, so T2V runs the QwenVL text-only on clean latents.
    bypass_srcs = set()
    for node in prompt.values():
        if node.get("class_type") == "LTXVImgToVideoInplace":
            bp = node.get("inputs", {}).get("bypass")
            if isinstance(bp, list) and bp:
                bypass_srcs.add(str(bp[0]))
    job_images = job.get("images") or []
    has_images = bool(job_images)
    if has_images:
        images = [_upload(f"{base}_{i}.png", _media_bytes(v)) for i, v in enumerate(job_images)]
    elif bypass_srcs:
        images = []
    else:
        images = []
    video_name = None
    if job.get("video"):
        video_name = _upload(f"{base}.mp4", _media_bytes(job["video"]))
    # V2: explicit media_targets bind uploads to exact nodes; without them the
    # temporal-order slot mapping below stays the default (legacy jobs).
    bound_kinds = v2.apply_media_targets(prompt, job.get("media_targets"), images, video_name, None)

    for nid, node in prompt.items():
        if nid not in bypass_srcs or node.get("class_type") != "PrimitiveBoolean":
            continue
        inp = node.setdefault("inputs", {})
        if isinstance(inp.get("value"), bool):
            inp["value"] = not has_images

    # Fill the loaders in TEMPORAL order: each PixaromaLoadImageMini chains
    # resize → LTXVPreprocess → LTXVAddGuide, and the guide's frame_idx is the
    # slot's position in the video (−1 sorts last). With exactly one image per
    # slot it fills 1:1; with the pose-loop shape (n slots, (n+1)/2 stills) it
    # mirrors the sequence — A,B,C into 5 slots → A,B,C,B,A; anything else
    # cycles, which also turns a single still into a closed A→A loop.
    def _slot_order():
        by_id = {str(k): v for k, v in prompt.items()}

        def _follow(src_id, want):
            for nid, n in by_id.items():
                if n.get("class_type") != want:
                    continue
                for v in n.get("inputs", {}).values():
                    if isinstance(v, list) and v and str(v[0]) == src_id:
                        return nid
            return None

        def _frame_idx(loader_id):
            nid = _follow(loader_id, "ResizeImageMaskNode") or _follow(loader_id, "LTXVPreprocess")
            if nid is None:
                return float("inf")
            nid = _follow(nid, "LTXVPreprocess") or nid
            nid = _follow(nid, "LTXVAddGuide")
            if nid is None:
                return float("inf")
            idx = by_id[nid].get("inputs", {}).get("frame_idx")
            return idx if isinstance(idx, int) and idx >= 0 else float("inf")

        return sorted((nid for nid, n in by_id.items() if "LoadImage" in n.get("class_type", "")), key=_frame_idx)

    slots = _slot_order()
    mapping = {}
    if len(images) == len(slots):
        mapping = dict(zip(slots, images))
    elif len(slots) == 2 * len(images) - 1 and len(images) > 1:
        seq = [images[i] if i < len(images) else images[2 * len(images) - 2 - i] for i in range(len(slots))]
        mapping = dict(zip(slots, seq))
    elif images:
        mapping = {lid: images[i % len(images)] for i, lid in enumerate(slots)}

    user_prompt = "\n".join(x for x in (_job_style_text(job), str(job.get("prompt") or "")) if x.strip()) or None
    for nid, node in prompt.items():
        ct = node.get("class_type", "")
        inp = node.get("inputs", {})

        if "LoadImage" in ct and "images" not in bound_kinds and nid in mapping:
            inp["image"] = mapping[nid]
            if "LoadImageMiniState" in inp:
                inp["LoadImageMiniState"] = mapping[nid]
            if "LoadImagePixState" in inp:
                try:
                    state = json.loads(inp["LoadImagePixState"])
                    state["orig_name"] = mapping[nid]
                    inp["LoadImagePixState"] = json.dumps(state)
                except Exception:
                    inp.pop("LoadImagePixState", None)
        elif "LoadVideo" in ct and video_name and "video" not in bound_kinds:
            # core LoadVideo takes "file"; VHS_LoadVideo takes "video"
            inp["file" if ct == "LoadVideo" else "video"] = video_name
        if user_prompt is not None and "prompt" in inp and not isinstance(inp["prompt"], list):
            inp["prompt"] = user_prompt
        if user_prompt is not None and "prompt_text" in inp and not isinstance(inp["prompt_text"], list):
            inp["prompt_text"] = user_prompt
        if user_prompt is not None and ct == "StringConcatenate" and "string_a" in inp and not isinstance(inp["string_a"], list):
            inp["string_a"] = user_prompt
        if job.get("vl_preset"):
            for wkey in ("preset_prompt", "enhancement_style"):
                if wkey in inp:
                    inp[wkey] = job["vl_preset"]
        if job.get("camera_tag") and "camera_tag" in inp:
            inp["camera_tag"] = job["camera_tag"]
        if "passthrough" in inp:
            inp["passthrough"] = job.get("enhance") is False
        if job.get("seconds"):
            sec = int(job["seconds"])
            if "duration" in inp and not isinstance(inp["duration"], list):
                inp["duration"] = f"{sec}s"
    if job.get("seconds"):
        # Video length: the duration primitive only. Old graphs carry a
        # PrimitiveInt (value ≤ 20 — fps 25 and the 352+ px dims stay clear of
        # the range); Forge graphs carry a PrimitiveFloat whose value is a link
        # to the QwenVL duration output — an explicit job seconds wins over it.
        sec = int(job["seconds"])
        for node in prompt.values():
            ct = node.get("class_type")
            v = node.get("inputs", {}).get("value")
            if ct == "PrimitiveFloat" and v is not None:
                node["inputs"]["value"] = float(sec)
            elif ct == "PrimitiveInt" and isinstance(v, int) and 0 < v <= 20:
                node["inputs"]["value"] = sec
    # Loaders left on their template value (fewer uploads than loaders, or a
    # T2V job on the I2V graph) would fail validation — drop them, then
    # iterate to a fixpoint: unlink references to the dead; image-chain nodes
    # (resize / preprocess / img-to-video) keep widget inputs so they never
    # reach zero-input and are declared dead once their image link is gone.
    # A dropped LTXVImgToVideoInplace forwards its own latent input to its
    # consumers — its bypass boolean survives as a harmless orphan.
    uploaded = set(images)
    CHAIN_NODES = ("ResizeImageMaskNode", "LTXVPreprocess", "LTXVImgToVideoInplace")
    while True:
        dead = [nid for nid, n in prompt.items()
                if ("LoadImage" in n.get("class_type", "")
                    and n.get("inputs", {}).get("image") not in uploaded)
                or ("LoadVideo" in n.get("class_type", "")
                    and n.get("inputs", {}).get("file" if n.get("class_type") == "LoadVideo" else "video") != video_name)
                or (n.get("class_type") in CHAIN_NODES
                    and not any(k in ("image", "input") for k in n.get("inputs", {})))
                or not n.get("inputs")]
        if not dead:
            break
        for nid in dead:
            n = prompt.pop(nid)
            src = n.get("inputs", {}).get("latent")
            for o in prompt.values():
                for k in [k for k, v in o.get("inputs", {}).items()
                          if isinstance(v, list) and v and v[0] == nid]:
                    if n.get("class_type") == "LTXVImgToVideoInplace" and isinstance(src, list):
                        o["inputs"][k] = src
                    elif k == "filename_prefix":
                        # A required widget fed by a dropped chain node (e.g.
                        # PixaromaImageInfo) — fall back to the job name.
                        o["inputs"][k] = base
                    else:
                        del o["inputs"][k]
    # The temporal latent upscaler doubles the frame rate, not the pixels —
    # it needs the 50fps saver kept even when no RIFE runs downstream.
    temporal_upscale = "temporal" in str(job.get("latent_upscaler") or "")
    # Post-processing: Forge workflows run the decoded frames through one
    # ForgeEnhance node (upscale → RIFE) feeding the PixaromaSaveVideo savers —
    # the fps-multiplied saver only makes sense while RIFE runs.
    fe_id, fe = next(((k, n) for k, n in prompt.items()
                      if n.get("class_type") == "ForgeEnhance"), (None, None))
    if fe is not None:
        pp = job.get("post_processing")
        if pp is not None:
            pp = str(pp).rsplit(" - ", 1)[-1].strip()
            mode = {"passthrough": "Passthrough", "upscale": "Upscale",
                    "rife": "RIFE", "upscale_rife": "Upscale + RIFE"}.get(pp, "Upscale + RIFE")
        else:
            up, rf = bool(job.get("upscale", True)), bool(job.get("rife", True))
            mode = ("Upscale + RIFE" if up and rf else
                    "Upscale" if up else "RIFE" if rf else "Passthrough")
        fe["inputs"]["mode"] = mode
        rf = "RIFE" in mode
        if job.get("upscale_model"):
            fe["inputs"]["upscale_model"] = job["upscale_model"]
        # A saver's fps is either a literal (25/50) or a link to the Director's
        # frame_rate — resolve links to the source's int frame_rate so both
        # forms prune the same way.
        def _saver_fps(n):
            f = n.get("inputs", {}).get("fps")
            if isinstance(f, int):
                return f
            if isinstance(f, list) and f:
                src_fps = prompt.get(str(f[0]), {}).get("inputs", {}).get("frame_rate")
                return src_fps if isinstance(src_fps, int) else None
            return None
        savers = [(nid, _saver_fps(n)) for nid, n in prompt.items()
                  if n.get("class_type") == "PixaromaSaveVideo"
                  and isinstance((s := n.get("inputs", {}).get("video_frames")), list)
                  and s and s[0] == fe_id]
        fps_vals = [f for _, f in savers if f is not None]
        if fps_vals:
            keep_fps = max(fps_vals) if (rf or temporal_upscale) else min(fps_vals)
            for nid, f in savers:
                if f is not None and f != keep_fps:
                    prompt.pop(nid)
    # Stage-2 latent upscaler: "spatial" (detail) or "temporal" (motion
    # coherence) — accepts the short name or the full model filename.
    latent_loader = next((n for n in prompt.values()
                          if n.get("class_type") == "LatentUpscaleModelLoader"), None)
    if latent_loader is not None and job.get("latent_upscaler"):
        v = str(job["latent_upscaler"])
        latent_loader["inputs"]["model_name"] = (
            v if v.endswith(".safetensors")
            else f"ltx-2.5-latent-{v}-upscaler-x2-bf16-1.0.safetensors")
        if temporal_upscale:
            # Temporal x2 keeps the spatial size — skip the /2 halving that
            # feeds the base latent for the spatial path.
            for node in prompt.values():
                if (node.get("class_type") == "ComfyMathExpression"
                        and node.get("inputs", {}).get("expression") == "a/2"):
                    node["inputs"]["expression"] = "a"
    # Output size: "1344x768" rewrites the PVR tier — explicit size beats the
    # tier labels (_parse_resolution falls through to _parse_size for a "WxH"
    # value) and use_image_aspect goes off: a picked size is literal. "auto"
    # keeps the baked tier (the PVR has no image input by design, so the aspect
    # always comes from its own widgets).
    m = re.match(r"(\d+)\s*x\s*(\d+)", str(job.get("image_size") or job.get("video_size") or ""))
    if m:
        w, h = int(m.group(1)), int(m.group(2))
        for node in prompt.values():
            if node.get("class_type") == "ComfyUI-PerfectVideoResolution":
                inp = node.setdefault("inputs", {})
                inp["resolution"] = f"{w}x{h}"
                inp["use_image_aspect"] = False
    # Per-job seed: baked seeds would repeat identical results across jobs.
    # An explicit job["seed"] pins every seed consumer to the same value.
    job_seed = job.get("seed")
    if job_seed is None:
        job_seed = random.randrange(0, 2**32)
    for node in prompt.values():
        inp = node.get("inputs", {})
        node_seed = job_seed % (2**32)
        if node.get("class_type") == "PixaromaSeed":
            inp["seed"] = node_seed
            try:
                state = json.loads(inp.get("SeedState") or "{}")
            except Exception:
                state = {}
            state["runSeed"] = node_seed
            inp["SeedState"] = json.dumps(state)
            continue
        for skey in ("seed", "noise_seed"):
            if isinstance(inp.get(skey), int) and not isinstance(inp.get(skey), bool):
                inp[skey] = node_seed
    # bypass_nodes (meta bypass_groups → enable_<group>=off): drop the nodes and
    # rewire each consumer to the bypassed node's same-index link input —
    # ForgeEnhance/pass-through nodes keep the chain connected when toggled off.
    removed = {str(nid): prompt.pop(str(nid))
               for nid in (job.get("bypass_nodes") or []) if str(nid) in prompt}
    if removed:
        def _src(ref, depth=0):
            node = removed.get(str(ref[0]))
            if node is None or depth > 8:
                return ref
            links = [v for v in node.get("inputs", {}).values() if isinstance(v, list)]
            if not links:
                return ref
            idx = ref[1] if len(ref) > 1 and isinstance(ref[1], int) else 0
            return _src(links[min(idx, len(links) - 1)], depth + 1)
        for node in prompt.values():
            for k, ref in node.get("inputs", {}).items():
                if isinstance(ref, list) and ref and str(ref[0]) in removed:
                    node["inputs"][k] = _src(ref)
    # %date:fmt% tokens are resolved by the ComfyUI frontend only for widget
    # values — an API-format prompt reaches the nodes literally (the saver then
    # writes the raw token into the filename and /view 404s). Expand here with
    # the same field codes as Pixaroma's _expand_date_tokens.
    v2.replace_media_placeholders(prompt, images, video_name, None)
    return v2.expand_date_tokens(prompt)



def _build_director_timeline(prompt, job):
    """ForgeHub mode for the LTX 2.5 Director: stills + per-segment prompts in,
    timeline_data JSON out. Segments text is |-separated (one prompt per still,
    same format the Director's own relay uses); seconds is a comma list or empty
    to distribute the total evenly."""
    director = next((n for n in prompt.values()
                     if n.get("class_type") == "LTXDirector"), None)
    if director is None:
        return prompt
    images = job.get("images") or []
    if not images:
        return prompt
    base = re.sub(r"[^\w.-]+", "-", str(job.get("job_name") or f"job_{uuid.uuid4().hex[:8]}")).strip("-")
    names = [_upload(f"{base}_seg{i}.png", _media_bytes(v)) for i, v in enumerate(images)]
    fps = int(job.get("fps") or director.get("inputs", {}).get("frame_rate") or 25)
    texts = [p.strip() for p in str(job.get("segments") or "").split("|") if p.strip()]
    seconds_raw = str(job.get("segment_seconds") or "").strip()
    if seconds_raw:
        secs = [float(s) for s in seconds_raw.split(",") if s.strip()]
    else:
        total = float(job.get("seconds") or 0)
        secs = [total / max(1, len(names))] * len(names) if total else [5.0] * len(names)
    while len(secs) < len(names):
        secs.append(secs[-1])
    segments, start = [], 0
    for i, (name, sec) in enumerate(zip(names, secs)):
        length = max(1, round(float(sec) * fps))
        segments.append({
            "id": f"fh{i}{uuid.uuid4().hex[:6]}",
            "start": start, "length": length,
            "prompt": texts[i] if i < len(texts) else "",
            "type": "image", "imageFile": name,
            "imageB64": f"/api/view?filename={name}&type=input",
            "isEndFrame": False,
        })
        start += length
    td = {
        "mainTrackEnabled": True, "audioTrackEnabled": True, "motionTrackEnabled": True,
        "propHeight": 90, "globalPropHeight": 299, "showFilenames": False,
        "overrideAudio": False, "inpaint_audio": True,
        "global_prompt": str(job.get("prompt") or ""),
        "retake_global_prompt": "", "retakeMode": False, "retakeStart": 0,
        "retakeLength": 48, "retakePrompt": "", "retakeStrength": 1, "retakeVideo": None,
        "normalStartFrame": 0, "normalDurationFrames": start,
        "segments": segments, "motionSegments": [], "audioSegments": [],
    }
    inp = director.setdefault("inputs", {})
    inp["timeline_data"] = json.dumps(td)
    inp["segment_lengths"] = ",".join(str(s["length"]) for s in segments)
    inp["duration_frames"] = start
    inp["frame_rate"] = fps
    # The canvas widgets mirror the timeline — keep them in sync so validation
    # and the 25fps saver link see the built duration.
    secs_total = round(start / fps)
    for k, v in (("end_frame", start), ("end_second", secs_total),
                 ("duration_seconds", secs_total)):
        if k in inp and not isinstance(inp[k], list):
            inp[k] = v
    if "guide_strength" in inp and not isinstance(inp["guide_strength"], list):
        inp["guide_strength"] = ",".join(["1.00"] * len(segments))
    if job.get("enhance") is not None:
        ev = job["enhance"]
        inp["enhance"] = ev if isinstance(ev, bool) else str(ev).strip().lower() not in ("off", "false", "0", "no", "")
    if job.get("vl_preset"):
        inp["enhancer_preset"] = job["vl_preset"]
    print(f"[handler] director timeline: {len(segments)} segments, {start} frames", flush=True)
    return prompt

def _apply_node_params(prompt, params):
    """Apply generic {node_id:widget} patches, after the built-in passes."""
    for key, value in (params or {}).items():
        node_id, _, widget = key.rpartition(":")
        node = prompt.get(node_id)
        if isinstance(node, dict) and widget:
            node.setdefault("inputs", {})[widget] = value
    return prompt


def _interrupt_prompt(prompt_id):
    """Best-effort ComfyUI abort for a cancelled job: dequeue if pending,
    interrupt if mid-flight."""
    for path, payload in (("/queue", {"delete": [prompt_id]}), ("/interrupt", {})):
        try:
            _http(path, payload, timeout=5)
        except Exception as exc:
            print(f"[handler] {path} failed during cancel: {exc}", flush=True)



async def _watch_progress(job, client_id, prompt, ctx, reporter=None):
    """ComfyUI ws → RunPod progress updates: per-node step % folded into
    graph-wide progress (executed nodes / total nodes), forwarded to the job
    status as {pct, stage, step, of, done, total}. Binary ws frames and
    kj_preview_override events feed the live-preview reporter when present.
    Dies quietly if the ws can't connect — execution itself is unaffected."""
    import aiohttp
    ws_url = COMFY_URL.replace("http", "ws", 1) + f"/ws?clientId={client_id}"
    total = len(prompt)
    node_class = {nid: n.get("class_type", "") for nid, n in prompt.items()}
    done, stage, step, of, last = 0, "", 0, 0, 0.0
    try:
        async with aiohttp.ClientSession() as sess:
            async with sess.ws_connect(ws_url, heartbeat=30) as ws:
                async for msg in ws:
                    if msg.type == aiohttp.WSMsgType.BINARY:
                        if reporter is not None:
                            parsed = v2.parse_comfy_binary_preview(msg.data)
                            if parsed is not None:
                                data, mime, media = parsed
                                reporter.submit(data, mime_type=mime, media_type=media,
                                                meta={"stage": stage or "sampling",
                                                      "step": step or None, "of": of or None,
                                                      "message": "Preview"})
                        continue
                    if msg.type != aiohttp.WSMsgType.TEXT:
                        continue
                    try:
                        ev = json.loads(msg.data)
                    except ValueError:
                        continue
                    data = ev.get("data") or {}
                    et = ev.get("type")
                    if et not in ("kj_preview_override", "ltx_preview") and data.get("prompt_id") != ctx.get("prompt_id"):
                        continue
                    if et == "executing":
                        stage = node_class.get(data.get("node"), "")
                    elif et == "executed":
                        done += 1
                    elif et == "execution_cached":
                        done += len(data.get("nodes") or [])
                    elif et == "progress":
                        step, of = data.get("value") or 0, data.get("max") or 0
                    elif et == "kj_preview_override" and reporter is not None:
                        if data.get("step") == 0 and reporter.seq > 0:
                            continue
                        b64_data = (data.get("image") or data.get("b64")
                                    or data.get("video_b64") or data.get("image_b64") or data.get("data"))
                        raw = None
                        if isinstance(b64_data, str) and b64_data:
                            try:
                                raw = base64.b64decode(b64_data)
                            except Exception:
                                raw = None
                        elif data.get("filename"):
                            params = urllib.parse.urlencode({
                                "filename": data["filename"], "subfolder": data.get("subfolder", ""),
                                "type": data.get("type", "temp")})
                            try:
                                raw = await asyncio.to_thread(_http, f"/api/view?{params}", None, 30)
                            except Exception:
                                raw = None
                        if raw:
                            mime, media = v2.detect_media_mime(raw, data.get("mime") or data.get("mime_type"))
                            meta = {"stage": "sampling", "node_type": stage or None,
                                    "step": data.get("step"), "of": data.get("total"),
                                    "message": "Preview"}
                            if data.get("step") is not None and data.get("total"):
                                meta["pct"] = min(100, max(0, round(int(data["step"]) / max(1, int(data["total"])) * 100)))
                            reporter.submit(raw, mime_type=mime, media_type=media, meta=meta)
                        continue
                    elif et == "ltx_preview" and reporter is not None:
                        # LTXPreviewOverride (LTX-Director-Enhanced) sends a
                        # filmstrip of jpeg frames covering the clip so far —
                        # the last frame is the freshest state.
                        frames = data.get("frames") or []
                        raw = None
                        if frames:
                            try:
                                raw = base64.b64decode(frames[-1])
                            except Exception:
                                raw = None
                        if raw:
                            meta = {"stage": "sampling", "node_type": "LTXPreviewOverride",
                                    "step": data.get("step"), "of": data.get("total_steps"),
                                    "message": "Preview"}
                            if data.get("step") is not None and data.get("total_steps"):
                                meta["pct"] = min(100, max(0, round(int(data["step"]) / max(1, int(data["total_steps"])) * 100)))
                            reporter.submit(raw, mime_type="image/jpeg", media_type="image", meta=meta)
                        continue
                    else:
                        continue
                    now = time.time()
                    if now - last < 0.5:
                        continue
                    last = now
                    frac = step / of if of else 0
                    runpod.serverless.progress_update(job, {
                        "pct": round(min((done + frac) / total * 100, 99.9), 1),
                        "stage": stage, "step": step, "of": of,
                        "done": done, "total": total})
    except asyncio.CancelledError:
        raise
    except Exception as exc:
        print(f"[handler] progress watcher ended: {exc}", flush=True)


async def _queue_and_wait(prompt, job):
    # Async + awaited sleeps: the runpod SDK stops a job by cancelling its
    # task, so the CancelledError can only be delivered at an await — a sync
    # handler would freeze the event loop and never see the stop signal.
    client_id = uuid.uuid4().hex
    ctx = {"prompt_id": None}
    reporter = v2.PreviewReporter(
        lambda payload, force=False: runpod.serverless.progress_update(job, payload),
        lambda filename, data: _emit_file(filename, data, job, [0]))
    watcher = asyncio.ensure_future(_watch_progress(job, client_id, prompt, ctx, reporter))
    resp = json.loads(await asyncio.to_thread(
        _http, "/prompt", {"prompt": prompt, "client_id": client_id}, 60))
    ctx["prompt_id"] = prompt_id = resp["prompt_id"]
    deadline = time.time() + JOB_TIMEOUT_S
    try:
        while time.time() < deadline:
            hist = json.loads(await asyncio.to_thread(_http, f"/history/{prompt_id}", None, 30))
            entry = hist.get(prompt_id)
            if entry and entry.get("status", {}).get("status_str") == "error":
                msgs = [str(m) for m in entry.get("status", {}).get("messages", [])]
                raise RuntimeError(f"ComfyUI job failed: {' | '.join(msgs)[:800]}")
            if entry and entry.get("status", {}).get("completed"):
                return entry
            await asyncio.sleep(3)
    except asyncio.CancelledError:
        # Even if this await gets cancelled again, the orphan thread still
        # completes and ComfyUI gets interrupted.
        await asyncio.to_thread(_interrupt_prompt, prompt_id)
        raise
    finally:
        watcher.cancel()
    raise TimeoutError(f"prompt {prompt_id} exceeded {JOB_TIMEOUT_S}s")


def _s3_cfg(job):
    cfg = job.get("s3Config") or (job.get("input") or {}).get("s3Config")
    if isinstance(cfg, dict) and cfg.get("endpointUrl") and cfg.get("accessId"):
        return cfg
    return None


def _s3_client(cfg):
    import boto3
    from botocore.config import Config
    host = urllib.parse.urlparse(cfg["endpointUrl"]).netloc
    region = cfg.get("region") or host.split(".", 1)[0].removeprefix("s3api-") or "us-east-1"
    return boto3.client(
        "s3",
        endpoint_url=cfg["endpointUrl"],
        aws_access_key_id=cfg["accessId"],
        aws_secret_access_key=cfg["accessSecret"],
        region_name=region,
        config=Config(s3={"addressing_style": "path"}),
    )


def _emit_file(filename, data, job, inline_used):
    """Small outputs inline as b64; large ones upload to the job's s3Config
    storage (e.g. the RunPod network volume S3 API) and return a presigned URL."""
    oversized = len(data) > INLINE_MAX or inline_used[0] + len(data) > INLINE_BUDGET
    s3c = _s3_cfg(job)
    if oversized and s3c:
        try:
            key = f"{S3_PREFIX}/{job.get('id', 'job')}/{filename}"
            client = _s3_client(s3c)
            client.put_object(Bucket=s3c["bucketName"], Key=key, Body=data)
            url = client.generate_presigned_url(
                "get_object",
                Params={"Bucket": s3c["bucketName"], "Key": key},
                ExpiresIn=int(os.environ.get("S3_URL_TTL_S", "3600")),
            )
            print(f"[handler] {filename} -> s3://{s3c['bucketName']}/{key} ({len(data)/1e6:.1f}MB)", flush=True)
            return {"filename": filename, "url": url}
        except Exception as e:
            print(f"[handler] s3 upload failed for {filename}: {e} — falling back to inline", flush=True)
    elif oversized:
        print(f"[handler] {filename}: {len(data)/1e6:.1f}MB over inline limit, no s3Config — result may be dropped by RunPod", flush=True)
    inline_used[0] += len(data)
    return {"filename": filename, "b64": base64.b64encode(data).decode()}


def _prune_volume_outputs(max_age_s=86400):
    """Drop stale volume output dirs — ForgeHub downloads right after the job."""
    root = Path("/runpod-volume") / S3_PREFIX
    cutoff = time.time() - max_age_s
    try:
        for d in root.iterdir():
            if d.is_dir() and d.stat().st_mtime < cutoff:
                shutil.rmtree(d, ignore_errors=True)
    except Exception:
        pass


def _collect_new_files(since_ts, job, inline_used):
    """Fallback: anything written under ComfyUI's output dir since the job ran."""
    out_dir = Path(COMFY_DIR) / "output"
    try:
        files = sorted(p for p in out_dir.rglob("*") if p.is_file() and p.stat().st_mtime >= since_ts)
    except Exception:
        return []
    out = []
    for p in files:
        if p.suffix.lower() not in (".png", ".jpg", ".jpeg", ".webp", ".mp4", ".webm", ".gif", ".wav", ".mp3", ".flac"):
            continue
        out.append(_emit_file(p.name, p.read_bytes(), job, inline_used))
    return out


def _collect_outputs(history_entry, prompt, job, inline_used):
    out, texts = [], {}
    for node_id, node_out in (history_entry.get("outputs") or {}).items():
        print(f"[handler] output node {node_id}: keys={list(node_out.keys())}", flush=True)
        for key in ("images", "gifs", "videos"):
            for item in node_out.get(key, []) or []:
                params = urllib.parse.urlencode({
                    "filename": item["filename"],
                    "subfolder": item.get("subfolder", ""),
                    "type": item.get("type", "output"),
                })
                data = _http(f"/api/view?{params}", timeout=300)
                out.append(_emit_file(item["filename"], data, job, inline_used))
        src = (prompt or {}).get(node_id, {}).get("inputs", {}).get("source")
        if not isinstance(src, list):  # only ShowText-style nodes carry live text
            continue
        for t in node_out.get("text", []) or []:  # ShowText nodes → prompt trace
            src_ct = (prompt or {}).get(str(src[0]), {}).get("class_type", "")
            label = ((prompt or {}).get(node_id, {}).get("_meta", {}).get("title")
                     or ("Wildcards expanded" if "Wildcard" in src_ct else "Qwen Forge Prompt"))
            texts[label] = t if isinstance(t, str) else str(t)
    return out, texts


# ── LoRA management ops (bypass the ComfyUI queue) ────────────────────────────
LORAS_DIR = "/runpod-volume/models/loras"


def _lora_list():
    out = []
    if os.path.isdir(LORAS_DIR):
        for name in sorted(os.listdir(LORAS_DIR)):
            p = os.path.join(LORAS_DIR, name)
            if os.path.isfile(p):
                st = os.stat(p)
                out.append({"name": name, "size": st.st_size, "mtime": int(st.st_mtime)})
    return out


def _lora_delete(inputs):
    name = os.path.basename(str(inputs.get("name") or ""))
    target = os.path.join(LORAS_DIR, name)
    if not name:
        raise RuntimeError("missing lora name")
    if not os.path.isfile(target):
        return {"deleted": name, "already_gone": True}
    os.remove(target)
    return {"deleted": name}


def _lora_repo(inputs):
    res = json.loads(_http("/api/huggingface/repo_tree", {
        "repo_id": inputs.get("repo") or "huchukato/garage",
        "path": inputs.get("path") or "loras",
        "revision": inputs.get("revision") or "main",
    }, timeout=60))
    return res


def _lora_download(inputs):
    url = (inputs.get("url") or "").strip()
    if not url:
        raise RuntimeError("lora_download: missing 'url'")
    payload = {"model_url_or_id": url, "model_type": "lora",
               "save_root": LORAS_DIR, "num_connections": 8}
    if inputs.get("filename"):
        payload["custom_filename"] = inputs["filename"]
    res = json.loads(_http("/api/huggingface/download", payload, timeout=60))
    dl_id = res.get("download_id")
    if not dl_id:
        raise RuntimeError(f"download rejected: {res}")
    deadline = time.time() + float(inputs.get("timeout", 480))
    while time.time() < deadline:
        time.sleep(3)
        st = json.loads(_http("/api/huggingface/status", timeout=30))
        for it in st.get("history", []):
            if it.get("id") != dl_id:
                continue
            if it.get("status") == "completed":
                return {"status": "completed", "id": dl_id}
            raise RuntimeError(f"download {it.get('status')}: {it.get('error')}")
    raise RuntimeError("download timed out")


# ── LoRA chain injection ──────────────────────────────────────────────────────
# inputs.loras = [{name, weight}] → insert a LoraLoader (or LoraLoaderModelOnly
# when no CLIP chain exists) right after the model/clip loaders, rewiring the
# consumers. No lora → prompt returned untouched.

_LORA_CT = ("LoraLoader", "LoraLoaderModelOnly", "LoraLoaderOnly")
_MODEL_ROOTS = {
    "CheckpointLoaderSimple", "CheckpointLoader", "unCLIPCheckpointLoader",
    "UNETLoader", "UNETLoaderGGUF", "UnetLoaderGGUF", "UNETLoaderGGUFAdvanced",
    "DiffusionModelLoader", "UNETLoaderQwenImage",
}
_CLIP_ROOTS = {
    "CLIPLoader", "CLIPLoaderGGUF", "DualCLIPLoader", "DualCLIPLoaderGGUF",
    "TripleCLIPLoader", "TripleCLIPLoaderGGUF", "QuadrupleCLIPLoader",
}


def _inject_loras(prompt, loras):
    if not loras:
        return prompt

    def is_lora_ct(ct):
        return "lora" in str(ct).lower()

    def consumers(nid, slot):
        return [(m, key) for m, node in prompt.items()
                for key, v in (node.get("inputs") or {}).items()
                if isinstance(v, list) and len(v) == 2 and v[0] == nid and v[1] == slot]

    def chain_end(root, in_key, out_slot):
        cur, seen = root, set()
        while cur[0] not in seen:
            seen.add(cur[0])
            nxt = [m for m, key in consumers(*cur)
                   if key == in_key and is_lora_ct(prompt[m].get("class_type", ""))]
            if not nxt:
                return cur
            cur = (nxt[0], out_slot)
        return cur

    model_roots = [nid for nid, n in prompt.items()
                   if n.get("class_type") in _MODEL_ROOTS]
    clip_roots = []
    for nid, n in prompt.items():
        ct = n.get("class_type", "")
        if ct in _CLIP_ROOTS:
            clip_roots.append((nid, 0))
        elif ct in {"CheckpointLoaderSimple", "CheckpointLoader", "unCLIPCheckpointLoader"}:
            clip_roots.append((nid, 1))
    if not model_roots:
        return prompt

    n = 0
    for mroot in model_roots:
        m_end = chain_end((mroot, 0), "model", 0)
        c_end = chain_end(clip_roots[0], "clip", 1) if clip_roots else None
        prev_m, prev_c = m_end, c_end
        last_id = None
        for entry in loras:
            if isinstance(entry, str):
                name, weight = entry, 1.0
            else:
                name = entry.get("name") or entry.get("lora_name")
                weight = float(entry.get("weight", entry.get("strength", 1.0)))
            if not name:
                continue
            n += 1
            nid = f"__lora{n}"
            while nid in prompt:
                nid += "_"
            if c_end:
                prompt[nid] = {"class_type": "LoraLoader", "inputs": {
                    "model": list(prev_m), "clip": list(prev_c),
                    "lora_name": name,
                    "strength_model": weight, "strength_clip": weight}}
                prev_m, prev_c = (nid, 0), (nid, 1)
            else:
                prompt[nid] = {"class_type": "LoraLoaderModelOnly", "inputs": {
                    "model": list(prev_m), "lora_name": name,
                    "strength_model": weight}}
                prev_m = (nid, 0)
            last_id = nid
        if not last_id:
            continue
        for m, key in consumers(*m_end):
            if m != last_id and not m.startswith("__lora"):
                prompt[m]["inputs"][key] = [last_id, 0]
        if c_end:
            for m, key in consumers(*c_end):
                if m != last_id and not m.startswith("__lora"):
                    prompt[m]["inputs"][key] = [last_id, 1]
    return prompt


async def handler(job):
    print(f"[handler] job {job.get('id')} received", flush=True)
    inputs = job.get("input") or {}
    if inputs.get("action") == "health":
        # Hub smoke test: answers 200 without touching ComfyUI or models, so it
        # also works on an endpoint deployed without the network volume.
        return {
            "status": "ok",
            "comfyui": "failed" if _BOOT_ERR else ("ready" if _BOOT_DONE.is_set() else "booting"),
            "comfyui_error": str(_BOOT_ERR) if _BOOT_ERR else None,
            "workflows": sorted({p.name for d in (WF_SYNC_DIR, WORKFLOWS_DIR) for p in d.glob("*.json")}),
            "volume_mounted": os.path.isdir("/runpod-volume"),
        }
    op = inputs.get("op")
    if op == "lora_list":
        return {"loras": _lora_list()}
    if op == "lora_delete":
        return _lora_delete(inputs)
    if op == "lora_repo":
        await _ensure_comfy()
        return await asyncio.to_thread(_lora_repo, inputs)
    if op == "lora_download":
        await _ensure_comfy()
        return await asyncio.to_thread(_lora_download, inputs)
    if op == "chat":
        # /qwenvl/chat is served by ComfyUI's QwenVL-Mod — it must be up.
        await _ensure_comfy()
        return json.loads(await asyncio.to_thread(
            _http, "/qwenvl/chat", {
                "backend": str(inputs.get("backend") or "gguf"),
                "model": str(inputs.get("model") or ""),
                "messages": inputs.get("messages") or [],
                "options": inputs.get("options") or {},
                "images": inputs.get("images") or [],
                "video": inputs.get("video") or [],
                "directives": inputs.get("directives") or {},
                "graph": inputs.get("graph") or {"nodes": []},
            }, 600))
    if op == "complete":
        # /qwenvl/complete is the mod's plain completion lane (system + prompt),
        # served by the same ComfyUI QwenVL-Mod — it must be up.
        await _ensure_comfy()
        return json.loads(await asyncio.to_thread(
            _http, "/qwenvl/complete", {
                "backend": str(inputs.get("backend") or "gguf"),
                "model": str(inputs.get("model") or ""),
                "prompt": str(inputs.get("prompt") or ""),
                "system": str(inputs.get("system") or ""),
                "options": inputs.get("options") or {},
                "images": inputs.get("images") or [],
                "video": inputs.get("video") or [],
            }, 600))
    # Any real workload needs ComfyUI — wait for the background boot first.
    await _ensure_comfy()
    _prune_volume_outputs()
    # _patch uploads input media (blocking, up to minutes for video) — run it
    # off-thread so a cancel signal can still be delivered during uploads.
    if isinstance(inputs.get("prompt_graph"), dict):
        # Raw API-format graph shipped inside the job (ForgeHub mode): the same
        # _patch applies — media upload, vl_preset, duration, size, toggles.
        prompt = await asyncio.to_thread(_patch, inputs["prompt_graph"], inputs)
    else:
        wf = _load_workflow(inputs.get("workflow") or "")
        prompt = await asyncio.to_thread(_patch, wf, inputs)
    prompt = _build_director_timeline(prompt, inputs)
    prompt = _apply_node_params(prompt, inputs.get("params"))
    prompt = _inject_loras(prompt, inputs.get("loras"))
    # V2 preflight + live preview injection — one /object_info fetch for both.
    try:
        obj_info = v2.fetch_object_info(_http)
    except Exception as exc:
        print(f"[handler] preflight skipped — /object_info unavailable: {exc}", flush=True)
        obj_info = None
    if obj_info is not None:
        v2.preflight_validate(prompt, obj_info)
    prompt = v2.inject_live_preview(prompt, inputs.get("live_preview"), obj_info)
    print(f"[handler] queuing prompt ({len(prompt)} nodes)", flush=True)
    started = time.time()
    comfy_log = Path("/workspace/comfy.log")
    log_mark = comfy_log.stat().st_size if comfy_log.is_file() else 0
    history = await _queue_and_wait(prompt, job)
    print(f"[handler] comfy execution took {time.time() - started:.1f}s", flush=True)
    inline_used = [0]
    outputs, texts = await asyncio.to_thread(_collect_outputs, history, prompt, job, inline_used)
    try:  # surface ComfyUI warnings/errors from this job in the worker log
        with open(comfy_log, "rb") as f:
            f.seek(log_mark)
            interesting = [l for l in f.read().decode(errors="replace").splitlines()
                           if re.search(r"warn|error|missing|unexpected|fail|dtype|clip|traceback", l, re.I)]
            for l in interesting[-40:]:
                print(f"[comfy] {l}", flush=True)
    except Exception:
        pass
    if not outputs:
        outputs = _collect_new_files(started, job, inline_used)
        print(f"[handler] fallback sweep — {len(outputs)} file(s) in output/", flush=True)
    print(f"[handler] done — {len(outputs)} output(s)", flush=True)
    return {"outputs": outputs, "texts": texts}


if __name__ == "__main__":
    threading.Thread(target=_boot_in_bg, daemon=True).start()
    runpod.serverless.start({"handler": handler})
