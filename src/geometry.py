"""
geometry.py

Finds the position of each light by combining two devices:

    capture camera      knows the direction of a light, but not its distance
    camera rig (depth)  knows where surfaces are, but not which are lights

The camera rig delivers a depth snapshot from its start position. The depth map
becomes a cloud of 3D points in the stage frame. For each light, a line is drawn
from the capture camera in the measured direction. The first group of points
along this line is the housing of the light: the capture camera sees the glowing
face directly, so no other object can stand in between.

Snapshot format (NumPy .npz, sent by scene_snapshot.py on the camera rig)
------------------------------------------------------------------------
    depth_mm        frames x height x width, uint16, distance along the optical
                    axis in millimetres, 0 = no reliable depth
    intrinsics      fx, fy, cx, cy in pixels of this depth map
    translation_mm  frames x 3, position of the depth camera
    orientation     frames x 4, quaternion x, y, z, w
    capture_ns      frames, capture times

Position and orientation use a right-handed frame with Y up (X right, Z towards
the viewer), measured from the start position of the rig and the floor.
"""

import io
import urllib.error
import urllib.request
from dataclasses import dataclass
from pathlib import Path

import numpy as np

from common import NodeError, angle_deg, normalise, rotation_matrix

# Largest accepted movement of the rig during one snapshot, in metres.
MAX_MOVEMENT_M = 0.02

# From right-handed Y-up axes (X right, Y up, Z back) to stage axes
# (X forward, Y right, Z up).
STAGE_FROM_RIG = np.array([[0.0, 0.0, -1.0], [1.0, 0.0, 0.0], [0.0, 1.0, 0.0]])


@dataclass
class Location:
    distance: float  # from the probe to the light, metres
    position: np.ndarray  # stage frame, metres
    source: str  # "scan" or "ceiling"
    points: int  # number of scan points used
    spread: float | None  # range of the used distances, metres


def request_snapshot(rig_config):
    """Fetches a depth snapshot from the camera rig."""
    url = "http://{host}:{port}/snapshot?frames={frames}".format(**rig_config)
    try:
        with urllib.request.urlopen(url, timeout=rig_config["timeout_s"]) as reply:
            data = reply.read()
    except urllib.error.HTTPError as error:
        detail = error.read().decode(errors="replace").strip()
        raise NodeError(f"The camera rig refused the snapshot: {detail}") from None
    except OSError as error:
        raise NodeError(
            f"No answer from the camera rig at {url} ({error}). "
            "Check that the rig software is running."
        ) from None
    try:
        with np.load(io.BytesIO(data), allow_pickle=False) as archive:
            return {name: archive[name] for name in archive.files}
    except (ValueError, OSError) as error:
        raise NodeError(f"The camera rig sent an unreadable snapshot: {error}") from None


def snapshot_to_points(snapshot, studio, settings):
    """Converts a snapshot into points in the stage frame. The median over all
    frames reduces depth noise and removes single wrong values."""
    translations = np.asarray(snapshot["translation_mm"], dtype=float) / 1000.0
    movement = float(np.ptp(translations, axis=0).max())
    if movement > MAX_MOVEMENT_M:
        raise NodeError(
            f"The camera rig moved {100 * movement:.1f} cm during the scan. "
            "Keep it still and repeat the scan."
        )

    depth = np.asarray(snapshot["depth_mm"]).astype(np.float32) / 1000.0
    depth[depth == 0] = np.nan
    enough = np.isfinite(depth).sum(axis=0) * 2 >= len(depth)
    rows, columns = np.nonzero(enough)
    z = np.nanmedian(depth[:, rows, columns], axis=0).astype(float)
    near = z <= settings["max_distance_m"]
    rows, columns, z = rows[near], columns[near], z[near]
    if z.size == 0:
        raise NodeError("The snapshot contains no reliable depth.")

    fx, fy, cx, cy = np.asarray(snapshot["intrinsics"], dtype=float)
    # Camera axes of the right-handed Y-up frame: X right, Y up, Z backwards.
    camera_points = np.stack([(columns - cx) / fx * z, -(rows - cy) / fy * z, -z], axis=1)
    rotation = quaternion_matrix(np.asarray(snapshot["orientation"], dtype=float)[0])
    rig_points = camera_points @ rotation.T + translations.mean(axis=0)

    offset = studio["tracking_to_stage"]
    turn = rotation_matrix(offset["yaw_deg"], 0.0, 0.0)
    points = rig_points @ STAGE_FROM_RIG.T @ turn.T + np.array(offset["translation_m"])
    return thin_out(points, settings["voxel_m"])


