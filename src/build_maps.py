"""
build_maps.py

Mask of the areas that do not belong to the lighting, and the panoramic maps for
the ambient light.

Layout of the maps
------------------
Equirectangular, width = 2 x height, linear RGB:

    columns  yaw from -180 degrees (left edge) to +180 degrees (right edge);
             the centre column looks forward (+X), to its right follows +Y
    rows     from straight up (top edge) to straight down (bottom edge)

Two maps are produced: the environment map with everything the camera saw, and
the sky map without the lights that are published separately. Using the first
one together with the light list would light the scene twice.
"""

import cv2
import numpy as np

from common import NodeError, log, normalise
from detect_lights import weighted_median

# The maps are first computed at this multiple of their size and then averaged,
# so that small bright areas keep their energy.
SUPERSAMPLING = 3

# Points per edge of a masked area. Straight edges are curved in a fisheye image.
EDGE_POINTS = 60


def mask_areas(shape, lens, config):
    """Mask of all pixels to ignore (True = ignore).

    Two sources are combined: areas given by their corners in the stage frame
    (studio.json), which follow automatically when the probe pose changes, and an
    optional hand-painted mask.png of the size of the preview image (black =
    ignore).
    """
    mask = np.zeros(shape, dtype=np.uint8)
    if config.pose_calibrated:
        for area in config.studio.get("masked_areas", []):
            mask |= _project_area(area, shape, lens, config)
    elif config.studio.get("masked_areas"):
        log("  masked areas are skipped until the probe pose is calibrated")

    painted_path = config.studio_dir / "mask.png"
    if painted_path.is_file():
        painted = cv2.imread(str(painted_path), cv2.IMREAD_GRAYSCALE)
        if painted is None or painted.shape != tuple(shape):
            raise NodeError(
                f"{painted_path} must be an image of {shape[1]} x {shape[0]} pixels, "
                "the size of preview.jpg."
            )
        mask |= (painted < 128).astype(np.uint8)
    return mask > 0


def _project_area(area, shape, lens, config):
    corners = np.array(area["corners_m"], dtype=float)
    following = np.roll(corners, -1, axis=0)
    steps = np.linspace(0.0, 1.0, EDGE_POINTS, endpoint=False)[:, None]
    outline = np.concatenate([a + (b - a) * steps for a, b in zip(corners, following)])
    directions = normalise(outline - config.probe_position) @ config.probe_rotation
    x, y, inside = lens.pixels(directions)
    mask = np.zeros(shape, dtype=np.uint8)
    if not inside.any():
        return mask
    polygon = np.round(np.stack([x, y], axis=1)).astype(np.int32)
    cv2.fillPoly(mask, [polygon], 1)
    margin = int(round(area.get("margin_deg", 0.0) * lens.pixels_per_degree()))
    if margin > 0:
        kernel = cv2.getStructuringElement(cv2.MORPH_ELLIPSE, (2 * margin + 1,) * 2)
        mask = cv2.dilate(mask, kernel)
    return mask


def remove_lights(rgb, lights, usable, margin_px):
    """Replaces each light and the glow around it by the median colour of a ring
    around it."""
    result = rgb.copy()
    if not lights:
        return result
    ellipse = cv2.MORPH_ELLIPSE
    inner = cv2.getStructuringElement(ellipse, (2 * margin_px + 1,) * 2)
    grown = [cv2.dilate(light.region.astype(np.uint8), inner) > 0 for light in lights]
    all_lights = np.any(grown, axis=0)
    outer = cv2.getStructuringElement(ellipse, (4 * margin_px + 1,) * 2)
    for light, area in zip(lights, grown):
        ring = cv2.dilate(light.region.astype(np.uint8), outer) > 0
        ring &= usable & ~all_lights
        result[area] = np.median(rgb[ring], axis=0) if ring.any() else 0.0
    return result


def ambient_colour(rgb, usable, solid_angle):
    """Median colour of the visible room."""
    return np.array(
        [weighted_median(rgb[:, :, c][usable], solid_angle[usable]) for c in range(3)],
        dtype=np.float32,
    )


def panorama(rgb, usable, masked, lens, rotation, width, fill):
    """Unwraps a fisheye image into an equirectangular map.

    Masked areas become black, because the light they emit is not part of the
    room. Directions the camera cannot see receive the colour `fill`.
    """
    height = width // 2
    big_width, big_height = width * SUPERSAMPLING, height * SUPERSAMPLING
    yaw = ((np.arange(big_width) + 0.5) / big_width - 0.5) * 2.0 * np.pi
    pitch = (0.5 - (np.arange(big_height) + 0.5) / big_height) * np.pi
    yaw, pitch = np.meshgrid(yaw, pitch)
    directions = np.stack(
        [np.cos(pitch) * np.cos(yaw), np.cos(pitch) * np.sin(yaw), np.sin(pitch)], axis=-1
    )
    x, y, inside = lens.pixels(directions @ rotation)
    x, y = x.astype(np.float32), y.astype(np.float32)

    source = np.where(masked[:, :, None], 0.0, rgb).astype(np.float32)
    seen = inside & (cv2.remap(usable.astype(np.float32), x, y, cv2.INTER_NEAREST) > 0.5)
    in_mask = inside & (cv2.remap(masked.astype(np.float32), x, y, cv2.INTER_NEAREST) > 0.5)
    values = cv2.remap(source, x, y, cv2.INTER_LINEAR, borderMode=cv2.BORDER_REPLICATE)
    values[~(seen | in_mask)] = fill
    return cv2.resize(values, (width, height), interpolation=cv2.INTER_AREA)
