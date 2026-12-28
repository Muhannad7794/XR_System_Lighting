"""
common.py

Paths, configuration, rotations and colour helpers shared by all modules of
the lighting node.

Stage frame
-----------
Every position and direction published by the node uses the stage frame:

    origin  the stage origin (the start position of the camera rig, on the floor)
    X       forward, from the origin towards the back of the stage
    Y       to the right
    Z       up
    unit    metres

Its direction is the one the camera rig faces when its software is started, the
same as for the camera tracking in the renderer. Positions in studio.json are
measured parallel to the walls instead. Every scan measures the angle between
the two (see room_turn in geometry.py), so the rig can be restarted freely.

The axes match Unreal Engine (left-handed, Z up), so a position only has to be
multiplied by 100 to become Unreal Engine centimetres.

Rotations use yaw, pitch and roll in degrees with the signs of Unreal Engine:
yaw turns to the right, pitch looks up, roll tilts clockwise as seen from
behind. With all three at zero, a device looks along +X with its top along +Z.
"""

import json
import os
from datetime import datetime, timezone
from pathlib import Path

import numpy as np

ROOT = Path(__file__).resolve().parent.parent
CONFIG_DIR = Path(os.environ.get("LIGHT_NODE_CONFIG", ROOT / "config"))
DATA_DIR = Path(os.environ.get("LIGHT_NODE_DATA", ROOT / "data"))

# Linear sRGB / Rec. 709 (the working colour space of Unreal Engine) to CIE XYZ.
XYZ_FROM_RGB = np.array(
    [
        [0.4124564, 0.3575761, 0.1804375],
        [0.2126729, 0.7151522, 0.0721750],
        [0.0193339, 0.1191920, 0.9503041],
    ]
)
LUMINANCE_WEIGHTS = XYZ_FROM_RGB[1].astype(np.float32)


class NodeError(RuntimeError):
    """A failure with a message that is meant for the operator."""


def log(message):
    print(f"[{datetime.now().strftime('%H:%M:%S')}] {message}", flush=True)


def utc_now():
    return datetime.now(timezone.utc).isoformat(timespec="seconds")


def read_json(path):
    try:
        with open(path, "r", encoding="utf-8") as handle:
            return json.load(handle)
    except FileNotFoundError:
        raise NodeError(f"Missing file: {path}") from None
    except json.JSONDecodeError as error:
        raise NodeError(f"Invalid JSON in {path}: {error}") from None


def write_json(path, data):
    """Writes a JSON file in one step, so that a reader never sees a partly
    written file."""
    path = Path(path)
    path.parent.mkdir(parents=True, exist_ok=True)
    temporary = path.with_name(path.name + ".tmp")
    with open(temporary, "w", encoding="utf-8") as handle:
        json.dump(data, handle, indent=2, allow_nan=False)
        handle.write("\n")
    os.replace(temporary, path)


class Config:
    """All configuration files of the node.

    The files are read again for every job, so changes take effect at the next
    capture or scan without a restart. Only the network port needs a restart.
    """

    def __init__(self, studio=None):
        self.node = read_json(CONFIG_DIR / "node.json")
        self.camera = read_json(CONFIG_DIR / "camera.json")
        self.lens = read_json(CONFIG_DIR / "lens.json")
        tuning = read_json(CONFIG_DIR / "detection.json")
        self.detection = tuning["detection"]
        self.geometry = tuning["geometry"]
        self.classification = tuning["classification"]
        self.tracking = tuning["tracking"]
        self.studio_name = studio or self.node["studio"]
        self.studio_dir = CONFIG_DIR / "studios" / self.studio_name
        self.studio = read_json(self.studio_dir / "studio.json")

        # Angle between the room and the stage frame, set from the last scan.
        self.room_turn_deg = 0.0

        if self.detection["edge_fraction"] * self.detection["prominence"] <= 1.0:
            raise NodeError(
                "detection.json: edge_fraction must be larger than 1 / prominence, "
                "otherwise the areas of two neighbouring lights can overlap."
            )

    @property
    def pose_calibrated(self):
        probe = self.studio["probe"]
        return probe["position_m"] is not None and all(
            probe[key] is not None for key in ("yaw_deg", "pitch_deg", "roll_deg")
        )

    @property
    def probe_position(self):
        """Position of the capture camera in the stage frame. Zero until the
        pose has been calibrated."""
        if not self.pose_calibrated:
            return np.zeros(3)
        return self.from_room(self.studio["probe"]["position_m"])

    @property
    def probe_rotation(self):
        """Matrix that turns camera directions into stage directions. Identity
        until the pose has been calibrated."""
        if not self.pose_calibrated:
            return np.eye(3)
        probe = self.studio["probe"]
        return rotation_matrix(
            probe["yaw_deg"] + self.room_turn_deg, probe["pitch_deg"], probe["roll_deg"]
        )

    def from_room(self, positions):
        """Turns positions of studio.json, measured parallel to the walls, into
        the stage frame, which follows the start direction of the camera rig."""
        turn = rotation_matrix(self.room_turn_deg, 0.0, 0.0)
        return np.asarray(positions, dtype=float) @ turn.T


