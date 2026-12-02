"""frameio.py — get a single frame into a float RGB array, and write images back out.

The ONLY external process gradekit ever spawns is ffmpeg/ffprobe, and only for video
inputs. Images are read directly with Pillow. There is no network access anywhere.

A note on color accuracy (honest limitation): when ffmpeg decodes a compressed video it
performs a YUV -> RGB conversion that depends on the clip's color matrix (BT.709 vs 601)
and range (limited "TV" vs full "PC"). We let ffmpeg apply its sensible defaults and ask
for plain rgb24 output. For the *relative* diagnosis gradekit does (is it warm? is it
clipping?) this is robust, but absolute Kelvin numbers from exotic footage may drift.
"""
from __future__ import annotations

import json
import os
import shutil
import subprocess
import sys
import tempfile

import numpy as np
from PIL import Image

IMAGE_EXTS = {".png", ".jpg", ".jpeg", ".tif", ".tiff", ".bmp", ".webp"}
VIDEO_EXTS = {".mp4", ".mov", ".mkv", ".m4v", ".avi", ".webm", ".m2ts", ".mts"}

# Transfer functions that mean the clip is HDR. gradekit (like ffmpeg's plain rgb24 decode)
# treats the decoded values as SDR — so the baked .cube is tuned to that SDR interpretation.
# An NLE with color management (Premiere, Resolve) instead tone-maps the HDR source brighter,
# and the same cube then blows out the highlights. See KI / the 2026-06-25 IMG_7889 saga.
_HDR_TRANSFERS = {
    "arib-std-b67": "HLG (Hybrid Log-Gamma)",
    "smpte2084": "PQ (SMPTE ST 2084 / HDR10)",
}


def _ext(path: str) -> str:
    return os.path.splitext(path)[1].lower()


def is_image(path: str) -> bool:
    return _ext(path) in IMAGE_EXTS


def is_video(path: str) -> bool:
    return _ext(path) in VIDEO_EXTS


def load_image_rgb(path: str) -> np.ndarray:
    """Read an image to a float64 RGB array in [0, 1], shape (H, W, 3).

    `.convert("RGB")` normalizes every input mode for us: it drops alpha (RGBA), expands
    palette/indexed images, and replicates grayscale into three channels.
    """
    with Image.open(path) as img:
        rgb = img.convert("RGB")
        arr = np.asarray(rgb, dtype=np.float64) / 255.0
    return arr


def ffprobe_duration(path: str):
    """Return clip duration in seconds, or None if ffprobe is missing/unhelpful."""
    if shutil.which("ffprobe") is None:
        return None
    try:
        out = subprocess.run(
            ["ffprobe", "-v", "error", "-show_entries", "format=duration",
             "-of", "json", path],
            capture_output=True, text=True, timeout=30,
        )
        data = json.loads(out.stdout or "{}")
        dur = data.get("format", {}).get("duration")
        return float(dur) if dur is not None else None
    except Exception:
        return None


def probe_color_transfer(path: str):
    """Return the clip's color transfer characteristic (e.g. 'arib-std-b67', 'bt709'), or None."""
    if shutil.which("ffprobe") is None:
        return None
    try:
        out = subprocess.run(
            ["ffprobe", "-v", "error", "-select_streams", "v:0",
             "-show_entries", "stream=color_transfer", "-of", "json", path],
            capture_output=True, text=True, timeout=30,
        )
        streams = json.loads(out.stdout or "{}").get("streams", [])
        return (streams[0].get("color_transfer") if streams else None) or None
    except Exception:
        return None


