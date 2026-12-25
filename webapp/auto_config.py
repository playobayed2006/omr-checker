"""Automatic template detection from a photo of an OMR sheet.

The detector mirrors OMRChecker's own preprocessing pipeline (resize to the
configured processing size, run ``CropPage``), then looks for the dominant
population of bubble-shaped contours and snaps them to a regular grid.  The
result is a ready-to-run ``template.json`` plus a matching ``config.json``.
"""

from __future__ import annotations

import base64
import math
from copy import deepcopy
from dataclasses import dataclass
from pathlib import Path
from typing import Any

import cv2
import numpy as np

from src.core import ImageInstanceOps
from src.defaults import CONFIG_DEFAULTS
from src.processors.manager import PROCESSOR_MANAGER  # noqa: F401  (registers processors)
from src.processors.CropPage import CropPage
from src.utils.parsing import OVERRIDE_MERGER

# Processing resolution for the generated config. Kept moderate so the free
# Render instance stays responsive while bubbles remain large enough to see.
TARGET_PROCESSING_SIDE = 1500
# Resolution used for contour detection (upscaled from the warped page).
ANALYSIS_SIDE = 1600.0

MIN_BUBBLE_COUNT = 8
MAX_OPTIONS = 26


class AutoConfigError(Exception):
    """Raised when a sheet layout cannot be inferred from the photo."""


@dataclass
class _Bubble:
    cx: float
    cy: float
    w: float
    h: float
    area: float
    circ: float


@dataclass
class _Block:
    # Row centres are stored after removing the sheet's slight skew, so the
    # grid can be clustered as if it were axis-aligned.  Actual y positions are
    # recovered with ``y = row_corr + slope * x``.
    rows: list[float]
    cols: list[float]
    occ: np.ndarray
    row_pitch: float
    col_pitch: float
    slope: float
    kind: str


def _decode_first_image(filename: str, data: bytes) -> np.ndarray:
    ext = Path(filename or "").suffix.lower()
    if ext == ".pdf":
        try:
            import pymupdf as fitz
        except ImportError:  # pragma: no cover
            import fitz
        try:
            doc = fitz.open(stream=data, filetype="pdf")
        except Exception:
            raise AutoConfigError(
                "That PDF could not be opened. Export the scan again or upload the page as an image."
            ) from None
        try:
            if getattr(doc, "needs_pass", False) or doc.page_count < 1:
                raise AutoConfigError("That PDF has no readable pages.")
            page = doc[0]
            mat = fitz.Matrix(200 / 72, 200 / 72)
            pix = page.get_pixmap(matrix=mat, colorspace=fitz.csGRAY)
            image = np.frombuffer(pix.samples, dtype=np.uint8).reshape(pix.height, pix.width)
        finally:
            doc.close()
        # Copy because the pixmap buffer is not owned by the array.
        return np.array(image, dtype=np.uint8, copy=True)

    try:
        image = cv2.imdecode(np.frombuffer(data, dtype=np.uint8), cv2.IMREAD_GRAYSCALE)
    except Exception:
        image = None
    if image is None or getattr(image, "size", 0) == 0:
        raise AutoConfigError("Could not read the uploaded image. Make sure it's a valid JPG or PNG.")
    return image


def _processing_dimensions(shape: tuple[int, ...]) -> tuple[int, int]:
    h, w = shape[:2]
    longest = max(h, w)
    if longest <= 0:
        raise AutoConfigError("The uploaded image is empty.")
    scale = TARGET_PROCESSING_SIDE / float(longest)
    pw = max(2, int(round(w * scale)))
    ph = max(2, int(round(h * scale)))
    return pw, ph


def _warp_page(image: np.ndarray, width: int, height: int, filename: str) -> tuple[np.ndarray, bool]:
    """Run OMRChecker's CropPage at the given processing size."""
    resized = cv2.resize(image, (width, height))
    cfg = OVERRIDE_MERGER.merge(
        deepcopy(CONFIG_DEFAULTS),
        {"dimensions": {"processing_width": width, "processing_height": height}},
    )
    ops = ImageInstanceOps(cfg)
    cropper = CropPage(
        options={"morphKernel": [10, 10]},
        relative_dir=Path("."),
        image_instance_ops=ops,
    )
    try:
        warped = cropper.apply_filter(resized, filename)
    except Exception:
        warped = None
    if warped is None or getattr(warped, "size", 0) == 0:
        return resized, False
    return warped, True


