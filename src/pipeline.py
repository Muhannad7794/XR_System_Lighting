"""
pipeline.py

Turns a bracket of RAW files into the published result:

    lights.json              the detected lights
    sky.exr                  ambient light, without the lights in the list
    environment.exr          the complete panorama, for reference
    merged_fisheye.exr       the merged HDR image
    preview.jpg              the fisheye image with the detections drawn on it
    report.json              how the result was obtained, and warnings

node.py calls the same functions for a live capture. Started directly, this
module processes a stored capture again, for example after a threshold was
changed. Such a run is written to data/reprocessed/ and never published:

    python3 src/pipeline.py [capture] [--studio NAME]
"""

import os

# OpenCV only reads and writes EXR files with this switch. It must be set
# before cv2 is imported.
os.environ["OPENCV_IO_ENABLE_OPENEXR"] = "1"

import argparse
import copy
import sys
import time
from concurrent.futures import ThreadPoolExecutor
from dataclasses import dataclass
from pathlib import Path

import cv2
import numpy as np

from build_maps import ambient_colour, mask_areas, panorama, remove_lights
from classify import classify
from common import (
    DATA_DIR,
    LUMINANCE_WEIGHTS,
    Config,
    NodeError,
    colour_temperature,
    log,
    luminance,
    normalise,
    read_json,
    rotation_angles,
    rounded,
    significant,
    utc_now,
    write_json,
)
from decode_raw import decode_raw
from detect_lights import detect_lights
from geometry import load_scan, locate
from lens_model import FisheyeLens
from merge_hdr import HdrMerger
from state import LightRegistry

FORMAT_VERSION = 2

CAPTURES_DIR = DATA_DIR / "captures"
RESULTS_DIR = DATA_DIR / "results"
STATE_DIR = DATA_DIR / "state"
REGISTRY_FILE = STATE_DIR / "lights.json"
SCAN_FILE = STATE_DIR / "scan.npz"

# Neighbouring exposures should agree within this limit (see merge_hdr.py).
MAX_EXPOSURE_MISMATCH = 0.05

# Smallest cosine between the aim of a light and the direction to the capture
# camera used for the brightness correction. Faces seen at a flatter angle are
# measured too inaccurately for a full correction.
MIN_FACING = 0.2


@dataclass
class Result:
    document: dict
    report: dict
    images: dict  # file name -> image


class BracketDecoder:
    """Decodes frames in the background while the camera takes the next one."""

    def __init__(self, camera_config):
        self._config = camera_config
        self._pool = ThreadPoolExecutor(max_workers=2)
        self._jobs = []

    def add(self, _index, path, exposure):
        job = self._pool.submit(decode_raw, path, self._config)
        self._jobs.append((job, exposure))

    def merge(self):
        merger = HdrMerger()
        while self._jobs:
            job, exposure = self._jobs.pop(0)
            merger.add(job.result(), exposure["exposure_s"], exposure["shutter"])
        rgb, clipped = merger.result()
        return rgb, clipped, {"frames": merger.frame_reports, "pairs": merger.pair_reports}

    def close(self):
        self._pool.shutdown(wait=False, cancel_futures=True)