def rotation_matrix(yaw_deg, pitch_deg, roll_deg):
    """Rotation matrix whose columns are the forward, right and up axes of the
    rotated device (the FRotationMatrix convention of Unreal Engine)."""
    yaw, pitch, roll = np.radians([yaw_deg, pitch_deg, roll_deg])
    cy, sy = np.cos(yaw), np.sin(yaw)
    cp, sp = np.cos(pitch), np.sin(pitch)
    cr, sr = np.cos(roll), np.sin(roll)
    forward = [cp * cy, cp * sy, sp]
    right = [sr * sp * cy - cr * sy, sr * sp * sy + cr * cy, -sr * cp]
    up = [-(cr * sp * cy + sr * sy), cy * sr - cr * sp * sy, cr * cp]
    return np.array([forward, right, up]).T


def rotation_angles(matrix):
    """Inverse of rotation_matrix(): returns yaw, pitch and roll in degrees."""
    forward, right, up = np.asarray(matrix).T
    pitch = np.arctan2(forward[2], np.hypot(forward[0], forward[1]))
    yaw = np.arctan2(forward[1], forward[0])
    roll = np.arctan2(-right[2], up[2])
    return tuple(float(np.degrees(angle)) for angle in (yaw, pitch, roll))


def normalise(vector):
    vector = np.asarray(vector, dtype=float)
    return vector / np.linalg.norm(vector, axis=-1, keepdims=True)


def angle_deg(a, b):
    """Angle between two unit vectors, or between rows of unit vectors."""
    # The chord length stays accurate for very small angles, unlike arccos.
    chord = np.linalg.norm(np.asarray(a) - np.asarray(b), axis=-1)
    return np.degrees(2.0 * np.arcsin(np.clip(chord / 2.0, 0.0, 1.0)))


def view_axes(direction):
    """Horizontal (to the right) and upward axis of the plane seen when looking
    along a direction in the stage frame."""
    direction = normalise(direction)
    horizontal = np.array([-direction[1], direction[0], 0.0])
    if np.linalg.norm(horizontal) < 1e-6:  # looking straight up or down
        horizontal = np.array([0.0, 1.0, 0.0])
    horizontal = normalise(horizontal)
    upward = np.array([0.0, 0.0, 1.0]) - direction[2] * direction
    if np.linalg.norm(upward) < 1e-6:
        upward = np.array([1.0, 0.0, 0.0])
    return horizontal, normalise(upward)


def luminance(rgb):
    return np.asarray(rgb) @ LUMINANCE_WEIGHTS


def colour_temperature(rgb):
    """Correlated colour temperature in kelvin from linear RGB, with the
    approximation of McCamy (1992). Returns None outside its valid range or
    for colours that are not close to white."""
    x, y, z = XYZ_FROM_RGB @ np.asarray(rgb, dtype=float)
    total = x + y + z
    if total <= 0:
        return None
    cx, cy = x / total, y / total
    if abs(0.1858 - cy) < 1e-6:
        return None
    n = (cx - 0.3320) / (0.1858 - cy)
    kelvin = 449.0 * n**3 + 3525.0 * n**2 + 6823.3 * n + 5520.33
    return round(float(kelvin)) if 2000.0 <= kelvin <= 12500.0 else None


def rounded(values, digits=4):
    """Rounds a number or array for JSON output."""
    if values is None:
        return None
    array = np.asarray(values, dtype=float)
    if array.ndim == 0:
        return round(float(array), digits)
    return [rounded(value, digits) for value in array]


def significant(values, digits=5):
    """Rounds to significant digits. Used for light values, which span many
    orders of magnitude."""
    if values is None:
        return None
    array = np.asarray(values, dtype=float)
    if array.ndim == 0:
        return float(f"{float(array):.{digits}g}")
    return [significant(value, digits) for value in array]