def _detect_bubble_candidates(warped: np.ndarray) -> tuple[list[_Bubble], float]:
    """Find round/rounded-square bubble contours and pick the dominant size."""
    h0, w0 = warped.shape[:2]
    scale = max(1.0, ANALYSIS_SIDE / float(max(h0, w0)))
    up = cv2.resize(warped, None, fx=scale, fy=scale, interpolation=cv2.INTER_CUBIC)
    blur = cv2.GaussianBlur(up, (3, 3), 0)
    H, W = up.shape[:2]

    attempts = [(21, 2), (31, 3), (41, 4)]
    all_candidates: list[_Bubble] = []
    for block_size, c_value in attempts:
        th = cv2.adaptiveThreshold(
            blur,
            255,
            cv2.ADAPTIVE_THRESH_GAUSSIAN_C,
            cv2.THRESH_BINARY_INV,
            block_size,
            c_value,
        )
        th = cv2.morphologyEx(
            th, cv2.MORPH_CLOSE, cv2.getStructuringElement(cv2.MORPH_ELLIPSE, (3, 3))
        )
        contours, _ = cv2.findContours(th, cv2.RETR_LIST, cv2.CHAIN_APPROX_SIMPLE)
        for contour in contours:
            area = cv2.contourArea(contour)
            if area < 24 or area > 0.01 * H * W:
                continue
            _, _, bw, bh = cv2.boundingRect(contour)
            if bw <= 0 or bh <= 0:
                continue
            aspect = bw / float(bh)
            if not (0.6 <= aspect <= 1.67):
                continue
            peri = cv2.arcLength(contour, True)
            if peri <= 0:
                continue
            circ = 4.0 * math.pi * area / (peri * peri)
            extent = area / float(bw * bh)
            if circ < 0.52 or extent < 0.35:
                continue
            moments = cv2.moments(contour)
            if moments["m00"] == 0:
                continue
            all_candidates.append(
                _Bubble(
                    cx=moments["m10"] / moments["m00"],
                    cy=moments["m01"] / moments["m00"],
                    w=float(bw),
                    h=float(bh),
                    area=float(area),
                    circ=float(circ),
                )
            )
        # The first threshold is usually enough, even on blurred photos; keep
        # trying stricter thresholds only if it found almost nothing.
        if len(all_candidates) >= 40:
            break

    if not all_candidates:
        raise AutoConfigError(
            "Could not find bubbles on this photo. Photograph the whole sheet straight on, "
            "in good light, with no glare."
        )

    # Merge nested/duplicate detections of the same bubble, keeping the outer ring.
    all_candidates.sort(key=lambda b: -(b.area * b.circ))
    kept: list[_Bubble] = []
    for cand in all_candidates:
        radius = 0.62 * max(cand.w, cand.h)
        if any((cand.cx - k.cx) ** 2 + (cand.cy - k.cy) ** 2 < radius * radius for k in kept):
            continue
        kept.append(cand)

    # Bubbles occupy a recognisable fraction of the page; tiny glyphs and text
    # contours should never win the dominant-size vote.
    min_side = min(H, W)
    plausible = [
        b
        for b in kept
        if 0.012 * min_side <= (b.w + b.h) / 2.0 <= 0.15 * min_side
    ]
    if len(plausible) < MIN_BUBBLE_COUNT:
        plausible = kept

    sizes = np.array([(b.w + b.h) / 2.0 for b in plausible])
    best_group: list[_Bubble] = []
    best_score = -1.0
    best_med = 0.0
    for size in sizes:
        tol = max(1.5, 0.15 * size)
        group = [b for b, s in zip(plausible, sizes) if abs(s - size) <= tol]
        quality = float(np.mean([b.circ * 0.6 + (b.area / (b.w * b.h)) * 0.4 for b in group]))
        score = len(group) * (0.5 + quality)
        if score > best_score:
            best_score = score
            best_group = group
            best_med = float(np.median([(b.w + b.h) / 2.0 for b in group]))

    if len(best_group) < MIN_BUBBLE_COUNT:
        raise AutoConfigError(
            "Could not find enough bubbles on this photo to configure a layout. "
            "Keep the whole sheet in frame with all four corners visible."
        )

    # Refine around the median size of the dominant population.
    group = [
        b
        for b in plausible
        if abs((b.w + b.h) / 2.0 - best_med) <= max(1.5, 0.15 * best_med)
    ]
    if len(group) < MIN_BUBBLE_COUNT:
        group = best_group

    # Text glyphs (question numbers, instructions) can match bubble size and
    # sneak into the group, but their contours are noticeably less round than
    # real bubble rings.  Drop outliers relative to the group's own roundness
    # instead of using a fixed threshold: blurred photos of real bubbles sit
    # around 0.7 while crisp sheets reach 0.9.
    median_circ = float(np.median([b.circ for b in group]))
    min_circ = max(0.40, median_circ - 0.10)
    rounded = [b for b in group if b.circ >= min_circ]
    if len(rounded) >= MIN_BUBBLE_COUNT:
        group = rounded
    return group, scale