def quaternion_matrix(quaternion):
    x, y, z, w = normalise(quaternion)
    return np.array(
        [
            [1 - 2 * (y * y + z * z), 2 * (x * y - z * w), 2 * (x * z + y * w)],
            [2 * (x * y + z * w), 1 - 2 * (x * x + z * z), 2 * (y * z - x * w)],
            [2 * (x * z - y * w), 2 * (y * z + x * w), 1 - 2 * (x * x + y * y)],
        ]
    )


def thin_out(points, voxel):
    """Keeps one point per cube with the given edge length. Near surfaces have
    far more depth pixels than distant ones; this evens the density out."""
    keys = np.floor(points / voxel).astype(np.int64)
    _, keep = np.unique(keys, axis=0, return_index=True)
    return points[np.sort(keep)].astype(np.float32)


def save_points(path, points):
    path = Path(path)
    path.parent.mkdir(parents=True, exist_ok=True)
    temporary = path.with_name("writing_" + path.name)
    np.savez_compressed(temporary, points=points)
    temporary.replace(path)


def load_points(path):
    if not Path(path).is_file():
        return None
    with np.load(path) as archive:
        return archive["points"]


def locate(direction, angular_radius_deg, probe_position, points, studio, settings):
    """Returns the Location of a light, or None if it cannot be determined."""
    if points is not None:
        # First only the area of the face itself, then with a margin around it:
        # the edges of a housing often have better depth than its middle.
        for margin in (0.0, settings["search_margin_deg"]):
            found = _first_group(
                direction, angular_radius_deg + margin, probe_position, points, settings
            )
            if found is not None:
                return found
    return _on_ceiling(direction, probe_position, studio, settings)


def _first_group(direction, radius_deg, probe_position, points, settings):
    offsets = points - probe_position
    distances = np.linalg.norm(offsets, axis=1)
    in_range = (distances >= settings["min_distance_m"]) & (
        distances <= settings["max_distance_m"]
    )
    offsets, distances = offsets[in_range], distances[in_range]
    near_line = angle_deg(offsets / distances[:, None], direction) <= radius_deg
    distances = np.sort(distances[near_line])
    needed = int(settings["min_points"])
    if distances.size < needed:
        return None

    # The first stretch of the line that holds enough points within the depth
    # of one fixture. Single wrong points in front of it are skipped.
    starts = distances[: distances.size - needed + 1]
    ends = distances[needed - 1 :]
    dense = np.nonzero(ends - starts <= settings["cluster_depth_m"])[0]
    if dense.size == 0:
        return None
    start = distances[dense[0]]
    group = distances[(distances >= start) & (distances <= start + settings["cluster_depth_m"])]

    # The rig sees the back of the housing, the light leaves at the front.
    distance = float(np.median(group)) - settings["housing_depth_m"]
    distance = max(distance, settings["min_distance_m"])
    return Location(
        distance=distance,
        position=probe_position + distance * np.asarray(direction),
        source="scan",
        points=int(group.size),
        spread=float(np.ptp(group)),
    )


def _on_ceiling(direction, probe_position, studio, settings):
    """Fallback for lights above the view of the depth camera: the point where
    the line meets the ceiling, if its height is known."""
    height = studio.get("ceiling_height_m")
    if height is None:
        return None
    elevation = np.degrees(np.arcsin(np.clip(direction[2], -1.0, 1.0)))
    if elevation < studio.get("ceiling_min_elevation_deg", 30):
        return None
    distance = float((height - probe_position[2]) / direction[2])
    if not settings["min_distance_m"] <= distance <= settings["max_distance_m"]:
        return None
    return Location(
        distance=distance,
        position=probe_position + distance * np.asarray(direction),
        source="ceiling",
        points=0,
        spread=None,
    )