def process(rgb, clipped, merge_report, config, registry, scan):
    """Computes the result of one merged HDR image. The registry is updated,
    but not saved. Nothing is read from or written to disk except the optional
    mask of the studio."""
    timer = Timer()
    warnings = merge_warnings(merge_report)
    if registry.scan is not None:
        config.room_turn_deg = registry.scan["room_turn_deg"]
    lens = FisheyeLens(config.lens)
    rotation = config.probe_rotation
    in_view, solid_angle = lens.pixel_maps(rgb.shape[:2])
    masked = mask_areas(rgb.shape[:2], lens, config) & in_view
    usable = in_view & ~masked
    if not usable.any():
        raise NodeError("The masks cover the whole image.")
    timer.mark("masks")

    found = detect_lights(rgb, clipped, usable, solid_angle, lens, rotation, config.detection)
    timer.mark("detection")

    entries, new_ids = update_registry(found.lights, registry, config, lens, scan)
    if not config.pose_calibrated:
        warnings.append(
            "The probe pose is not calibrated: directions refer to the camera, not to the stage."
        )
    elif registry.scan is None:
        warnings.append("No scan is available: lights have directions, but no positions.")
    elif new_ids and not registry.scan_open:
        numbers = ", ".join(str(number) for number in new_ids)
        warnings.append(
            f"New direction for light {numbers} since the last scan. "
            "If a light was added or moved, run setup_scan.sh."
        )
    missing = [
        str(entry["id"])
        for entry in entries
        if registry.scan_open and entry["position_m"] is None and config.pose_calibrated
    ]
    if missing:
        warnings.append(
            f"Light {', '.join(missing)} is not visible in the scan, its position is unknown. "
            "Point the camera rig at it and run setup_scan.sh --add, then trigger.sh."
        )
    beside_mask = cv2.dilate(masked.astype(np.uint8), np.ones((7, 7), np.uint8)) > 0
    for entry, light in zip(entries, found.lights):
        if (light.region & beside_mask).any():
            warnings.append(
                f"Light {entry['id']} touches a masked area, so a part of it may be missing. "
                "Its size, direction and brightness are not reliable."
            )
        if light.clipped:
            warnings.append(
                f"Light {entry['id']} is brighter than the shortest exposure can measure."
            )
    timer.mark("geometry")

    separate = [
        light for entry, light in zip(entries, found.lights) if entry["type"] != "sky"
    ]
    margin_px = max(1, round(config.detection["glow_margin_deg"] * lens.pixels_per_degree()))
    without_lights = remove_lights(rgb, separate, usable, margin_px)
    fill = ambient_colour(without_lights, usable, solid_angle)
    fill = fill * float(config.studio.get("unseen_fill_factor", 1.0))
    width = int(config.node["sky_map_width"])
    scale = config.camera.get("photometric_scale") or 1.0
    view = (in_view, masked, lens, rotation, width, fill)
    sky = panorama(without_lights, *view) * np.float32(scale)
    environment = panorama(rgb, *view) * np.float32(scale)
    timer.mark("maps")

    document = build_document(entries, found, registry, config, scale)
    preview = draw_preview(rgb, masked, found, entries)
    timer.mark("output")

    report = {
        "exposures": merge_report,
        "ambient_luminance": significant(found.ambient_luminance * scale),
        "detection_threshold": significant(found.threshold * scale),
        "lights": [
            {
                "id": entry["id"],
                "type": entry["type"],
                "reason": entry["type_reason"],
                "position_source": entry["position_source"],
                "tilt_source": entry["normal_source"],
                "scan_points": entry.get("scan_points"),
                "pixel": rounded(light.pixel, 1),
                "share_percent": round(100.0 * light.share, 2),
                "clipped": light.clipped,
            }
            for entry, light in zip(entries, found.lights)
        ],
        "rejected": [
            {"pixel": rounded(item["pixel"], 1), "reason": item["reason"]}
            for item in found.rejected
        ],
        "warnings": warnings,
        "seconds": timer.seconds,
    }
    # The scan is used once. Lights that appear later need a new one.
    if config.pose_calibrated:
        registry.scan_open = False
    images = {
        "sky.exr": sky,
        "environment.exr": environment,
        "merged_fisheye.exr": rgb * np.float32(scale),
        "preview.jpg": preview,
    }
    return Result(document, report, images)


def update_registry(lights, registry, config, lens, scan):
    """Connects the detections with the stored lights and fills in missing
    positions. Returns one entry per detection and the numbers of new lights."""
    matches = registry.match(
        [light.direction for light in lights], config.tracking["match_angle_deg"]
    )
    entries, new_ids = [], []
    for light, entry in zip(lights, matches):
        if entry is None:
            entry = registry.add(light.direction)
            new_ids.append(entry["id"])
        may_locate = config.pose_calibrated and registry.scan_open
        if entry["position_m"] is None and may_locate:
            location = locate(
                light,
                lens,
                config.probe_rotation,
                config.probe_position,
                scan,
                config.studio,
                config.from_room(config.studio["stage_target_m"]),
                config.geometry,
            )
            if location is not None:
                entry["direction"] = [float(v) for v in light.direction]
                entry["position_m"] = rounded(location.position)
                entry["distance_m"] = rounded(location.distance)
                entry["position_source"] = location.source
                entry["scan_points"] = location.points
                entry["normal"] = rounded(location.normal, 5)
                entry["normal_source"] = location.normal_source
                entry["width_axis"] = rounded(location.axis, 5)
                size = location.size
                if size is None:  # tilt unknown: the size as seen from the probe
                    size = np.array(light.tangent_size) * location.distance
                entry["size_m"] = rounded(size)
                entry["type"] = None
        # With a position, the type stays fixed, so that dimming a light never
        # changes its kind. Without one, it follows the current measurement.
        if entry["type"] is None or entry["position_m"] is None:
            scale = config.camera.get("photometric_scale")
            brightness = float(luminance(light.radiance)) * scale if scale else None
            entry["type"], entry["type_reason"] = classify(
                entry["size_m"],
                light.size_deg,
                light.shape,
                light.share,
                brightness,
                config.classification,
            )
        entries.append(entry)
    return entries, new_ids