def _cluster_1d(values: list[float], tol: float) -> list[list[float]]:
    ordered = sorted(values)
    clusters: list[list[float]] = []
    for value in ordered:
        if clusters and value - clusters[-1][-1] <= tol:
            clusters[-1].append(value)
        else:
            clusters.append([value])
    return clusters


def _estimate_pitch(centers: list[float]) -> float | None:
    centers = sorted(centers)
    if len(centers) < 2:
        return None
    diffs = np.diff(centers)
    diffs = diffs[diffs > 1e-6]
    if len(diffs) == 0:
        return None
    low = float(np.percentile(diffs, 35))
    near = diffs[np.abs(diffs - low) <= max(1.5, 0.3 * low)]
    if len(near) == 0:
        return low
    return float(np.median(near))


def _pitch_from_clusters(centers: list[float], counts: list[int]) -> float | None:
    """Estimate grid pitch from the stronger grid lines only.

    Sparse columns/rows are usually text glyphs or stray marks; ignoring them
    keeps a noisy sheet from shrinking the estimated pitch.
    """
    if len(centers) < 2:
        return None
    top = max(counts)
    keep_min = max(2, int(math.ceil(0.25 * top)))
    strong = [c for c, count in zip(centers, counts) if count >= keep_min]
    if len(strong) >= 2:
        return _estimate_pitch(strong)
    return _estimate_pitch(centers)


def _fill_lattice(centers: list[float], pitch: float) -> list[float]:
    """Fill missing lattice lines between detected row/column centres."""
    centers = sorted(centers)
    if len(centers) < 2 or pitch <= 0:
        return centers
    out = [centers[0]]
    for a, b in zip(centers, centers[1:]):
        gap = b - a
        steps = int(round(gap / pitch))
        if steps >= 2 and abs(gap - steps * pitch) <= 0.3 * steps * pitch:
            for step in range(1, steps):
                out.append(a + gap * step / steps)
            out.append(b)
        elif gap < 0.55 * pitch:
            out[-1] = (out[-1] + b) / 2.0
        else:
            out.append(b)
    return out


def _estimate_skew(xs: np.ndarray, ys: np.ndarray, d: float) -> float:
    """Estimate the small residual slope (dy/dx) left by the page warp.

    Rows on a slightly skewed photo drift vertically across the sheet, which
    would split a wide grid into separate rows.  Learning the slope lets us
    cluster rows correctly and still map each local block back to the image.
    """
    slopes: list[float] = []
    n = len(xs)
    for i in range(n):
        for j in range(i + 1, n):
            dx = xs[j] - xs[i]
            dy = ys[j] - ys[i]
            if dx < 0:
                dx, dy = -dx, -dy
            if 0.7 * d < dx < 2.3 * d and abs(dy) < 0.7 * d:
                slopes.append(dy / dx)
    if not slopes:
        return 0.0
    slope = float(np.median(slopes))
    return slope if abs(slope) <= 0.25 else 0.0


