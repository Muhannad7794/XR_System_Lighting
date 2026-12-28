"""
lens_model.py

Relation between a pixel of the fisheye image and a direction in space.

A fisheye lens maps the angle theta from the optical axis to a distance r from
the image centre. The formula depends on the lens design and is selected with
"projection" in config/lens.json:

    equidistant     r = f * theta
    equisolid       r = 2 * f * sin(theta / 2)
    stereographic   r = 2 * f * tan(theta / 2)
    orthographic    r = f * sin(theta)

The focal length f in pixels follows from the diameter of the image circle and
the field of view.

Camera directions have three components: forward (optical axis), right and up.
"""

import numpy as np

from common import NodeError

# For each projection: r(theta), theta(r) and dr/dtheta, all for f = 1.
PROJECTIONS = {
    "equidistant": (
        lambda t: t,
        lambda r: r,
        lambda t: np.ones_like(t),
    ),
    "equisolid": (
        lambda t: 2.0 * np.sin(t / 2.0),
        lambda r: 2.0 * np.arcsin(np.clip(r / 2.0, 0.0, 1.0)),
        lambda t: np.cos(t / 2.0),
    ),
    "stereographic": (
        lambda t: 2.0 * np.tan(t / 2.0),
        lambda r: 2.0 * np.arctan(r / 2.0),
        lambda t: 1.0 / np.cos(t / 2.0) ** 2,
    ),
    "orthographic": (
        lambda t: np.sin(np.minimum(t, np.pi / 2.0)),
        lambda r: np.arcsin(np.clip(r, 0.0, 1.0)),
        lambda t: np.maximum(np.cos(t), 1e-3),
    ),
}


class FisheyeLens:
    """Lens model for an image that is `binning` times smaller than the sensor
    (2 for the output of decode_raw.py)."""

    def __init__(self, lens_config, binning=2):
        name = lens_config["projection"]
        if name not in PROJECTIONS:
            raise NodeError(f"Unknown projection '{name}' in lens.json.")
        self._radius_of, self._angle_of, self._slope_of = PROJECTIONS[name]
        # Pixel coordinates refer to pixel centres, hence the shift by 0.5.
        self.centre = (np.array(lens_config["centre_px"], dtype=float) + 0.5) / binning - 0.5
        half_view = np.radians(lens_config["field_of_view_deg"] / 2.0)
        circle_radius = lens_config["image_circle_diameter_px"] / 2.0 / binning
        self.focal_px = circle_radius / float(self._radius_of(np.float64(half_view)))
        usable = lens_config.get("usable_field_of_view_deg", lens_config["field_of_view_deg"])
        self.max_angle = np.radians(usable / 2.0)

    def directions(self, x, y):
        """Camera directions (unit vectors) of pixel positions."""
        dx = np.asarray(x, dtype=float) - self.centre[0]
        dy = np.asarray(y, dtype=float) - self.centre[1]
        radius = np.hypot(dx, dy)
        theta = self._angle_of(radius / self.focal_px)
        scale = np.sin(theta) / np.where(radius > 0, radius, 1.0)
        # Image y points down, the up component points up.
        return np.stack([np.cos(theta), dx * scale, -dy * scale], axis=-1)

    def pixels(self, directions):
        """Pixel positions of camera directions, and whether each direction is
        inside the usable field of view."""
        directions = np.asarray(directions, dtype=float)
        side = np.hypot(directions[..., 1], directions[..., 2])
        theta = np.arctan2(side, directions[..., 0])
        inside = theta <= self.max_angle
        radius = self.focal_px * self._radius_of(np.minimum(theta, np.radians(170.0)))
        scale = radius / np.where(side > 0, side, 1.0)
        x = self.centre[0] + directions[..., 1] * scale
        y = self.centre[1] - directions[..., 2] * scale
        return x, y, inside

    def pixel_maps(self, shape):
        """For an image of the given (height, width): the mask of usable pixels
        and the solid angle covered by each pixel in steradian."""
        y, x = np.mgrid[0 : shape[0], 0 : shape[1]]
        radius = np.hypot(x - self.centre[0], y - self.centre[1])
        theta = self._angle_of(radius / self.focal_px)
        usable = (radius <= self.focal_px * self._radius_of(np.float64(self.max_angle)))
        slope = np.maximum(self._slope_of(theta), 1e-6)
        # Solid angle per area: sin(theta) dtheta dphi / (r dr dphi).
        with np.errstate(invalid="ignore", divide="ignore"):
            solid_angle = np.sin(theta) / (radius * self.focal_px * slope)
        solid_angle = np.where(radius < 0.5, 1.0 / self.focal_px**2, solid_angle)
        return usable, np.where(usable, solid_angle, 0.0).astype(np.float32)

    def pixels_per_degree(self):
        """Image scale at the centre of the image."""
        return self.focal_px * np.radians(1.0)