def warn_if_hdr(path: str):
    """If the clip is HDR (HLG/PQ), print a one-time warning and return the transfer name.

    gradekit grades the SDR-decoded frame, so the baked cube is correct for an SDR pipeline
    (ffmpeg lut3d, gradekit's own preview). A color-managed NLE tone-maps the HDR source
    brighter and the same cube clips — so the user must tell the NLE to treat the clip as
    Rec.709 first. We surface that here instead of letting it bite silently downstream."""
    xfer = probe_color_transfer(path)
    if xfer in _HDR_TRANSFERS:
        print(
            f"gradekit: ⚠ HDR source detected — transfer '{xfer}' ({_HDR_TRANSFERS[xfer]}).\n"
            f"  The grade is baked for an SDR decode (matches ffmpeg lut3d / this preview).\n"
            f"  In Premiere/Resolve, set the clip's color space to Rec.709 BEFORE applying the\n"
            f"  .cube (Premiere: Modify ▸ Color ▸ Override Media Color Space ▸ Rec. 709), or the\n"
            f"  NLE's HDR tone-map will brighten the base and the LUT will blow out highlights.",
            file=sys.stderr,
        )
    return xfer


def extract_frame(path: str, t: float | None = None):
    """Extract one frame from a video to a float RGB array. Returns (array, used_timestamp).

    Timestamp policy: use --t if given, else ~10% into the clip (a "representative" frame
    that skips slates/black at the head), else 1.0s if the duration is unknown.
    """
    if shutil.which("ffmpeg") is None:
        raise RuntimeError("ffmpeg not found on PATH — it is required to read video frames.")

    if t is None:
        dur = ffprobe_duration(path)
        t = (dur * 0.10) if dur else 1.0

    tmp = tempfile.NamedTemporaryFile(suffix=".png", delete=False)
    tmp.close()
    try:
        # -ss BEFORE -i seeks fast (keyframe-accurate is plenty for a representative frame).
        # -frames:v 1 grabs exactly one frame; -pix_fmt rgb24 gives us clean 8-bit RGB.
        cmd = ["ffmpeg", "-y", "-ss", f"{t:.3f}", "-i", path,
               "-frames:v", "1", "-pix_fmt", "rgb24", tmp.name]
        proc = subprocess.run(cmd, capture_output=True, text=True)

        if proc.returncode != 0 or os.path.getsize(tmp.name) == 0:
            # The seek may have overshot a very short clip — retry from the start.
            cmd2 = ["ffmpeg", "-y", "-i", path,
                    "-frames:v", "1", "-pix_fmt", "rgb24", tmp.name]
            proc2 = subprocess.run(cmd2, capture_output=True, text=True)
            if proc2.returncode != 0 or os.path.getsize(tmp.name) == 0:
                tail = (proc.stderr or proc2.stderr or "")[-600:]
                raise RuntimeError(f"ffmpeg could not extract a frame:\n{tail}")
            t = 0.0
        return load_image_rgb(tmp.name), t
    finally:
        if os.path.exists(tmp.name):
            os.unlink(tmp.name)


def _luma99(arr01: np.ndarray) -> float:
    """99.5th-percentile Rec.709 luma of an encoded RGB [0,1] frame — a robust 'how close to
    clipping are the brightest meaningful pixels' score (ignores the top 0.5% of speckle)."""
    luma = 0.2126 * arr01[..., 0] + 0.7152 * arr01[..., 1] + 0.0722 * arr01[..., 2]
    return float(np.percentile(luma, 99.5))


def extract_brightest_frame(path: str, n: int = 9):
    """Sample `n` frames across the clip and return (array, t) for the BRIGHTEST one.

    Why: gradekit grades a SINGLE frame. On a clip whose subject brightness varies (a
    light-wardrobe subject leaning in and out of the light, hands up vs down), grading an
    'average' frame UNDER-prescribes highlight/white recovery, so the bright frames clip to
    a featureless blob. Grading the brightest frame makes the highlight rolloff protect the
    worst case — nothing clips, calmer frames just sit a touch lower. Falls back to the default
    representative frame if duration is unknown or n<=1.
    """
    dur = ffprobe_duration(path)
    if not dur or n <= 1:
        return extract_frame(path)
    ts = [dur * (0.05 + 0.90 * i / (n - 1)) for i in range(n)]  # span the body, skip slates
    best = None  # (score, arr, t)
    for t in ts:
        try:
            arr, used = extract_frame(path, t)
        except Exception:
            continue
        score = _luma99(arr)
        if best is None or score > best[0]:
            best = (score, arr, used)
    if best is None:
        return extract_frame(path)
    return best[1], best[2]


