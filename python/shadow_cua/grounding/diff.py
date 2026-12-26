"""Fast perceptual/tiled frame diffing and changed-bbox detection (<3ms)."""

from __future__ import annotations

import base64
import hashlib
import io
import time
from dataclasses import dataclass, field
from typing import Optional, Union

import numpy as np
from PIL import Image

ImageLike = Union[bytes, str, Image.Image, np.ndarray]


@dataclass
class FrameDiff:
    """Result of comparing two video/window frames."""

    changed: bool
    diff_ratio: float
    changed_pixels: int
    total_pixels: int
    changed_bboxes: list[tuple[int, int, int, int]] = field(default_factory=list)
    union_bbox: tuple[int, int, int, int] | None = None
    diff_ms: float = 0.0


def _to_rgb_array_u8(frame: ImageLike) -> np.ndarray:
    if isinstance(frame, np.ndarray):
        arr = frame
        if arr.ndim == 2:
            arr = np.stack([arr, arr, arr], axis=-1)
        if arr.dtype != np.uint8:
            arr = arr.astype(np.uint8, copy=False)
        return arr[:, :, :3]
    if isinstance(frame, str):
        raw = base64.b64decode(frame)
        img = Image.open(io.BytesIO(raw)).convert("RGB")
        return np.asarray(img, dtype=np.uint8)
    if isinstance(frame, bytes):
        img = Image.open(io.BytesIO(frame)).convert("RGB")
        return np.asarray(img, dtype=np.uint8)
    if isinstance(frame, Image.Image):
        return np.asarray(frame.convert("RGB"), dtype=np.uint8)
    raise TypeError(f"Unsupported frame type: {type(frame).__name__}")


def compute_frame_hash(frame: ImageLike, grid_w: int = 32, grid_h: int = 18) -> str:
    """Compute a fast deterministic 64-bit perceptual hash string for a frame."""
    if isinstance(frame, np.ndarray):
        img = Image.fromarray(frame.astype(np.uint8))
    elif isinstance(frame, str):
        img = Image.open(io.BytesIO(base64.b64decode(frame)))
    elif isinstance(frame, bytes):
        img = Image.open(io.BytesIO(frame))
    elif isinstance(frame, Image.Image):
        img = frame
    else:
        raise TypeError(f"Unsupported frame type: {type(frame).__name__}")

    small = np.asarray(img.convert("L").resize((grid_w, grid_h), Image.Resampling.BILINEAR), dtype=np.uint8)
    # Quantize slightly to tolerate minor JPEG compression noise
    quant = (small // 4).tobytes()
    return hashlib.blake2b(quant, digest_size=8).hexdigest()


def diff_frames(
    before: ImageLike,
    after: ImageLike,
    *,
    pixel_threshold: int = 12,
    tile_size: int = 32,
    min_diff_ratio: float = 0.0005,
    max_bboxes: int = 16,
    stride: Optional[int] = None,
) -> FrameDiff:
    """Compare two frames using vectorized NumPy tiled diffing and return changed bboxes (<3ms on 1280x800)."""
    t0 = time.perf_counter()
    a_raw = _to_rgb_array_u8(before)
    b_raw = _to_rgb_array_u8(after)

    if a_raw.shape != b_raw.shape:
        h, w = b_raw.shape[:2]
        diff_ms = (time.perf_counter() - t0) * 1000.0
        return FrameDiff(
            changed=True,
            diff_ratio=1.0,
            changed_pixels=w * h,
            total_pixels=max(1, w * h),
            changed_bboxes=[(0, 0, w, h)],
            union_bbox=(0, 0, w, h),
            diff_ms=diff_ms,
        )

    h, w = a_raw.shape[:2]
    total = max(1, h * w)

    # Adaptive stride keeps 1280x800+ diffing well under 3ms while preserving tile bbox accuracy
    if stride is None:
        if h * w >= 400_000:
            step = 4
        elif h * w >= 120_000:
            step = 2
        else:
            step = 1
    else:
        step = max(1, int(stride))

    a_s = a_raw[::step, ::step]
    b_s = b_raw[::step, ::step]
    sh, sw = a_s.shape[:2]
    stotal = max(1, sh * sw)

    # Exact uint8 absolute difference without int16 overflow
    diff_u8 = np.where(a_s >= b_s, a_s - b_s, b_s - a_s)
    mask = (diff_u8[:, :, 0] > pixel_threshold) | (diff_u8[:, :, 1] > pixel_threshold) | (diff_u8[:, :, 2] > pixel_threshold)
    changed_s = int(mask.sum())
    diff_ratio = changed_s / stotal
    changed_pixels = int(round(diff_ratio * total))

    changed_bboxes: list[tuple[int, int, int, int]] = []
    union_bbox: tuple[int, int, int, int] | None = None

    if changed_s > 0:
        th = max(2, tile_size // step)
        gh = (sh + th - 1) // th
        gw = (sw + th - 1) // th
        pad_h = gh * th - sh
        pad_w = gw * th - sw
        if pad_h or pad_w:
            padded = np.pad(mask, ((0, pad_h), (0, pad_w)), mode="constant", constant_values=False)
        else:
            padded = mask
        tiles = padded.reshape(gh, th, gw, th).any(axis=(1, 3))
        ys, xs = np.nonzero(tiles)
        if len(ys) > 0:
            tile_px = th * step
            x0 = int(xs.min()) * tile_px
            y0 = int(ys.min()) * tile_px
            x1 = min(w, (int(xs.max()) + 1) * tile_px)
            y1 = min(h, (int(ys.max()) + 1) * tile_px)
            union_bbox = (x0, y0, x1, y1)
            for ty, tx in zip(ys[:max_bboxes], xs[:max_bboxes]):
                bx0 = int(tx) * tile_px
                by0 = int(ty) * tile_px
                bx1 = min(w, bx0 + tile_px)
                by1 = min(h, by0 + tile_px)
                changed_bboxes.append((bx0, by0, bx1, by1))

    diff_ms = (time.perf_counter() - t0) * 1000.0
    return FrameDiff(
        changed=diff_ratio >= min_diff_ratio,
        diff_ratio=diff_ratio,
        changed_pixels=changed_pixels,
        total_pixels=total,
        changed_bboxes=changed_bboxes,
        union_bbox=union_bbox,
        diff_ms=diff_ms,
    )