def _extract_blocks(candidates: list[_Bubble]) -> tuple[list[_Block], float]:
    d = float(np.median([(b.w + b.h) / 2.0 for b in candidates]))
    n = len(candidates)
    if n < 4:
        raise AutoConfigError(
            "Found bubbles, but no regular answer grid. Make sure the whole sheet is visible."
        )

    xs = np.array([b.cx for b in candidates], dtype=float)
    ys = np.array([b.cy for b in candidates], dtype=float)
    slope = _estimate_skew(xs, ys, d)
    y_corr = ys - slope * xs

    tol = max(2.0, 0.45 * d)
    col_groups = [g for g in _cluster_1d(xs.tolist(), tol) if len(g) >= 2]
    row_groups = [g for g in _cluster_1d(y_corr.tolist(), tol) if len(g) >= 2]
    col_centers = np.array([float(np.mean(g)) for g in col_groups])
    row_centers = np.array([float(np.mean(g)) for g in row_groups])
    if len(col_centers) < 2 or len(row_centers) < 2:
        raise AutoConfigError(
            "Found bubbles, but no regular answer grid. Make sure the whole sheet is visible."
        )
    col_pitch = _estimate_pitch(col_centers.tolist())
    row_pitch = _estimate_pitch(row_centers.tolist())
    if not col_pitch or not row_pitch:
        raise AutoConfigError("Found bubbles, but could not work out the grid spacing.")

    # Split columns into horizontal bands wherever there is a large gap
    # (separate panels / blocks side by side).
    x_bands: list[tuple[int, int]] = []
    start = 0
    for i in range(1, len(col_centers)):
        if col_centers[i] - col_centers[i - 1] > 2.4 * col_pitch:
            x_bands.append((start, i))
            start = i
    x_bands.append((start, len(col_centers)))

    blocks: list[_Block] = []
    for ci0, ci1 in x_bands:
        band_cols = col_centers[ci0:ci1].tolist()
        lo_x = band_cols[0] - 1.5 * d
        hi_x = band_cols[-1] + 1.5 * d
        band_idx = [i for i in range(n) if lo_x <= xs[i] <= hi_x]
        if not band_idx:
            continue
        min_y = float(y_corr[band_idx].min())
        max_y = float(y_corr[band_idx].max())
        band_rows = [
            ri
            for ri, value in enumerate(row_centers)
            if min_y - tol <= value <= max_y + tol
        ]
        # Split into vertically separate blocks using another large gap.
        row_bands: list[list[int]] = []
        current: list[int] = []
        for ri in band_rows:
            if current and row_centers[ri] - row_centers[current[-1]] > 2.2 * row_pitch:
                row_bands.append(current)
                current = []
            current.append(ri)
        if current:
            row_bands.append(current)

        for row_band in row_bands:
            low = row_centers[row_band[0]] - 1.5 * d
            high = row_centers[row_band[-1]] + 1.5 * d
            idxs = [i for i in band_idx if low <= y_corr[i] <= high]
            if not idxs:
                continue
            local_cols = _fill_lattice(band_cols, col_pitch)
            local_rows = _fill_lattice([row_centers[ri] for ri in row_band], row_pitch)
            occ = np.zeros((len(local_rows), len(local_cols)), dtype=bool)
            for i in idxs:
                ri = int(np.argmin(np.abs(np.array(local_rows) - y_corr[i])))
                ci = int(np.argmin(np.abs(np.array(local_cols) - xs[i])))
                if (
                    abs(local_rows[ri] - y_corr[i]) <= tol * 1.6
                    and abs(local_cols[ci] - xs[i]) <= tol * 1.6
                ):
                    occ[ri, ci] = True
            active_r = [r for r in range(occ.shape[0]) if occ[r].any()]
            active_c = [c for c in range(occ.shape[1]) if occ[:, c].any()]
            if not active_r or not active_c:
                continue
            r0, r1 = active_r[0], active_r[-1]

            # Group occupied columns where the spacing suddenly widens.  Shared
            # global column positions can hide a gap (two blocks on the same
            # rows at different x), so detect the split on the occupied columns
            # themselves rather than on the global list.  All groups keep the
            # parent row grid so a faint/missed bubble outline never changes a
            # 10-row digit column into a 9-row block.
            col_groups: list[list[int]] = [[active_c[0]]]
            for col_idx in active_c[1:]:
                prev_idx = col_groups[-1][-1]
                if local_cols[col_idx] - local_cols[prev_idx] > 1.14 * col_pitch:
                    col_groups.append([col_idx])
                else:
                    col_groups[-1].append(col_idx)

            for group in col_groups:
                sub = occ[r0 : r1 + 1, group]
                R, C = sub.shape
                fill = float(sub.sum()) / max(1, R * C)
                if R * C < 4 or fill < 0.3:
                    continue
                if C == 1 and R < 4:
                    continue
                rows_here = local_rows[r0 : r1 + 1]
                cols_here = [local_cols[c] for c in group]
                if (R == 10 and (C <= 2 or C >= 7)) or (C == 1 and R >= 4):
                    kind = "digits"
                else:
                    kind = "mcq"
                blocks.append(
                    _Block(
                        rows=rows_here,
                        cols=cols_here,
                        occ=sub,
                        row_pitch=row_pitch,
                        col_pitch=col_pitch,
                        slope=slope,
                        kind=kind,
                    )
                )

    # A narrow (1-2 column) panel sitting right next to a wider question block
    # on the same rows is usually auxiliary (e.g. a "powers" or notes column),
    # not additional answer options.  Drop it so it doesn't invent fields.
    filtered: list[_Block] = []
    for block in blocks:
        if block.kind == "mcq" and len(block.cols) < 3:
            b_y0, b_y1 = min(block.rows), max(block.rows)
            is_side_panel = False
            for other in blocks:
                if other is block or other.kind != "mcq" or len(other.cols) <= len(block.cols):
                    continue
                if other.cols[0] >= block.cols[0]:
                    continue
                o_y0, o_y1 = min(other.rows), max(other.rows)
                overlap = min(b_y1, o_y1) - max(b_y0, o_y0)
                span = max(1.0, min(b_y1 - b_y0, o_y1 - o_y0))
                gap = block.cols[0] - other.cols[-1]
                if (
                    overlap / span >= 0.6
                    and 0 < gap < 4.0 * max(block.col_pitch, other.col_pitch)
                ):
                    is_side_panel = True
                    break
            if is_side_panel:
                continue
        filtered.append(block)
    blocks = filtered

    if not blocks:
        raise AutoConfigError(
            "Found bubbles, but they did not form a regular answer layout. "
            "Try a sharper photo with the whole sheet in frame."
        )

    # Reading order: top-to-bottom, then left-to-right.
    blocks.sort(
        key=lambda b: (
            round(min(b.rows) / max(1.0, 1.6 * b.row_pitch)),
            b.cols[0],
        )
    )
    return blocks, d


