"""
detect_lights.py

Finds the light sources in the HDR fisheye image and measures them.

Method
------
1. The brightness threshold is lowered step by step, starting at the brightest
   pixel. A bright spot that appears separately becomes a candidate.
2. When two candidates grow together, the weaker one is kept only if it is
   clearly brighter than the point where they meet ("prominence"). The single
   LEDs of a panel therefore become one light, while two lamps next to each
   other stay separate.
3. The face of a light is the connected area above a fraction of its peak
   ("edge_fraction").
4. Candidates that are too small or contribute too little light are rejected.
   They are listed in the report with the reason.

No distance is needed here, so sizes are angles. geometry.py adds the distance.
"""

from dataclasses import dataclass, field

import cv2
import numpy as np

from common import luminance, normalise, view_axes

# Factor between two brightness thresholds.
LEVEL_STEP = 1.5

# Smallest connected area that can become a candidate, in pixels.
MIN_CANDIDATE_PIXELS = 4

# A face counts as round if it fills less of its enclosing rectangle than this.
# A circle fills 79 %, an octagon 83 %, a rectangle 100 %.
ROUND_MAX_FILL = 0.88
ROUND_MAX_ASPECT = 1.3


@dataclass
class Detection:
    direction: np.ndarray  # stage direction from the probe to the face centre
    region: np.ndarray  # H x W bool, pixels of the face
    pixel: tuple  # x, y of the face centre
    tangent_size: tuple  # width and height at a distance of 1 (long side first)
    size_deg: tuple  # the same as angles
    roll_deg: float  # angle of the long side above the horizontal
    shape: str  # "round" or "rectangular"
    radiance: np.ndarray  # mean light value of the face, linear RGB
    irradiance: np.ndarray  # light arriving at the probe from this source, RGB
    share: float  # part of all light arriving at the probe
    clipped: bool  # brighter than the shortest exposure can measure
    outline: np.ndarray  # N x 2, pixels along the edge of the face
    corners: np.ndarray | None  # 4 x 2, or None without four clear corners
    notes: list = field(default_factory=list)


@dataclass
class DetectionResult:
    lights: list
    rejected: list  # dictionaries with pixel position and reason
    ambient_luminance: float  # median luminance of the visible room
    threshold: float


def detect_lights(rgb, clipped, usable, solid_angle, lens, rotation, settings):
    """Returns the DetectionResult of an HDR fisheye image.

    usable     pixels inside the field of view and outside the masked areas
    rotation   matrix from camera to stage directions
    settings   "detection" section of detection.json
    """
    bright = luminance(rgb)
    ambient = weighted_median(bright[usable], solid_angle[usable])
    smooth = cv2.GaussianBlur(np.where(usable, bright, 0.0).astype(np.float32), (0, 0), 1.0)
    smooth[~usable] = 0.0
    peak = float(smooth.max())
    threshold = max(settings["min_contrast"] * ambient, settings["min_fraction_of_peak"] * peak)
    if peak <= threshold or peak <= 0.0:
        return DetectionResult([], [], ambient, threshold)

    seeds = _find_seeds(smooth, peak, threshold, settings["prominence"])

    total = float((bright * solid_angle)[usable].sum())
    lights, rejected = [], []
    for seed_x, seed_y, seed_peak in seeds:
        level = max(settings["edge_fraction"] * seed_peak, threshold)
        region = _region_at(smooth, level, seed_x, seed_y)
        light = _measure(region, rgb, clipped, solid_angle, total, lens, rotation)
        reason = None
        if light.share < settings["min_share"]:
            reason = f"share of the light {100 * light.share:.2f} % is below min_share"
        elif light.size_deg[0] < settings["min_size_deg"]:
            reason = f"size {light.size_deg[0]:.2f} deg is below min_size_deg"
        if reason is None:
            lights.append(light)
        else:
            rejected.append({"pixel": light.pixel, "reason": reason})

    lights.sort(key=lambda light: light.share, reverse=True)
    for light in lights[settings["max_lights"] :]:
        rejected.append({"pixel": light.pixel, "reason": "more lights than max_lights"})
    return DetectionResult(lights[: settings["max_lights"]], rejected, ambient, threshold)


def _find_seeds(image, peak, threshold, prominence):
    """Returns (x, y, peak) of every separate bright spot."""
    seeds = []
    level = peak / LEVEL_STEP
    while True:
        level = max(level, threshold)
        count, labels, stats, _ = cv2.connectedComponentsWithStats(
            (image >= level).astype(np.uint8), connectivity=8
        )
        owners = {}
        for seed in seeds:
            owners.setdefault(int(labels[seed[1], seed[0]]), []).append(seed)
        seeds = []
        for group in owners.values():
            group.sort(key=lambda seed: seed[2], reverse=True)
            seeds += group[:1] + [s for s in group[1:] if s[2] >= prominence * level]
        for label in range(1, count):
            if label in owners or stats[label, cv2.CC_STAT_AREA] < MIN_CANDIDATE_PIXELS:
                continue
            x, y, width, height = stats[label, :4]
            window = np.where(
                labels[y : y + height, x : x + width] == label,
                image[y : y + height, x : x + width],
                0.0,
            )
            row, column = np.unravel_index(int(window.argmax()), window.shape)
            seeds.append((int(x + column), int(y + row), float(window[row, column])))
        if level <= threshold:
            return seeds
        level /= LEVEL_STEP