def build_document(entries, found, registry, config, scale):
    """The content of lights.json (see README, "Interfaces")."""
    target = config.from_room(config.studio["stage_target_m"])
    seen = {entry["id"] for entry in entries}
    lights = [
        describe_light(entry, light, target, config, scale)
        for entry, light in zip(entries, found.lights)
        if entry["type"] != "sky"
    ]
    # Known lights that are no longer visible are listed as switched off, so
    # that the renderer keeps them and only turns them dark.
    lights += [
        {
            "id": entry["id"],
            "on": False,
            "type": entry["type"],
            "position_m": entry["position_m"],
            "rotation_deg": light_rotation(entry),
            "size_m": entry["size_m"],
        }
        for entry in registry.lights
        if entry["id"] not in seen and entry["position_m"] is not None
    ]
    lights.sort(key=lambda light: light["id"])
    return {
        "format_version": FORMAT_VERSION,
        "sequence": None,
        "capture_id": None,
        "created_utc": utc_now(),
        "studio": config.studio_name,
        "pose_calibrated": config.pose_calibrated,
        "photometric_units": "absolute" if config.camera.get("photometric_scale") else "relative",
        "probe_position_m": rounded(config.probe_position) if config.pose_calibrated else None,
        "stage_target_m": rounded(target),
        "sky_map": "sky.exr",
        "lights": lights,
    }


def describe_light(entry, light, target, config, scale):
    irradiance = np.maximum(light.irradiance, 0.0)
    illuminance = float(irradiance @ LUMINANCE_WEIGHTS) * scale
    strongest = float(irradiance.max())
    position = entry["position_m"]

    # Without a position, the light is assumed to travel from its direction
    # through the probe. With one, the measured tilt of the face is its aim, or
    # the stage target if the tilt is unknown.
    intensity, aim, aim_source, at_target = None, -light.direction, "probe", None
    if position is not None:
        to_target = target - np.array(position)
        aim, aim_source = normalise(to_target), "default"
        intensity = illuminance * entry["distance_m"] ** 2
        if entry["normal"] is not None:
            aim, aim_source = np.array(entry["normal"]), entry["normal_source"]
            # A flat face seen at an angle sends less light in that direction
            # (Lambert's cosine law). This gives its strength straight ahead.
            intensity /= max(-float(aim @ light.direction), MIN_FACING)
        facing = max(float(aim @ normalise(to_target)), 0.0)
        at_target = intensity * facing / float(to_target @ to_target)

    spot = entry["type"] == "spot"
    return {
        "id": entry["id"],
        "on": True,
        "type": entry["type"],
        "position_m": position,
        "position_source": entry["position_source"],
        "direction_from_probe": rounded(light.direction, 5),
        "aim_direction": rounded(aim, 5),
        "aim_source": aim_source,
        "rotation_deg": light_rotation(entry),
        "beam_angle_deg": config.classification["default_beam_angle_deg"] if spot else None,
        "beam_source": "default" if spot else None,
        "size_m": entry["size_m"],
        "size_deg": rounded(light.size_deg, 2),
        "shape": light.shape,
        "colour_rgb": rounded(irradiance / strongest if strongest > 0 else irradiance, 4),
        "colour_temperature_k": colour_temperature(irradiance),
        "luminance": significant(float(luminance(light.radiance)) * scale),
        "illuminance_at_probe": significant(illuminance),
        "intensity": significant(intensity),
        "illuminance_at_target": significant(at_target),
        "clipped": light.clipped,
    }


def light_rotation(entry):
    """Yaw, pitch and roll of an area light in the convention of Unreal Engine:
    the light shines along its X axis, its width lies along its Y axis."""
    if entry["normal"] is None or entry["width_axis"] is None:
        return None
    forward = np.array(entry["normal"])
    width = np.array(entry["width_axis"])
    up = np.cross(forward, width)
    yaw, pitch, roll = rotation_angles(np.stack([forward, width, up], axis=1))
    return {"yaw": round(yaw, 2), "pitch": round(pitch, 2), "roll": round(roll, 2)}


def merge_warnings(merge_report):
    warnings = []
    for pair in merge_report["pairs"]:
        ratio = pair["ratio_median"]
        if ratio is not None and abs(ratio - 1.0) > MAX_EXPOSURE_MISMATCH:
            warnings.append(
                f"The exposures {pair['frames'][0]} s and {pair['frames'][1]} s differ by "
                f"{100 * abs(ratio - 1.0):.0f} %: flicker, or a wrong exposure time in camera.json."
            )
    return warnings