def _options_values(count: int) -> list[str]:
    if count <= MAX_OPTIONS:
        return [chr(ord("A") + i) for i in range(count)]
    return [str(i + 1) for i in range(count)]


def _label_range(prefix: str, start: int, count: int) -> list[str]:
    if count <= 0:
        return []
    if count == 1:
        return [f"{prefix}{start}"]
    if count == 2:
        return [f"{prefix}{start}", f"{prefix}{start + 1}"]
    return [f"{prefix}{start}..{start + count - 1}"]


def detect_template(filename: str, data: bytes) -> dict[str, Any]:
    """Infer a template + config for the OMR sheet shown in ``data``."""
    image = _decode_first_image(filename, data)
    proc_w, proc_h = _processing_dimensions(image.shape)
    warped, cropped = _warp_page(image, proc_w, proc_h, filename)
    candidates, analysis_scale = _detect_bubble_candidates(warped)
    blocks, bubble_px = _extract_blocks(candidates)

    # Final template coordinates are measured on a slightly higher resolution
    # copy of the warped page so bubble boxes comfortably cover the outlines.
    wh, ww = warped.shape[:2]
    page_scale = max(1.0, 1400.0 / float(max(wh, ww)))
    page_w = max(2, int(round(ww * page_scale)))
    page_h = max(2, int(round(wh * page_scale)))

    def to_page(value: float) -> float:
        return value / analysis_scale * page_scale

    bubble_w = max(6, int(round(to_page(bubble_px) * 1.08)))
    bubble_h = bubble_w

    field_blocks: dict[str, Any] = {}
    summary_blocks: list[dict[str, Any]] = []
    question_number = 1
    digit_field_number = 1
    digit_block_number = 1
    mcq_block_number = 1

    def add_field_block(
        name: str,
        kind: str,
        direction: str,
        values: list[str],
        labels: list[str],
        first_x: float,
        first_y: float,
        bubbles_gap: float,
        labels_gap: float,
    ) -> None:
        labels_gap = max(labels_gap, 1.0)
        origin_x = int(round(first_x - bubble_w / 2.0))
        origin_y = int(round(first_y - bubble_h / 2.0))
        # Keep the block strictly inside page bounds (OMRChecker rejects blocks
        # whose end reaches the page width/height).
        fields_span = (
            labels_gap * (len(labels) - 1)
            + (bubble_h if direction == "horizontal" else bubble_w)
        )
        values_span = (
            bubbles_gap * (len(values) - 1)
            + (bubble_w if direction == "horizontal" else bubble_h)
        )
        if direction == "horizontal":
            max_x = int(page_w - 1 - values_span)
            max_y = int(page_h - 1 - fields_span)
        else:
            max_x = int(page_w - 1 - fields_span)
            max_y = int(page_h - 1 - values_span)
        origin_x = max(0, min(origin_x, max(0, max_x)))
        origin_y = max(0, min(origin_y, max(0, max_y)))
        field_blocks[name] = {
            "bubbleValues": values,
            "direction": direction,
            "fieldLabels": labels,
            "origin": [origin_x, origin_y],
            "bubblesGap": round(bubbles_gap, 2),
            "labelsGap": round(labels_gap, 2),
        }
        summary_blocks.append(
            {
                "name": name,
                "kind": kind,
                "fields": len(labels),
                "options": len(values),
            }
        )

    for block in blocks:
        cols = [to_page(c) for c in block.cols]
        rows_corr_pts = [to_page(r) for r in block.rows]
        col_pitch = to_page(block.col_pitch)
        col_diffs = [b - a for a, b in zip(cols, cols[1:]) if b > a]
        if col_diffs:
            col_pitch = float(np.median(col_diffs))
        row_diffs = [b - a for a, b in zip(rows_corr_pts, rows_corr_pts[1:]) if b > a]
        row_pitch = float(np.median(row_diffs)) if row_diffs else to_page(block.row_pitch)

        if block.kind == "digits":
            n_rows = len(rows_corr_pts)
            if n_rows <= 10:
                values = [str(i) for i in range(n_rows)]
            else:
                values = _options_values(n_rows)
            min_support = max(2, int(round(0.25 * n_rows)))
            for ci in range(len(cols)):
                if int(block.occ[:, ci].sum()) < min_support:
                    continue
                col_x = cols[ci]
                # Each digit column is its own narrow block so small residual
                # skew does not accumulate across a wide panel.
                y_actual = [
                    to_page(r_corr + block.slope * block.cols[ci])
                    for r_corr in block.rows
                ]
                add_field_block(
                    name=f"Digits_Block_{digit_block_number}",
                    kind="digits",
                    direction="vertical",
                    values=values,
                    labels=[f"d{digit_field_number}"],
                    first_x=col_x,
                    first_y=y_actual[0],
                    bubbles_gap=row_pitch,
                    labels_gap=row_pitch,
                )
                digit_field_number += 1
                digit_block_number += 1
        else:
            n_rows = len(rows_corr_pts)
            n_cols = len(cols)
            x_center_analysis = float(np.mean(block.cols))
            y_actual = [
                to_page(r_corr + block.slope * x_center_analysis)
                for r_corr in block.rows
            ]
            add_field_block(
                name=f"MCQ_Block_{mcq_block_number}",
                kind="mcq",
                direction="horizontal",
                values=_options_values(n_cols),
                labels=_label_range("q", question_number, n_rows),
                first_x=cols[0],
                first_y=y_actual[0],
                bubbles_gap=col_pitch,
                labels_gap=row_pitch,
            )
            question_number += n_rows
            mcq_block_number += 1

    if not field_blocks:
        raise AutoConfigError(
            "Found bubbles, but could not build a reading layout from them. "
            "Try a sharper photo with the whole sheet in frame."
        )

    pre_processors: list[dict[str, Any]] = []
    if cropped:
        pre_processors.append(
            {"name": "CropPage", "options": {"morphKernel": [10, 10]}}
        )

    template: dict[str, Any] = {
        "pageDimensions": [page_w, page_h],
        "bubbleDimensions": [bubble_w, bubble_h],
        "preProcessors": pre_processors,
        "fieldBlocks": field_blocks,
    }
    config: dict[str, Any] = {
        "dimensions": {
            "processing_width": proc_w,
            "processing_height": proc_h,
        }
    }
    total_fields = digit_field_number - 1 + question_number - 1
    summary = {
        "blocks": summary_blocks,
        "fields": total_fields,
        "block_count": len(summary_blocks),
        "cropped": cropped,
    }
    return {
        "template": template,
        "config": config,
        "summary": summary,
        "preview": _render_preview(warped, template, page_scale),
        "page_scale": page_scale,
    }


