"""
flicker_test.py

Answers two questions before a bracket is trusted:

  1. Do the lights flicker at short exposures? Many LED fixtures are dimmed by
     switching them on and off very fast. A short exposure can then catch more
     or less of the light, and two identical photographs differ.
  2. Is the shortest exposure short enough, or are the lights clipped?

It takes several identical frames per shutter speed and compares the brightness
of every light between them. Run it with the lights dimmed as during the shoot,
while the live node is idle.

    ./run_flicker_test.sh [--frames 5] [--shutter 1/8000 --shutter 1/500]

Shutter speeds must be part of the bracket in config/camera.json. The default is
the two shortest. Results: data/flicker_tests/<time>/summary.json and frames.csv
"""

import argparse
import csv
import os
import sys
from datetime import datetime
from pathlib import Path

sys.path.insert(0, str(Path(__file__).resolve().parent.parent / "src"))

import numpy as np

from build_maps import mask_areas
from capture import capture_bracket
from common import DATA_DIR, Config, NodeError, log, luminance, write_json
from decode_raw import decode_raw
from detect_lights import detect_lights
from lens_model import FisheyeLens

# Largest accepted difference between identical frames, in percent of the mean.
MAX_SPREAD_PERCENT = 5.0

# A single short exposure hardly shows the room, so lights are searched relative
# to the brightest pixel.
SEARCH_BELOW_PEAK = 0.02


def main():
    parser = argparse.ArgumentParser(description="Flicker and clipping test of the lights.")
    parser.add_argument("--frames", type=int, default=5, help="frames per shutter speed")
    parser.add_argument("--shutter", action="append", help="shutter speed as in camera.json")
    args = parser.parse_args()
    os.umask(0)
    if args.frames < 2:
        parser.error("--frames must be at least 2")
    try:
        return run(args)
    except NodeError as error:
        log(f"[ERROR] {error}")
        return 1


def run(args):
    config = Config()
    bracket = sorted(config.camera["bracket"], key=lambda e: e["exposure_s"])
    if args.shutter:
        known = {entry["shutter"]: entry for entry in bracket}
        unknown = [name for name in args.shutter if name not in known]
        if unknown:
            raise NodeError(f"Not in the bracket of camera.json: {', '.join(unknown)}")
        chosen = [known[name] for name in args.shutter]
    else:
        chosen = bracket[:2]

    folder = DATA_DIR / "flicker_tests" / datetime.now().strftime("%Y%m%d_%H%M%S")
    folder.mkdir(parents=True, exist_ok=True)
    rows, summary = [], []
    for exposure in chosen:
        log(f"{args.frames} frames at {exposure['shutter']} s")
        result = test_exposure(exposure, args.frames, config, folder, rows)
        summary.append(result)
        for light in result["lights"]:
            verdict = light["verdict"]
            print(
                f"  light at pixel {light['pixel']}: spread {light['spread_percent']:.1f} %, "
                f"clipped {light['clipped_percent']:.1f} %: {verdict}"
            )
        if not result["lights"]:
            print("  no light found")

    with open(folder / "frames.csv", "w", newline="", encoding="utf-8") as handle:
        writer = csv.writer(handle)
        writer.writerow(["shutter", "frame", "light", "brightness"])
        writer.writerows(rows)
    write_json(
        folder / "summary.json",
        {"max_spread_percent": MAX_SPREAD_PERCENT, "exposures": summary},
    )
    print(f"Written to {folder}")
    return 0


def test_exposure(exposure, count, config, folder, rows):
    shortest = exposure["exposure_s"] <= min(e["exposure_s"] for e in config.camera["bracket"])
    frames = []
    for index in range(count):
        camera = {**config.camera, "bracket": [exposure]}
        shot = folder / f"shot_{index}"
        record = capture_bracket(camera, shot)[0]
        path = shot / record["file"]
        frames.append(decode_raw(path, config.camera))
        path.unlink()
        shot.rmdir()

    images = [np.maximum(f.signal @ f.to_rgb.T, 0.0) for f in frames]
    mean = np.mean(images, axis=0).astype(np.float32)
    clipped = np.any([f.clipped for f in frames], axis=0)
    lens = FisheyeLens(config.lens)
    in_view, solid_angle = lens.pixel_maps(clipped.shape)
    usable = in_view & ~mask_areas(clipped.shape, lens, config)
    settings = {**config.detection, "min_fraction_of_peak": SEARCH_BELOW_PEAK}
    found = detect_lights(mean, clipped, usable, solid_angle, lens, np.eye(3), settings)

    lights = []
    for number, light in enumerate(found.lights):
        values = [float(luminance(image[light.region]).mean()) for image in images]
        for index, value in enumerate(values):
            rows.append([exposure["shutter"], index, number, round(value, 2)])
        spread = 100.0 * (max(values) - min(values)) / max(np.mean(values), 1e-9)
        clip = 100.0 * float(clipped[light.region].mean())
        if clip > 0.0:
            # A light clipped at a longer exposure is measured by a shorter one.
            verdict = "FAILED: too bright" if shortest else "clipped, not used at this exposure"
        else:
            verdict = "ok" if spread <= MAX_SPREAD_PERCENT else "FAILED: flicker"
        lights.append(
            {
                "light": number,
                "pixel": [round(v) for v in light.pixel],
                "spread_percent": round(float(spread), 2),
                "clipped_percent": round(clip, 2),
                "verdict": verdict,
            }
        )
    return {"shutter": exposure["shutter"], "frames": count, "lights": lights}


if __name__ == "__main__":
    sys.exit(main())