def load_frame(path: str, t: float | None = None, brightest: int | None = None):
    """Return (rgb01 array HxWx3, info dict). Decides image vs video by extension,
    falling back to trying both if the extension is unfamiliar.

    `brightest=N` (video only) samples N frames and grades the brightest — see
    extract_brightest_frame. `t` takes precedence: an explicit timestamp is honored as-is.
    """
    if not os.path.exists(path):
        raise FileNotFoundError(f"input not found: {path}")

    if is_image(path):
        return load_image_rgb(path), {"kind": "image", "t": None}
    if is_video(path):
        hdr = warn_if_hdr(path)                       # SDR-vs-NLE caveat, surfaced early
        if brightest and t is None:
            arr, used_t = extract_brightest_frame(path, brightest)
            return arr, {"kind": "video", "t": used_t, "picked": "brightest", "hdr": hdr}
        arr, used_t = extract_frame(path, t)
        return arr, {"kind": "video", "t": used_t, "hdr": hdr}

    # Unknown extension: try as image, then as video.
    try:
        return load_image_rgb(path), {"kind": "image", "t": None}
    except Exception:
        if brightest and t is None:
            arr, used_t = extract_brightest_frame(path, brightest)
            return arr, {"kind": "video", "t": used_t, "picked": "brightest"}
        arr, used_t = extract_frame(path, t)
        return arr, {"kind": "video", "t": used_t}


def crop_region(arr: np.ndarray, region) -> np.ndarray:
    """Crop (x, y, w, h) in pixels, clamped to image bounds. Raises if the result is empty."""
    H, W = arr.shape[:2]
    x, y, w, h = (int(v) for v in region)
    x0 = max(0, min(x, W - 1))
    y0 = max(0, min(y, H - 1))
    x1 = max(x0 + 1, min(x + w, W))
    y1 = max(y0 + 1, min(y + h, H))
    patch = arr[y0:y1, x0:x1]
    if patch.size == 0:
        raise ValueError(f"region {tuple(region)} is empty after clamping to {W}x{H}")
    return patch


def _image_rgb(arr01: np.ndarray) -> Image.Image:
    """Convert a float [0,1] RGB array to a rounded 8-bit Pillow image."""
    u8 = (np.clip(arr01, 0.0, 1.0) * 255.0 + 0.5).astype(np.uint8)
    return Image.fromarray(u8, "RGB")


def save_image_rgb_file(handle, arr01: np.ndarray, image_format="PNG") -> None:
    """Write an RGB image to an open binary file without closing it."""
    _image_rgb(arr01).save(handle, format=image_format)


def save_image_rgb(path: str, arr01: np.ndarray) -> None:
    """Write a float [0,1] RGB array to a path, preserving format inference."""
    _image_rgb(arr01).save(path)


def _side_by_side(before01: np.ndarray, after01: np.ndarray) -> np.ndarray:
    """Build the before|after RGB array shared by path and file-object writers."""
    H = before01.shape[0]
    separator = np.ones((H, 8, 3), dtype=np.float64)
    return np.concatenate([before01, separator, after01], axis=1)


def save_side_by_side_file(handle, before01: np.ndarray, after01: np.ndarray,
                           image_format="PNG") -> None:
    """Write a before|after image to an open binary file without closing it."""
    save_image_rgb_file(handle, _side_by_side(before01, after01), image_format=image_format)


def save_side_by_side(path: str, before01: np.ndarray, after01: np.ndarray) -> None:
    """Write a before|after PNG with a thin white separator between the two halves."""
    save_image_rgb(path, _side_by_side(before01, after01))
