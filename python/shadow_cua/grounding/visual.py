"""Pure-NumPy + Pillow visual grounding: fast multi-scale NCC template matching & color region detection.

Zero external CV dependencies (no OpenCV, SciPy, or ONNX Runtime).
Zero host-interference API calls.
"""

from __future__ import annotations

import base64
import io
import math
from typing import Any

import numpy as np
from PIL import Image


def _strip_data_uri(b64: str) -> str:
    s = b64.strip()
    if s.startswith("data:") and "," in s:
        return s.split(",", 1)[1]
    return s


def _decode_rgb_u8(image_b64: str) -> np.ndarray:
    raw = base64.b64decode(_strip_data_uri(image_b64))
    with Image.open(io.BytesIO(raw)) as img:
        return np.asarray(img.convert("RGB"), dtype=np.uint8)


def _decode_gray_f32(image_b64: str) -> np.ndarray:
    raw = base64.b64decode(_strip_data_uri(image_b64))
    with Image.open(io.BytesIO(raw)) as img:
        return np.asarray(img.convert("L"), dtype=np.uint8).astype(np.float32)


def _next_fast_len(n: int) -> int:
    """Return smallest 2^a * 3^b * 5^c >= n for fast NumPy FFT execution."""
    if n <= 16:
        return max(1, n)
    best = 1 << math.ceil(math.log2(n))
    p2 = 1
    while p2 < best:
        p3 = p2
        while p3 < best:
            p5 = p3
            while p5 < n:
                p5 *= 5
            if p5 < best:
                best = p5
            if p3 >= n:
                break
            p3 *= 3
        if p2 >= n:
            break
        p2 *= 2
    return best