def _region_at(image, level, x, y):
    """Connected area above a level that contains a pixel, without holes."""
    _, labels = cv2.connectedComponents((image >= level).astype(np.uint8), connectivity=8)
    region = (labels == labels[y, x]).astype(np.uint8)
    contours, _ = cv2.findContours(region, cv2.RETR_EXTERNAL, cv2.CHAIN_APPROX_NONE)
    filled = np.zeros_like(region)
    cv2.drawContours(filled, contours, -1, 1, thickness=cv2.FILLED)
    return filled > 0


def _measure(region, rgb, clipped, solid_angle, total, lens, rotation):
    ys, xs = np.nonzero(region)
    weights = solid_angle[ys, xs].astype(float)
    values = rgb[ys, xs].astype(float)
    irradiance = weights @ values
    radiance = irradiance / weights.sum()

    directions = lens.directions(xs, ys) @ rotation.T
    centre = normalise(weights @ directions)
    x, y, _ = lens.pixels(centre @ rotation)

    # Outline of the face on a plane at distance 1, seen from the probe.
    contours, _ = cv2.findContours(
        region.astype(np.uint8), cv2.RETR_EXTERNAL, cv2.CHAIN_APPROX_NONE
    )
    outline = max(contours, key=len).reshape(-1, 2)
    horizontal, upward = view_axes(centre)
    rays = lens.directions(outline[:, 0], outline[:, 1]) @ rotation.T
    depth = np.maximum(rays @ centre, 1e-3)
    plane = np.stack([rays @ horizontal / depth, rays @ upward / depth], axis=1)
    # The outline runs through pixel centres, so half a pixel is missing on
    # each side.
    pixel = np.sqrt(np.median(weights))
    corners = cv2.boxPoints(cv2.minAreaRect(plane.astype(np.float32)))
    sides = corners[1] - corners[0], corners[2] - corners[1]
    long_side, short_side = sorted(sides, key=np.linalg.norm, reverse=True)
    width = float(np.linalg.norm(long_side)) + pixel
    height = float(np.linalg.norm(short_side)) + pixel
    roll = np.degrees(np.arctan2(long_side[1], long_side[0]))
    roll = (roll + 90.0) % 180.0 - 90.0

    area = float((weights / np.maximum(directions[:, :] @ centre, 1e-3) ** 3).sum())
    fill = area / (width * height)
    is_round = fill < ROUND_MAX_FILL and width / height < ROUND_MAX_ASPECT

    return Detection(
        direction=centre,
        region=region,
        pixel=(round(float(x), 1), round(float(y), 1)),
        tangent_size=(width, height),
        size_deg=tuple(float(np.degrees(2 * np.arctan(side / 2))) for side in (width, height)),
        roll_deg=0.0 if is_round else float(roll),
        shape="round" if is_round else "rectangular",
        radiance=radiance,
        irradiance=irradiance,
        share=float(luminance(irradiance)) / total if total > 0 else 0.0,
        clipped=bool(clipped[region].any()),
        outline=_outer_edge(outline, (float(x), float(y))),
        corners=_four_corners(outline, (float(x), float(y))),
    )


def _outer_edge(outline, centre):
    """The outline runs through the centres of the edge pixels. This moves it
    outwards by half a pixel."""
    offsets = outline - np.array(centre)
    length = np.maximum(np.linalg.norm(offsets, axis=1, keepdims=True), 1e-6)
    return outline + 0.5 * offsets / length


def _four_corners(outline, centre):
    """Corners of a face with four straight sides, or None. The outline is
    simplified until four corners remain, and is accepted if they enclose the
    same area."""
    contour = outline.astype(np.int32).reshape(-1, 1, 2)
    length, area = cv2.arcLength(contour, True), cv2.contourArea(contour)
    if area < 60:
        return None
    for tolerance in np.linspace(0.02, 0.12, 21):
        corners = cv2.approxPolyDP(contour, tolerance * length, True)
        if len(corners) == 4:
            similar = 0.88 <= cv2.contourArea(corners) / area <= 1.12
            return _outer_edge(corners.reshape(4, 2), centre) if similar else None
        if len(corners) < 4:
            return None
    return None


def weighted_median(values, weights):
    if values.size == 0:
        return 0.0
    order = np.argsort(values)
    cumulative = np.cumsum(weights[order], dtype=float)
    return float(values[order][np.searchsorted(cumulative, cumulative[-1] / 2.0)])