def _render_preview(
    warped: np.ndarray, template: dict[str, Any], page_scale: float
) -> str | None:
    """Draw the inferred bubble boxes over the warped sheet as a compact JPEG."""
    try:
        page_w, page_h = template["pageDimensions"]
        page = cv2.resize(warped, (page_w, page_h))
        canvas = cv2.cvtColor(page, cv2.COLOR_GRAY2BGR)
        box_w, box_h = template["bubbleDimensions"]
        for name, block in template["fieldBlocks"].items():
            values = block["bubbleValues"]
            labels = []
            for label in block["fieldLabels"]:
                if ".." in label:
                    prefix, rng = label.split("..", 1)
                    import re

                    match = re.match(r"^(.*?)(\d+)$", prefix)
                    if match:
                        pfx, start = match.group(1), int(match.group(2))
                        labels.extend([f"{pfx}{n}" for n in range(start, int(rng) + 1)])
                        continue
                labels.append(label)
            ox, oy = block["origin"]
            direction = block["direction"]
            for fi in range(len(labels)):
                for vi in range(len(values)):
                    if direction == "horizontal":
                        x = ox + vi * block["bubblesGap"]
                        y = oy + fi * block["labelsGap"]
                    else:
                        x = ox + fi * block["labelsGap"]
                        y = oy + vi * block["bubblesGap"]
                    cv2.rectangle(
                        canvas,
                        (int(round(x)), int(round(y))),
                        (int(round(x + box_w)), int(round(y + box_h))),
                        (40, 140, 40),
                        2,
                    )
        # Shrink for quick display on a phone.
        longest = max(page_w, page_h)
        if longest > 900:
            shrink = 900.0 / longest
            canvas = cv2.resize(
                canvas,
                (int(round(page_w * shrink)), int(round(page_h * shrink))),
                interpolation=cv2.INTER_AREA,
            )
        ok, buffer = cv2.imencode(
            ".jpg", canvas, [int(cv2.IMWRITE_JPEG_QUALITY), 82]
        )
        if not ok:
            return None
        return "data:image/jpeg;base64," + base64.b64encode(buffer.tobytes()).decode("ascii")
    except Exception:
        return None
