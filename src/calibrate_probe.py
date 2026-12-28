"""
calibrate_probe.py

Finds the orientation of the capture camera on the stage and stores it, together
with its measured position, in the configuration of the studio.

The position is measured with a tape. Yaw, pitch and roll cannot be measured
well by hand, so they are computed from reference lights: lights that were found
in the latest result and whose position was measured with a tape as well. Two
references are the minimum. A third one makes the remaining error meaningful.

    python3 src/calibrate_probe.py --position X Y Z \\
        --reference ID X Y Z --reference ID X Y Z [--reference ID X Y Z] [--dry-run]

All positions are in metres, measured parallel to the walls from the point on the
floor below the camera rig (X towards the LED wall, Y right, Z up).
Measure to the middle of the glowing face. The numbers (ID) are written next to
the lights in preview.jpg.

Method: the rotation that turns the measured camera directions into the known
stage directions with the smallest squared error (Kabsch, 1976), computed with a
singular value decomposition.
"""

import argparse
import sys

import numpy as np

from common import (
    Config,
    NodeError,
    angle_deg,
    log,
    normalise,
    read_json,
    rotation_angles,
    write_json,
)
from lens_model import FisheyeLens
from pipeline import RESULTS_DIR

# References closer together than this do not define a rotation reliably.
MIN_SEPARATION_DEG = 10.0

# Remaining error above which the measurements should be checked.
MAX_ERROR_DEG = 2.0


def solve_rotation(camera_directions, stage_directions):
    """Rotation matrix R with stage = R * camera in the least-squares sense."""
    covariance = np.asarray(stage_directions).T @ np.asarray(camera_directions)
    u, _, vt = np.linalg.svd(covariance)
    # The sign keeps the result a rotation and excludes mirror images.
    sign = np.sign(np.linalg.det(u @ vt))
    return u @ np.diag([1.0, 1.0, sign]) @ vt


def main():
    parser = argparse.ArgumentParser(description="Calibrate the pose of the capture camera.")
    parser.add_argument("--position", nargs=3, type=float, required=True, metavar=("X", "Y", "Z"))
    parser.add_argument(
        "--reference", nargs=4, type=float, action="append", required=True,
        metavar=("ID", "X", "Y", "Z"),
    )
    parser.add_argument("--dry-run", action="store_true", help="show the result without storing it")
    args = parser.parse_args()

    try:
        return calibrate(args)
    except NodeError as error:
        log(f"[ERROR] {error}")
        return 1


def calibrate(args):
    config = Config()
    numbers = sorted(int(p.name) for p in RESULTS_DIR.glob("*") if p.name.isdigit())
    if not numbers:
        raise NodeError("There is no result yet. Run trigger.sh first.")
    report = read_json(RESULTS_DIR / f"{numbers[-1]:06d}" / "report.json")
    pixels = {light["id"]: light["pixel"] for light in report["lights"]}

    lens = FisheyeLens(config.lens)
    position = np.array(args.position)
    ids, camera, stage = [], [], []
    for reference in args.reference:
        number = int(reference[0])
        if number not in pixels:
            raise NodeError(f"Light {number} is not in result {numbers[-1]} (found: {sorted(pixels)}).")
        ids.append(number)
        camera.append(lens.directions(*pixels[number]))
        stage.append(normalise(np.array(reference[1:]) - position))
    if len(set(ids)) < 2:
        raise NodeError("At least two different reference lights are needed.")
    camera, stage = np.array(camera), np.array(stage)
    separation = max(
        float(angle_deg(stage[i], stage[j])) for i in range(len(stage)) for j in range(i)
    )
    if separation < MIN_SEPARATION_DEG:
        raise NodeError(
            f"The references are only {separation:.1f} degrees apart, seen from the camera. "
            f"Choose lights that are at least {MIN_SEPARATION_DEG:.0f} degrees apart."
        )

    rotation = solve_rotation(camera, stage)
    errors = angle_deg(camera @ rotation.T, stage)
    yaw, pitch, roll = rotation_angles(rotation)
    print(f"yaw {yaw:.2f}, pitch {pitch:.2f}, roll {roll:.2f} degrees")
    for number, error in zip(ids, errors):
        print(f"  light {number}: remaining error {error:.2f} degrees")
    if errors.max() > MAX_ERROR_DEG:
        print(f"[WARN] An error above {MAX_ERROR_DEG:g} degrees points to a wrong measurement or ID.")
    if args.dry_run:
        print("Not stored (--dry-run).")
        return 0

    path = config.studio_dir / "studio.json"
    studio = read_json(path)
    studio["probe"] = {
        "position_m": [round(float(v), 4) for v in position],
        "yaw_deg": round(yaw, 3),
        "pitch_deg": round(pitch, 3),
        "roll_deg": round(roll, 3),
    }
    write_json(path, studio)
    print(f"Stored in {path}")
    print("Run setup_scan.sh and then trigger.sh to use the new pose.")
    return 0


if __name__ == "__main__":
    sys.exit(main())