def _box_downsample_2x(gray: np.ndarray) -> np.ndarray:
    h, w = gray.shape
    h2 = (h // 2) * 2
    w2 = (w // 2) * 2
    if h2 == 0 or w2 == 0:
        return gray
    cropped = gray[:h2, :w2]
    return (
        0.25
        * (
            cropped[0::2, 0::2]
            + cropped[0::2, 1::2]
            + cropped[1::2, 0::2]
            + cropped[1::2, 1::2]
        )
    ).astype(np.float32, copy=False)


def _box_downsample_factor(gray: np.ndarray, factor: int) -> np.ndarray:
    out = gray
    remaining = factor
    while remaining >= 2:
        out = _box_downsample_2x(out)
        remaining //= 2
    return out


def _integral_sums(arr: np.ndarray) -> tuple[np.ndarray, np.ndarray]:
    """Compute float64 padded 2D integral images for sum and sum-of-squares."""
    a64 = arr.astype(np.float64, copy=False)
    h, w = a64.shape
    ii = np.zeros((h + 1, w + 1), dtype=np.float64)
    ii2 = np.zeros((h + 1, w + 1), dtype=np.float64)
    ii[1:, 1:] = a64.cumsum(axis=0).cumsum(axis=1)
    ii2[1:, 1:] = (a64 * a64).cumsum(axis=0).cumsum(axis=1)
    return ii, ii2


def _window_stats(
    ii: np.ndarray, ii2: np.ndarray, th: int, tw: int
) -> tuple[np.ndarray, np.ndarray]:
    """Return (sum, sum_of_squares) arrays of shape (H-th+1, W-tw+1)."""
    w_sum = ii[th:, tw:] - ii[:-th, tw:] - ii[th:, :-tw] + ii[:-th, :-tw]
    w_sum2 = ii2[th:, tw:] - ii2[:-th, tw:] - ii2[th:, :-tw] + ii2[:-th, :-tw]
    return w_sum, w_sum2


def _resize_gray(gray: np.ndarray, width: int, height: int) -> np.ndarray:
    pil = Image.fromarray(np.clip(gray, 0.0, 255.0).astype(np.uint8), mode="L")
    resized = pil.resize((width, height), Image.Resampling.BILINEAR)
    return np.asarray(resized, dtype=np.float32)


def _ncc_map_fft(
    img_fft: np.ndarray,
    fft_h: int,
    fft_w: int,
    img_ii: np.ndarray,
    img_ii2: np.ndarray,
    img_h: int,
    img_w: int,
    tmpl: np.ndarray,
    *,
    var_eps: float = 1e-4,
) -> np.ndarray | None:
    """Compute full NCC response map via cached image 2D RFFT + integral-image variance."""
    th, tw = tmpl.shape
    if th < 2 or tw < 2 or th > img_h or tw > img_w:
        return None
    n = float(th * tw)
    t_f64 = tmpl.astype(np.float64, copy=False)
    t_mean = float(t_f64.mean())
    t_zm = (t_f64 - t_mean).astype(np.float32)
    t_energy = float(np.sum((t_f64 - t_mean) ** 2))
    if t_energy <= var_eps * n:
        return None
    t_norm = math.sqrt(t_energy)

    # Flipped kernel convolution == cross-correlation.
    t_flip = np.ascontiguousarray(t_zm[::-1, ::-1])
    t_fft = np.fft.rfft2(t_flip, s=(fft_h, fft_w))
    conv = np.fft.irfft2(img_fft * t_fft, s=(fft_h, fft_w))

    out_h = img_h - th + 1
    out_w = img_w - tw + 1
    # Valid correlation sits at [th-1 : th-1+out_h, tw-1 : tw-1+out_w].
    cross = conv[th - 1 : th - 1 + out_h, tw - 1 : tw - 1 + out_w].astype(np.float64)

    w_sum, w_sum2 = _window_stats(img_ii, img_ii2, th, tw)
    win_var = np.maximum(0.0, w_sum2 - (w_sum * w_sum) / n)
    denom = t_norm * np.sqrt(win_var)
    valid = win_var > (var_eps * n)
    ncc = np.full((out_h, out_w), -1.0, dtype=np.float32)
    np.divide(cross, denom, out=ncc, where=valid)
    np.clip(ncc, -1.0, 1.0, out=ncc)
    return ncc


def _local_ncc_refine(
    img_gray: np.ndarray,
    tmpl_zm: np.ndarray,
    t_norm: float,
    x0: int,
    y0: int,
    x1: int,
    y1: int,
    *,
    var_eps: float = 1e-4,
) -> tuple[float, int, int]:
    """Exact full-resolution NCC refinement inside top-left search box [x0..x1, y0..y1]."""
    img_h, img_w = img_gray.shape
    th, tw = tmpl_zm.shape
    max_x = img_w - tw
    max_y = img_h - th
    sx0 = max(0, x0)
    sy0 = max(0, y0)
    sx1 = min(max_x, x1)
    sy1 = min(max_y, y1)
    if sx1 < sx0 or sy1 < sy0:
        return (-1.0, 0, 0)

    patch = img_gray[sy0 : sy1 + th, sx0 : sx1 + tw]
    ph, pw = patch.shape
    out_h = ph - th + 1
    out_w = pw - tw + 1
    n = float(th * tw)

    # Tiny patch FFT + shifted integral-image variance gives exact NCC in <0.5 ms.
    p_zm = patch - float(patch.mean())
    p_ii, p_ii2 = _integral_sums(p_zm)
    fft_h = _next_fast_len(ph + th - 1)
    fft_w = _next_fast_len(pw + tw - 1)
    t_flip = np.ascontiguousarray(tmpl_zm[::-1, ::-1])
    conv = np.fft.irfft2(
        np.fft.rfft2(p_zm, s=(fft_h, fft_w)) * np.fft.rfft2(t_flip, s=(fft_h, fft_w)),
        s=(fft_h, fft_w),
    )
    cross = conv[th - 1 : th - 1 + out_h, tw - 1 : tw - 1 + out_w].astype(np.float64)
    w_sum, w_sum2 = _window_stats(p_ii, p_ii2, th, tw)
    win_var = np.maximum(0.0, w_sum2 - (w_sum * w_sum) / n)
    valid = win_var > (var_eps * n)
    scores = np.full((out_h, out_w), -1.0, dtype=np.float64)
    np.divide(cross, t_norm * np.sqrt(win_var), out=scores, where=valid)
    best_idx = int(np.argmax(scores))
    by, bx = divmod(best_idx, out_w)
    best_score = float(np.clip(scores[by, bx], -1.0, 1.0))
    return (best_score, sx0 + bx, sy0 + by)


def _nms_2d_peaks(
    score_map: np.ndarray,
    *,
    threshold: float,
    min_dist_y: int,
    min_dist_x: int,
    max_peaks: int,
) -> list[tuple[float, int, int]]:
    """Fast greedy NMS returning up to max_peaks (score, x, y) above threshold."""
    ys, xs = np.nonzero(score_map >= threshold)
    if len(ys) == 0:
        return []
    vals = score_map[ys, xs]
    # Limit sorting overhead when a flat/repetitive region produces thousands of hits.
    if len(vals) > 2048:
        top_idx = np.argpartition(vals, -2048)[-2048:]
        ys = ys[top_idx]
        xs = xs[top_idx]
        vals = vals[top_idx]
    order = np.argsort(vals)[::-1]
    peaks: list[tuple[float, int, int]] = []
    for i in order:
        s = float(vals[i])
        y = int(ys[i])
        x = int(xs[i])
        suppressed = False
        for _, px, py in peaks:
            if abs(x - px) < min_dist_x and abs(y - py) < min_dist_y:
                suppressed = True
                break
        if not suppressed:
            peaks.append((s, x, y))
            if len(peaks) >= max_peaks:
                break
    return peaks


def _box_iou(a: dict[str, Any], b: dict[str, Any]) -> float:
    ax0, ay0 = a["x"], a["y"]
    ax1, ay1 = ax0 + a["width"], ay0 + a["height"]
    bx0, by0 = b["x"], b["y"]
    bx1, by1 = bx0 + b["width"], by0 + b["height"]
    ix0 = max(ax0, bx0)
    iy0 = max(ay0, by0)
    ix1 = min(ax1, bx1)
    iy1 = min(ay1, by1)
    if ix1 <= ix0 or iy1 <= iy0:
        return 0.0
    inter = (ix1 - ix0) * (iy1 - iy0)
    area_a = a["width"] * a["height"]
    area_b = b["width"] * b["height"]
    union = area_a + area_b - inter
    return inter / union if union > 0 else 0.0


def find_template(
    screenshot_b64: str,
    template_b64: str,
    *,
    threshold: float = 0.80,
    scales: tuple[float, ...] = (1.0, 0.85, 1.15),
    max_matches: int = 5,
) -> list[dict[str, Any]]:
    """Find occurrences of a template inside a screenshot using coarse-to-fine FFT NCC.

    Returns up to ``max_matches`` NMS-filtered match dicts sorted by score descending:
    ``{"x", "y", "width", "height", "center_x", "center_y", "score", "scale"}``.
    """
    if max_matches <= 0 or not scales:
        return []
    img_gray = _decode_gray_f32(screenshot_b64)
    tmpl_gray = _decode_gray_f32(template_b64)

    img_h, img_w = img_gray.shape
    base_th, base_tw = tmpl_gray.shape
    if img_h < 2 or img_w < 2 or base_th < 2 or base_tw < 2:
        return []

    # Guard flat zero-variance base template early.
    base_f64 = tmpl_gray.astype(np.float64, copy=False)
    if float(np.var(base_f64)) <= 1e-4:
        return []

    # Build valid scaled templates upfront.
    scaled_tmpls: list[tuple[float, np.ndarray]] = []
    for raw_s in scales:
        s = float(raw_s)
        if s <= 0.0:
            continue
        tw = int(round(base_tw * s))
        th = int(round(base_th * s))
        if tw < 2 or th < 2 or tw > img_w or th > img_h:
            continue
        if abs(s - 1.0) < 1e-6:
            t_s = tmpl_gray
        else:
            t_s = _resize_gray(tmpl_gray, tw, th)
        t_s64 = t_s.astype(np.float64, copy=False)
        if float(np.var(t_s64)) <= 1e-4:
            continue
        scaled_tmpls.append((s, t_s))

    if not scaled_tmpls:
        return []

    # Choose coarse downsampling factor while keeping smallest scaled template well-resolved.
    min_th = min(t.shape[0] for _, t in scaled_tmpls)
    min_tw = min(t.shape[1] for _, t in scaled_tmpls)
    min_dim = min(min_th, min_tw)
    if img_h * img_w >= 250_000 and min_dim >= 32:
        factor = 4
    elif img_h * img_w >= 80_000 and min_dim >= 14:
        factor = 2
    else:
        factor = 1

    if factor > 1:
        coarse_img = _box_downsample_factor(img_gray, factor)
    else:
        coarse_img = img_gray

    ch, cw = coarse_img.shape
    coarse_tmpls: list[tuple[float, np.ndarray, np.ndarray]] = []
    max_cth, max_ctw = 0, 0
    for s, t_full in scaled_tmpls:
        t_c = _box_downsample_factor(t_full, factor) if factor > 1 else t_full
        cth, ctw = t_c.shape
        if cth < 2 or ctw < 2 or cth > ch or ctw > cw:
            continue
        coarse_tmpls.append((s, t_full, t_c))
        if cth > max_cth:
            max_cth = cth
        if ctw > max_ctw:
            max_ctw = ctw

    if not coarse_tmpls:
        # Fallback to full resolution if downsampling shrank a template too much.
        factor = 1
        coarse_img = img_gray
        ch, cw = coarse_img.shape
        for s, t_full in scaled_tmpls:
            coarse_tmpls.append((s, t_full, t_full))
            max_cth = max(max_cth, t_full.shape[0])
            max_ctw = max(max_ctw, t_full.shape[1])

    # Single cached FFT and integral image across all scales at coarse resolution.
    fft_h = _next_fast_len(ch + max_cth - 1)
    fft_w = _next_fast_len(cw + max_ctw - 1)
    img_fft = np.fft.rfft2(coarse_img, s=(fft_h, fft_w))
    img_ii, img_ii2 = _integral_sums(coarse_img)

    candidates: list[dict[str, Any]] = []
    coarse_thresh = max(0.30, threshold - 0.28) if factor > 1 else threshold
    peak_budget = max(24, max_matches * 6)

    for s, t_full, t_c in coarse_tmpls:
        ncc = _ncc_map_fft(
            img_fft,
            fft_h,
            fft_w,
            img_ii,
            img_ii2,
            ch,
            cw,
            t_c,
        )
        if ncc is None:
            continue

        cth, ctw = t_c.shape
        nms_dy = max(2, cth // 2)
        nms_dx = max(2, ctw // 2)
        peaks = _nms_2d_peaks(
            ncc,
            threshold=coarse_thresh,
            min_dist_y=nms_dy,
            min_dist_x=nms_dx,
            max_peaks=peak_budget,
        )
        if not peaks:
            continue

        th, tw = t_full.shape
        if factor == 1:
            for score, px, py in peaks:
                if score >= threshold:
                    candidates.append(
                        {
                            "x": int(px),
                            "y": int(py),
                            "width": int(tw),
                            "height": int(th),
                            "center_x": int(px + tw // 2),
                            "center_y": int(py + th // 2),
                            "score": round(float(score), 4),
                            "scale": round(float(s), 4),
                        }
                    )
        else:
            t_f64 = t_full.astype(np.float64, copy=False)
            t_zm = (t_f64 - float(t_f64.mean())).astype(np.float32)
            t_norm = math.sqrt(float(np.sum((t_f64 - float(t_f64.mean())) ** 2)))
            if t_norm <= 1e-4:
                continue
            pad = factor + 2
            for _, cpx, cpy in peaks:
                fx = cpx * factor
                fy = cpy * factor
                score, rx, ry = _local_ncc_refine(
                    img_gray,
                    t_zm,
                    t_norm,
                    fx - pad,
                    fy - pad,
                    fx + pad,
                    fy + pad,
                )
                if score >= threshold:
                    candidates.append(
                        {
                            "x": int(rx),
                            "y": int(ry),
                            "width": int(tw),
                            "height": int(th),
                            "center_x": int(rx + tw // 2),
                            "center_y": int(ry + th // 2),
                            "score": round(float(score), 4),
                            "scale": round(float(s), 4),
                        }
                    )

    if not candidates:
        return []

    # Sort best score first; tie-break preferring scale closer to 1.0.
    candidates.sort(key=lambda c: (-c["score"], abs(c["scale"] - 1.0), c["y"], c["x"]))

    selected: list[dict[str, Any]] = []
    for cand in candidates:
        if any(_box_iou(cand, kept) > 0.35 for kept in selected):
            continue
        selected.append(cand)
        if len(selected) >= max_matches:
            break
    return selected


def find_color_region(
    screenshot_b64: str,
    rgb: tuple[int, int, int],
    *,
    tolerance: int = 20,
    min_pixels: int = 25,
    max_regions: int = 10,
) -> list[dict[str, Any]]:
    """Find connected pixel regions matching target RGB within Euclidean distance tolerance.

    Uses vectorized NumPy row run-length encoding + union-find for exact pixel counts,
    bounding boxes, and centroids without downsampling loss.
    Returns up to ``max_regions`` dicts sorted by ``pixel_count`` descending:
    ``{"x", "y", "width", "height", "center_x", "center_y", "pixel_count"}``.
    """
    if max_regions <= 0:
        return []
    arr = _decode_rgb_u8(screenshot_b64)
    h, w = arr.shape[:2]
    if h == 0 or w == 0:
        return []

    tr, tg, tb = int(rgb[0]), int(rgb[1]), int(rgb[2])
    tol = max(0, int(tolerance))
    tol2 = tol * tol

    dr = arr[:, :, 0].astype(np.int32) - tr
    dg = arr[:, :, 1].astype(np.int32) - tg
    db = arr[:, :, 2].astype(np.int32) - tb
    mask = (dr * dr + dg * dg + db * db) <= tol2
    if not mask.any():
        return []

    # Vectorized horizontal run extraction across all rows.
    padded = np.pad(mask, ((0, 0), (1, 1)), mode="constant", constant_values=False)
    starts_y, starts_x = np.nonzero((~padded[:, :-1]) & padded[:, 1:])
    _, ends_x = np.nonzero(padded[:, :-1] & (~padded[:, 1:]))
    n_runs = len(starts_y)
    if n_runs == 0:
        return []

    ys = starts_y.tolist()
    xs0 = starts_x.tolist()
    xs1 = ends_x.tolist()

    # Disjoint-set union over runs.
    parent = list(range(n_runs))

    def find(a: int) -> int:
        root = a
        while parent[root] != root:
            root = parent[root]
        while parent[a] != root:
            nxt = parent[a]
            parent[a] = root
            a = nxt
        return root

    def union(a: int, b: int) -> None:
        ra = find(a)
        rb = find(b)
        if ra != rb:
            if ra < rb:
                parent[rb] = ra
            else:
                parent[ra] = rb

    # Group runs per row and connect 8-adjacent overlapping runs between row y-1 and y.
    row_ranges: dict[int, tuple[int, int]] = {}
    cur_y = ys[0]
    row_start = 0
    for i in range(1, n_runs):
        yi = ys[i]
        if yi != cur_y:
            row_ranges[cur_y] = (row_start, i)
            cur_y = yi
            row_start = i
    row_ranges[cur_y] = (row_start, n_runs)

    for y, (s_idx, e_idx) in row_ranges.items():
        prev = row_ranges.get(y - 1)
        if prev is None:
            continue
        ps_idx, pe_idx = prev
        j = ps_idx
        for i in range(s_idx, e_idx):
            x0 = xs0[i]
            x1 = xs1[i]
            while j < pe_idx and xs1[j] < x0:
                j += 1
            k = j
            while k < pe_idx and xs0[k] <= x1:
                union(i, k)
                k += 1

    # Aggregate exact bounding boxes, pixel counts, and centroid sums per component.
    comps: dict[int, list[int]] = {}
    for i in range(n_runs):
        r = find(i)
        y = ys[i]
        x0 = xs0[i]
        x1 = xs1[i]
        length = x1 - x0
        sx = (length * (x0 + x1 - 1)) // 2
        sy = length * y
        stats = comps.get(r)
        if stats is None:
            comps[r] = [x0, y, x1, y + 1, length, sx, sy]
        else:
            if x0 < stats[0]:
                stats[0] = x0
            if y < stats[1]:
                stats[1] = y
            if x1 > stats[2]:
                stats[2] = x1
            if y + 1 > stats[3]:
                stats[3] = y + 1
            stats[4] += length
            stats[5] += sx
            stats[6] += sy

    min_px = max(1, int(min_pixels))
    regions: list[dict[str, Any]] = []
    for min_x, min_y, max_x, max_y, count, sum_x, sum_y in comps.values():
        if count < min_px:
            continue
        regions.append(
            {
                "x": int(min_x),
                "y": int(min_y),
                "width": int(max_x - min_x),
                "height": int(max_y - min_y),
                "center_x": int(round(sum_x / count)),
                "center_y": int(round(sum_y / count)),
                "pixel_count": int(count),
            }
        )

    regions.sort(key=lambda r: (-r["pixel_count"], r["y"], r["x"]))
    return regions[:max_regions]


__all__ = ["find_color_region", "find_template"]