def draw_preview(rgb, masked, found, entries):
    """Brightened fisheye image with the detections. The logarithmic scale
    makes lamps and dark walls visible at the same time."""
    peak = max(float(luminance(rgb).max()), 1e-6)
    low = max(found.ambient_luminance * 0.1, peak * 1e-7)
    image = np.log(np.clip(rgb, low, peak) / low) / np.log(peak / low)
    image = np.ascontiguousarray((image[:, :, ::-1] * 255).astype(np.uint8))
    image[masked] = image[masked] // 2 + np.array([64, 0, 64], dtype=np.uint8)
    size = image.shape[0] / 1000.0
    line = max(1, round(2 * size))
    for entry, light in zip(entries, found.lights):
        colour = (160, 160, 160) if entry["type"] == "sky" else (0, 255, 0)
        contours, _ = cv2.findContours(
            light.region.astype(np.uint8), cv2.RETR_EXTERNAL, cv2.CHAIN_APPROX_NONE
        )
        cv2.drawContours(image, contours, -1, colour, line)
        text = f"{entry['id']} {entry['type']}"
        if entry["distance_m"] is not None:
            text += f" {entry['distance_m']:.2f} m"
        x, y = int(light.pixel[0] + 90 * size), int(light.pixel[1] - 70 * size)
        anchor = (int(light.pixel[0]), int(light.pixel[1]))
        cv2.line(image, anchor, (x - int(4 * size), y), colour, line, cv2.LINE_AA)
        font = cv2.FONT_HERSHEY_SIMPLEX
        cv2.putText(image, text, (x, y), font, 0.8 * size, (0, 0, 0), 3 * line, cv2.LINE_AA)
        cv2.putText(image, text, (x, y), font, 0.8 * size, colour, line, cv2.LINE_AA)
    for item in found.rejected:
        centre = (int(item["pixel"][0]), int(item["pixel"][1]))
        cv2.drawMarker(image, centre, (0, 0, 255), cv2.MARKER_TILTED_CROSS, int(8 * size), line)
    return image


def write_result(result, folder):
    folder = Path(folder)
    folder.mkdir(parents=True, exist_ok=True)
    for name, image in result.images.items():
        if name.endswith(".exr"):
            # 32-bit floating point: the 16-bit variant ends at 65,504.
            data = np.ascontiguousarray(image[:, :, ::-1].astype(np.float32))
            options = [cv2.IMWRITE_EXR_TYPE, cv2.IMWRITE_EXR_TYPE_FLOAT]
        else:
            data, options = image, [cv2.IMWRITE_JPEG_QUALITY, 92]
        if not cv2.imwrite(str(folder / name), data, options):
            raise NodeError(f"Cannot write {folder / name}")
    write_json(folder / "report.json", result.report)
    write_json(folder / "lights.json", result.document)


class Timer:
    def __init__(self):
        self.seconds = {}
        self._last = time.perf_counter()

    def mark(self, name):
        now = time.perf_counter()
        self.seconds[name] = round(now - self._last, 2)
        self._last = now


def reprocess(capture_name, studio):
    """Processes a stored capture again with the current configuration."""
    if capture_name is None:
        stored = sorted(p.name for p in CAPTURES_DIR.glob("*") if (p / "capture.json").is_file())
        if not stored:
            raise NodeError(f"No stored captures in {CAPTURES_DIR}.")
        capture_name = stored[-1]
    folder = CAPTURES_DIR / capture_name
    capture = read_json(folder / "capture.json")
    config = Config(studio or capture["studio"])
    decoder = BracketDecoder(config.camera)
    try:
        for index, frame in enumerate(capture["frames"]):
            decoder.add(index, folder / frame["file"], frame)
        rgb, clipped, merge_report = decoder.merge()
    finally:
        decoder.close()
    # A copy of the stored state is used, so the live system is not affected.
    # The current scan is opened again, so that positions are computed anew.
    registry = copy.deepcopy(LightRegistry(REGISTRY_FILE))
    registry.lights = []
    registry.next_id = 1
    registry.scan_open = registry.scan is not None
    result = process(rgb, clipped, merge_report, config, registry, load_scan(SCAN_FILE))
    result.document["capture_id"] = capture_name
    target = DATA_DIR / "reprocessed" / capture_name
    write_result(result, target)
    return result, target


def main():
    parser = argparse.ArgumentParser(description="Process a stored capture again.")
    parser.add_argument("capture", nargs="?", help="folder in data/captures (default: the latest)")
    parser.add_argument("--studio", help="studio configuration (default: the one of the capture)")
    args = parser.parse_args()
    os.umask(0)
    try:
        result, target = reprocess(args.capture, args.studio)
    except NodeError as error:
        log(f"[ERROR] {error}")
        return 1
    from node_client import format_result

    print(format_result(result.document, result.report))
    log(f"Written to {target}")
    return 0


if __name__ == "__main__":
    sys.exit(main())
