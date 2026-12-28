"""
geometry.py

Finds the position, tilt and real size of each light by combining two devices:

    capture camera      knows the direction and outline of a light, not its distance
    camera rig (depth)  knows where surfaces are, but not which are lights

The camera rig delivers depth maps, which become a cloud of 3D points in the
stage frame. For each light:

1. The scan points inside its outline, as seen from the capture camera, are
   sorted by distance. The nearest connected group belongs to the fixture: the
   capture camera sees the glowing face directly, so nothing else can stand in
   between. Points of the ceiling are left out.
2. A plane is fitted to these points. It gives the tilt of the face. The plane
   is accepted only if the outline, projected onto it, has right angles like the
   real lamp. Otherwise two usual tilts are tried: aimed at the stage target,
   and straight down.
3. The line from the capture camera through the centre of the light meets the
   plane at the centre of the face. The outline on the plane gives the real size.

A light outside every view of the depth camera cannot be measured. Without a
check, the next surface behind it would be taken instead. The views are stored
with the scan, and such a light is reported as not found.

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

import cv2
import numpy as np

from common import NodeError, angle_deg, normalise, rotation_matrix, view_axes

# Largest accepted movement of the rig during one snapshot, in metres.
MAX_MOVEMENT_M = 0.02

# Largest accepted turn of the rig during one snapshot, in degrees.
MAX_TURN_DEG = 0.5

# Fastest turn of the rig during a sweep, in degrees per second.
MAX_SWEEP_SPEED_DEG_S = 45.0

# Points this close to the ceiling are not used for lights, in metres.
CEILING_MARGIN_M = 0.12

# Smallest area that counts as a ceiling, in square metres.
CEILING_MIN_AREA_M2 = 4.0

# Largest angle between the start direction of the rig and the room, in degrees.
MAX_ROOM_TURN_DEG = 20.0

# Usual error of the corners of an outline and of a tilt from the scan, and the
# largest correction of that tilt, in degrees.
CORNER_ERROR_DEG = 4.0
TILT_ERROR_DEG = 8.0
MAX_TILT_CHANGE_DEG = 18.0

# From right-handed Y-up axes (X right, Y up, Z back) to stage axes
# (X forward, Y right, Z up).
STAGE_FROM_RIG = np.array([[0.0, 0.0, -1.0], [1.0, 0.0, 0.0], [0.0, 1.0, 0.0]])


@dataclass
class View:
    """Position and field of view of the depth camera during a scan."""

    position: np.ndarray
    rotation: np.ndarray  # columns: forward, right, up in the stage frame
    tangents: tuple  # left, right, up, down limits of the image

    def sees(self, points):
        """Which of the points lie inside the field of view."""
        local = (np.asarray(points) - self.position) @ self.rotation
        forward = np.maximum(local[:, 0], 1e-6)
        x, z = local[:, 1] / forward, local[:, 2] / forward
        left, right, up, down = self.tangents
        return (local[:, 0] > 0.2) & (x > left) & (x < right) & (z < up) & (z > down)


@dataclass
class Scan:
    points: np.ndarray  # N x 3, stage frame, metres
    views: list


@dataclass
class Location:
    distance: float  # from the probe to the centre of the face, metres
    position: np.ndarray  # stage frame, metres
    source: str  # "scan" or "ceiling"
    points: int  # number of scan points used
    normal: np.ndarray | None  # direction in which the face looks
    normal_source: str | None  # "scan" or "default"
    size: tuple | None  # real width and height, metres
    axis: np.ndarray | None  # direction of the width, stage frame


def request_snapshot(rig_config, frames=None):
    """Fetches a depth snapshot from the camera rig."""
    frames = frames or rig_config["frames"]
    url = f"http://{rig_config['host']}:{rig_config['port']}/snapshot?frames={frames}"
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


def snapshot_to_scan(snapshot, studio, settings):
    """Converts a snapshot into a Scan with one view. The median over all
    frames reduces depth noise and removes single wrong values."""
    translations = np.asarray(snapshot["translation_mm"], dtype=float) / 1000.0
    orientations = np.asarray(snapshot["orientation"], dtype=float)
    movement = float(np.ptp(translations, axis=0).max())
    alignment = np.abs(normalise(orientations) @ normalise(orientations[0]))
    turn = float(np.degrees(2.0 * np.arccos(np.clip(alignment.min(), 0.0, 1.0))))
    if movement > MAX_MOVEMENT_M or turn > MAX_TURN_DEG:
        raise NodeError(
            f"The camera rig moved during the scan ({100 * movement:.1f} cm, {turn:.1f} degrees). "
            "Keep it still and repeat the scan, or use --sweep to scan while moving."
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
    offset = studio["tracking_to_stage"]
    turn_matrix = rotation_matrix(offset["yaw_deg"], 0.0, 0.0)
    shift = np.array(offset["translation_m"], dtype=float)
    # Camera axes of the right-handed Y-up frame: X right, Y up, Z backwards.
    camera_points = np.stack([(columns - cx) / fx * z, -(rows - cy) / fy * z, -z], axis=1)
    to_stage = turn_matrix @ STAGE_FROM_RIG
    rotation = to_stage @ quaternion_matrix(orientations[0])
    position = to_stage @ translations.mean(axis=0) + shift
    points = camera_points @ rotation.T + position

    height, width = depth.shape[1:]
    view = View(
        position=position,
        rotation=rotation @ STAGE_FROM_RIG.T,
        tangents=(-cx / fx, (width - cx) / fx, cy / fy, -(height - cy) / fy),
    )
    return Scan(thin_out(points, settings["voxel_m"]), [view])


class SweepCollector:
    """Collects single frames while the camera rig moves through the room.

    Every frame has its own camera pose, so all frames fit together. A single
    frame is noisier than the median of a still scan. Only places that were
    measured in at least two frames are therefore kept.
    """

    # Edge length of the cubes used to compare frames, in metres.
    CELL_M = 0.06

    def __init__(self, studio, settings):
        self._studio = studio
        self._settings = settings
        self._clouds = []
        self._last = None
        self.views = []
        self.used = 0
        self.skipped = 0

    def add(self, snapshot):
        """Adds one frame. Frames taken during a fast turn are skipped, because
        motion blur makes their depth unreliable."""
        time_s = float(np.asarray(snapshot["capture_ns"])[0]) * 1e-9
        scan = snapshot_to_scan(snapshot, self._studio, self._settings)
        view = scan.views[0]
        if self._last is not None:
            earlier, then = self._last
            elapsed = max(time_s - then, 1e-3)
            turned = float(angle_deg(view.rotation[:, 0], earlier.rotation[:, 0]))
            if elapsed < 1.0 and turned / elapsed > MAX_SWEEP_SPEED_DEG_S:
                self._last = (view, time_s)
                self.skipped += 1
                return
        self._last = (view, time_s)
        self._clouds.append(thin_out(scan.points, self._settings["voxel_m"]))
        self.used += 1
        new_view = all(
            float(angle_deg(view.rotation[:, 0], known.rotation[:, 0])) > 5.0
            or np.linalg.norm(view.position - known.position) > 0.3
            for known in self.views
        )
        if new_view:
            self.views.append(view)

    def result(self):
        if self.used < 2:
            raise NodeError("The sweep contains too few frames. Move slowly and for longer.")
        cells = [cell_numbers(cloud, self.CELL_M) for cloud in self._clouds]
        per_frame = np.concatenate([np.unique(cell) for cell in cells])
        numbers, counts = np.unique(per_frame, return_counts=True)
        points = np.concatenate(self._clouds)
        keep = np.isin(np.concatenate(cells), numbers[counts >= 2])
        return Scan(thin_out(points[keep], self._settings["voxel_m"]), self.views)


def quaternion_matrix(quaternion):
    x, y, z, w = normalise(quaternion)
    return np.array(
        [
            [1 - 2 * (y * y + z * z), 2 * (x * y - z * w), 2 * (x * z + y * w)],
            [2 * (x * y + z * w), 1 - 2 * (x * x + z * z), 2 * (y * z - x * w)],
            [2 * (x * z - y * w), 2 * (y * z + x * w), 1 - 2 * (x * x + y * y)],
        ]
    )


def cell_numbers(points, edge):
    """One whole number per point that identifies the cube it lies in. Single
    numbers are compared far faster than groups of three coordinates."""
    x, y, z = (np.floor(np.asarray(points) / edge).astype(np.int64) + 2**20).T
    return (x << 42) | (y << 21) | z


def thin_out(points, voxel):
    """Keeps one point per cube with the given edge length. Near surfaces have
    far more depth pixels than distant ones; this evens the density out."""
    _, keep = np.unique(cell_numbers(points, voxel), return_index=True)
    return points[np.sort(keep)].astype(np.float32)


def ceiling_height(points):
    """Height of the ceiling in the scan, or None if it is not visible: the
    highest level that covers a large area.

    Area is counted, not points. The upper edge of a wall also has many points
    at one height, but they form a thin line, which covers very little area.
    """
    points = points[points[:, 2] > 1.8]
    cells = np.floor(points / np.array([0.1, 0.1, 0.05])).astype(np.int64)
    levels, counts = np.unique(np.unique(cells, axis=0)[:, 2], return_counts=True)
    if levels.size == 0:
        return None
    area = np.zeros(levels.max() + 3)
    area[levels] = counts * 0.01  # square metres
    # Neighbouring levels are added, because noise spreads a flat surface.
    area = np.convolve(area, np.ones(3), mode="same")
    large = np.nonzero(area >= CEILING_MIN_AREA_M2)[0]
    if large.size == 0:
        return None
    # The largest level within 0.3 m of the highest one.
    window = np.arange(max(0, large[-1] - 6), large[-1] + 1)
    level = (window[area[window].argmax()] + 0.5) * 0.05
    return float(np.median(points[np.abs(points[:, 2] - level) < 0.1, 2]))


def room_turn(points):
    """Angle between the room and the tracking frame, in degrees of yaw.

    The tracking frame starts in the direction the camera rig faces when its
    software is started, which is never exactly parallel to the room. Walls,
    screens and furniture stand mostly parallel or at right angles to each
    other. If the points are viewed along the correct angle, they fall into few
    narrow stripes. The angle with the strongest stripes in both directions is
    the angle of the room. No single wall has to be visible completely.

    Returns None if the scan has no clear direction.
    """
    level = points[(points[:, 2] > 0.3) & (points[:, 2] < 2.5)].astype(float)
    if len(level) < 2000:
        return None

    def concentration(angle):
        a = np.radians(angle)
        across = level[:, 0] * np.cos(a) + level[:, 1] * np.sin(a)
        along = level[:, 1] * np.cos(a) - level[:, 0] * np.sin(a)
        total = 0.0
        for values in (across, along):
            counts = np.histogram(values, bins=np.arange(-15.0, 15.0, 0.04))[0].astype(float)
            total += float((counts**2).sum())
        return total

    coarse = np.arange(-MAX_ROOM_TURN_DEG, MAX_ROOM_TURN_DEG + 0.5, 1.0)
    scores = np.array([concentration(angle) for angle in coarse])
    best = coarse[scores.argmax()]
    if scores.max() < 1.1 * np.median(scores) or abs(best) >= MAX_ROOM_TURN_DEG:
        return None
    fine = np.arange(best - 1.0, best + 1.05, 0.1)
    values = np.array([concentration(angle) for angle in fine])
    # The mean of the best angles is steadier than the single best one.
    top = values >= np.quantile(values, 0.8)
    return float(np.average(fine[top], weights=values[top]))


def save_scan(path, scan):
    path = Path(path)
    path.parent.mkdir(parents=True, exist_ok=True)
    temporary = path.with_name("writing_" + path.name)
    np.savez_compressed(
        temporary,
        points=scan.points,
        view_positions=np.array([view.position for view in scan.views]),
        view_rotations=np.array([view.rotation for view in scan.views]),
        view_tangents=np.array([view.tangents for view in scan.views]),
    )
    temporary.replace(path)


def load_scan(path):
    if not Path(path).is_file():
        return None
    with np.load(path) as archive:
        if "view_positions" not in archive.files:
            return None  # written by an earlier version
        views = [
            View(position, rotation, tuple(tangents))
            for position, rotation, tangents in zip(
                archive["view_positions"], archive["view_rotations"], archive["view_tangents"]
            )
        ]
        return Scan(archive["points"], views)


def locate(light, lens, rotation, probe_position, scan, studio, target, settings):
    """Returns the Location of a detected light, or None if it is unknown.

    light      Detection of detect_lights.py
    rotation   matrix from camera to stage directions
    target     stage target, the default aim of the lights
    """
    if scan is not None:
        found = _from_scan(light, lens, rotation, probe_position, scan, target, settings)
        if found is not None:
            return found
    return _on_ceiling(light, lens, rotation, probe_position, studio, settings)


def _from_scan(light, lens, rotation, probe_position, scan, target, settings):
    points = scan.points.astype(float)
    ceiling = ceiling_height(points)
    if ceiling is not None:
        points = points[points[:, 2] < ceiling - CEILING_MARGIN_M]
    offsets = points - probe_position
    distances = np.linalg.norm(offsets, axis=1)
    keep = (distances >= settings["min_distance_m"]) & (distances <= settings["max_distance_m"])
    points, offsets, distances = points[keep], offsets[keep], distances[keep]

    x, y, inside = lens.pixels(offsets / distances[:, None] @ rotation)
    enlarged = _inside_outline(light, x, y, settings["outline_scale"]) & inside
    exact = _inside_outline(light, x, y, 1.0) & inside
    needed = int(settings["min_points"])
    for selection in (exact, enlarged):
        group = _nearest_group(distances[selection], needed, settings["max_depth_m"])
        if group is not None:
            break
    else:
        return None
    if _hidden_before(light.direction, probe_position, group[0], scan.views, settings):
        return None

    surface = points[enlarged & (distances >= group[0] - 0.1) & (distances <= group[1] + 0.1)]
    median = float(np.median(distances[selection & (distances <= group[1])]))
    outline = lens.directions(*light.outline.T) @ rotation.T
    corners = None
    if light.corners is not None:
        corners = lens.directions(*light.corners.T) @ rotation.T
    normal, source, distance = _face_plane(
        surface, light.direction, probe_position, median, group, corners, target
    )
    # The capture camera sees the glowing side. If all views of the depth camera
    # were on the other side, the points belong to the back of the housing.
    if normal is not None:
        centre = probe_position + distance * light.direction
        if all((view.position - centre) @ normal < 0 for view in scan.views):
            distance -= settings["housing_depth_m"]
    return _describe(light, distance, probe_position, normal, source, outline, "scan", len(surface))


def _inside_outline(light, x, y, scale):
    """Pixels inside the outline of the light, enlarged around its centre."""
    height, width = light.region.shape
    column = np.round(light.pixel[0] + (x - light.pixel[0]) / scale)
    row = np.round(light.pixel[1] + (y - light.pixel[1]) / scale)
    valid = (column >= 0) & (column < width) & (row >= 0) & (row < height)
    result = np.zeros(len(x), dtype=bool)
    result[valid] = light.region[row[valid].astype(int), column[valid].astype(int)]
    return result


def _nearest_group(distances, needed, max_depth):
    """Range of the nearest group of points without a gap. Isolated points in
    front of it are skipped."""
    distances = np.sort(distances)
    if distances.size < needed:
        return None
    breaks = np.nonzero(np.diff(distances) > 0.12)[0] + 1
    for group in np.split(distances, breaks):
        group = group[group <= group[0] + max_depth]
        if group.size >= needed:
            return float(group[0]), float(group[-1])
    return None


def _hidden_before(direction, probe_position, distance, views, settings):
    """True if the light could hang unseen in front of the surface that was
    found: a part of the line of sight before it is in no view of the scan.

    The first part next to the capture camera is not counted, because the camera
    rig rarely sees it.
    """
    steps = np.arange(settings["min_distance_m"], distance - 0.2, 0.05)
    if steps.size == 0:
        return False
    line = probe_position + steps[:, None] * direction
    seen = np.any([view.sees(line) for view in views], axis=0)
    if not seen.any():
        return True
    first = int(np.argmax(seen))
    unseen_after = np.count_nonzero(~seen[first:]) * 0.05
    return steps[first] > settings["max_unseen_start_m"] or unseen_after > 0.2


def _face_plane(surface, direction, probe_position, median, group, corners, target):
    """Tilt of the face and the distance of its centre. Returns the normal
    (None if unknown), its source and the distance.

    Two measurements are combined. The scan gives the tilt roughly, because its
    points also lie on flaps and frames. The outline gives it precisely if the
    face is seen at an angle: only with the correct tilt do its corners become
    right angles. Each possible tilt is therefore corrected by the outline.
    """

    def meet(normal, point):
        return float((point - probe_position) @ normal / (direction @ normal))

    nearest, farthest = group[0] - 0.1, group[1] + 0.1
    centre = probe_position + median * direction
    aims = [normalise(target - centre), np.array([0.0, 0.0, -1.0])]
    found = []
    planes = _fit_planes(surface, direction)
    most = max((len(inliers) for _, inliers in planes), default=0)
    for plane, inliers in planes:
        normal, cost = _refine_normal(plane, corners, direction)
        # The points next to the centre depend least on the tilt.
        beside = np.linalg.norm(np.cross(inliers - probe_position, direction), axis=1)
        nearby = inliers[beside <= max(np.quantile(beside, 0.3), 0.1)]
        distance = meet(normal, np.median(nearby, axis=0))
        # The centre of the face must lie on the measured part of the plane.
        middle = probe_position + distance * direction
        close = np.linalg.norm(inliers - middle, axis=1).min() < 0.25
        if nearest <= distance <= farthest and close and _is_rectangle(corners, normal):
            # Among several possible planes, the larger one is preferred, and one
            # that faces the stage or the floor over one facing away from both.
            away = min(float(angle_deg(normal, aim)) for aim in aims)
            cost += (away / 25.0) ** 2 + 2.0 * np.log(most / len(inliers))
            found.append((cost, normal, distance))
    if found:
        _, normal, distance = min(found, key=lambda item: item[0])
        return normal, "scan", distance

    if corners is None:
        return None, None, median
    usual = [_refine_normal(aim, corners, direction) for aim in aims if -(aim @ direction) > 0.1]
    usual = [(normal, cost) for normal, cost in usual if _is_rectangle(corners, normal)]
    if not usual:
        return None, None, median
    normal, _ = min(usual, key=lambda item: item[1])
    levels = surface @ normal
    distance = meet(normal, surface[np.argsort(levels)[len(levels) // 2]])
    return normal, "default", distance if nearest <= distance <= farthest else median


def _refine_normal(start, corners, direction):
    """The tilt near a first estimate that fits the outline best, and its cost.

    The cost adds the squared errors of the corners and of the change of tilt,
    each divided by its usual size. If the outline says little about the tilt,
    as for a face seen from the front, the estimate therefore stays as it is.
    """
    if corners is None:
        return start, 0.0
    side, up = view_axes(start)
    best, best_cost = start, (_corner_error(corners, start) / CORNER_ERROR_DEG) ** 2
    centre_a = centre_b = 0.0
    for step in (3.0, 1.0, 0.3):
        offsets = np.arange(-6, 7) * step
        middle_a, middle_b = centre_a, centre_b
        for a in middle_a + offsets:
            for b in middle_b + offsets:
                change = np.hypot(a, b)
                if change > MAX_TILT_CHANGE_DEG:
                    continue
                normal = normalise(start + np.tan(np.radians(a)) * side + np.tan(np.radians(b)) * up)
                if -(normal @ direction) < 0.1:
                    continue
                cost = (_corner_error(corners, normal) / CORNER_ERROR_DEG) ** 2
                cost += (change / TILT_ERROR_DEG) ** 2
                if cost < best_cost:
                    best, best_cost, centre_a, centre_b = normal, cost, a, b
    return best, best_cost


def _fit_planes(points, direction):
    """Up to three planes through the points, each as its normal, facing the
    capture camera, and the points on it (RANSAC, Fischler and Bolles 1981):
    planes through three random points are tried, and the one with the most
    points close to it is refined. Its points are then removed and the search is
    repeated, because the sides of a fixture can hold more points than its
    face."""
    total = len(points)
    random = np.random.default_rng(0)
    planes = []
    for _ in range(3):
        if len(points) < max(30, 0.15 * total):
            break
        best = None
        for _ in range(400):
            a, b, c = points[random.choice(len(points), 3, replace=False)]
            normal = np.cross(b - a, c - a)
            length = np.linalg.norm(normal)
            if length < 1e-4:
                continue
            near = np.abs((points - a) @ (normal / length)) < 0.025
            if best is None or near.sum() > best.sum():
                best = near
        if best is None or best.sum() < max(20, 0.15 * total):
            break
        inliers = points[best]
        normal = np.linalg.svd(inliers - inliers.mean(axis=0), full_matrices=False)[2][2]
        if normal @ direction > 0:
            normal = -normal
        # A plane seen exactly from the side has no usable intersection.
        if -(normal @ direction) > 0.1:
            planes.append((normal, inliers))
        points = points[~best]
    return planes


def _corner_error(corners, normal):
    """Mean deviation of the four corners from 90 degrees, and of opposite
    sides from equal length, on a plane with this normal."""
    if corners is None:
        return 0.0
    facing = corners @ normal
    if np.any(facing > -0.02):
        return np.inf
    flat = corners / -facing[:, None]
    sides = np.roll(flat, -1, axis=0) - flat
    lengths = np.linalg.norm(sides, axis=1)
    units = sides / lengths[:, None]
    cosines = np.sum(np.roll(units, 1, axis=0) * units, axis=1)
    angles = np.degrees(np.arcsin(np.clip(np.abs(cosines), 0.0, 1.0)))
    uneven = max(abs(np.log(lengths[0] / lengths[2])), abs(np.log(lengths[1] / lengths[3])))
    return float(angles.mean() + 30.0 * uneven)


def _is_rectangle(corners, normal):
    """Lights without four clear corners, such as round ones, always pass."""
    return _corner_error(corners, normal) < 22.0


def _describe(light, distance, probe_position, normal, source, outline, position_source, count):
    size, axis = None, None
    if normal is not None:
        size, axis = _size_on_plane(outline, normal, light.direction, distance)
    return Location(
        distance=distance,
        position=probe_position + distance * light.direction,
        source=position_source,
        points=count,
        normal=normal,
        normal_source=source,
        size=size,
        axis=axis,
    )


def _size_on_plane(outline, normal, direction, distance):
    """Width, height and direction of the width of the face on its plane."""
    scale = distance * (direction @ normal)
    flat = outline * (scale / (outline @ normal))[:, None]
    horizontal, upward = view_axes(-normal)
    plane = np.stack([flat @ horizontal, flat @ upward], axis=1).astype(np.float32)
    corners = cv2.boxPoints(cv2.minAreaRect(plane))
    sides = corners[1] - corners[0], corners[2] - corners[1]
    long_side, short_side = sorted(sides, key=np.linalg.norm, reverse=True)
    width, height = float(np.linalg.norm(long_side)), float(np.linalg.norm(short_side))
    axis = normalise(long_side[0] * horizontal + long_side[1] * upward)
    # Of the two opposite directions, the one that keeps the face upright.
    if np.cross(normal, axis)[2] < 0:
        axis = -axis
    return (width, height), axis


def _on_ceiling(light, lens, rotation, probe_position, studio, settings):
    """For studios that film with lights mounted in the ceiling: the point where
    the line of sight meets it. Must be switched on with "ceiling_lights"."""
    height = studio.get("ceiling_height_m")
    if not studio.get("ceiling_lights") or height is None:
        return None
    direction = light.direction
    if direction[2] < 0.3:
        return None
    distance = float((height - probe_position[2]) / direction[2])
    if not settings["min_distance_m"] <= distance <= settings["max_distance_m"]:
        return None
    outline = lens.directions(*light.outline.T) @ rotation.T
    down = np.array([0.0, 0.0, -1.0])
    return _describe(light, distance, probe_position, down, "default", outline, "ceiling", 0)
