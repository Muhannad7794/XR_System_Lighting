"""
capture.py

Takes a bracket (the same view at several shutter speeds) with the capture
camera. This is the only module that communicates with the camera.

Everything that depends on the camera model is in config/camera.json: the names
of the settings, their values and the list of exposures. A camera with another
control library is supported by adding a class with the methods of
CaptureBackend and registering it in BACKENDS.
"""

import json
import shutil
import subprocess
import time
from fractions import Fraction
from pathlib import Path

from common import NodeError, log

# Time allowed for one frame in addition to its exposure, in seconds.
FRAME_TIMEOUT_S = 40.0

# Largest accepted difference between a requested and a stored setting. Cameras
# round their labels: 1/8000 s is in reality 1/8192 s, for example.
SETTING_TOLERANCE = 0.12


class CaptureBackend:
    """Interface of a camera backend."""

    def __init__(self, camera_config):
        self.config = camera_config

    def shoot(self, exposure, path_stem, first):
        """Takes one frame and returns the path of the RAW file.

        exposure   entry of the "bracket" list in camera.json
        path_stem  output path without extension
        first      True for the first frame of a bracket, which also applies
                   the fixed settings
        """
        raise NotImplementedError


class GPhoto2Backend(CaptureBackend):
    """Controls any camera supported by libgphoto2 through the gphoto2 program."""

    def shoot(self, exposure, path_stem, first):
        path_stem = Path(path_stem)
        command = ["gphoto2"]
        if first:
            for name, value in self.config["fixed_settings"].items():
                command += ["--set-config", f"{name}={value}"]
        command += [
            "--set-config",
            f"{self.config['shutter_setting']}={exposure['shutter']}",
            "--capture-image-and-download",
            "--force-overwrite",
            "--filename",
            f"{path_stem}.%C",
        ]
        try:
            run = subprocess.run(
                command,
                capture_output=True,
                text=True,
                errors="replace",
                timeout=FRAME_TIMEOUT_S + float(exposure["exposure_s"]),
            )
        except FileNotFoundError:
            raise NodeError("The program gphoto2 is not installed.") from None
        except subprocess.TimeoutExpired:
            raise NodeError(
                "The camera did not answer in time. Switch it off and on again."
            ) from None

        files = [p for p in path_stem.parent.glob(path_stem.name + ".*") if p.is_file()]
        if run.returncode != 0 or not files:
            raise NodeError(explain_failure(run.stdout + "\n" + run.stderr))
        if len(files) > 1:
            names = ", ".join(sorted(p.name for p in files))
            raise NodeError(
                f"The camera delivered several files per frame ({names}). "
                "Set its image format to RAW only."
            )
        return files[0]


BACKENDS = {"gphoto2": GPhoto2Backend}


def explain_failure(output):
    """Turns the output of gphoto2 into a message with a likely cause."""
    text = output.lower()
    lines = [line.strip() for line in output.splitlines() if line.strip()]
    detail = " | ".join(lines[-4:]) or "no output"
    if "could not claim" in text or "resource busy" in text:
        hint = "Another program is using the camera."
    elif "no camera found" in text or "could not detect any camera" in text:
        hint = "No camera found. Check that it is switched on and connected."
    elif "not found in configuration tree" in text or "is not a valid" in text:
        hint = "A setting in camera.json does not exist on this camera."
    elif "out of focus" in text:
        hint = "The lens is not set to manual focus."
    else:
        hint = "The capture failed."
    return f"{hint} ({detail})"


def read_exif(path):
    """Exposure settings stored in a RAW file, or None without exiftool."""
    if shutil.which("exiftool") is None:
        return None
    run = subprocess.run(
        ["exiftool", "-j", "-n", "-ExposureTime", "-FNumber", "-ISO", "-Model", str(path)],
        capture_output=True,
        text=True,
        errors="replace",
    )
    try:
        return json.loads(run.stdout)[0]
    except (json.JSONDecodeError, IndexError):
        return None


def check_settings(path, exposure, camera_config):
    """Compares the settings stored in the file with the requested ones. A dial
    in the wrong position is found here instead of in a wrong light value."""
    exif = read_exif(path)
    if exif is None:
        return None
    expected = {
        "ExposureTime": float(Fraction(exposure["shutter"]))
        if is_fraction(exposure["shutter"])
        else float(exposure["exposure_s"]),
        "ISO": camera_config.get("expected_iso"),
        "FNumber": camera_config.get("expected_f_number"),
    }
    for name, wanted in expected.items():
        found = exif.get(name)
        if wanted is None or not isinstance(found, (int, float)) or found <= 0:
            continue
        if abs(found / wanted - 1.0) > SETTING_TOLERANCE:
            raise NodeError(
                f"The camera used {name} {found:g} instead of {wanted:g}. "
                "Check that its mode dial is on M (manual)."
            )
    return {key: exif.get(key) for key in ("Model", "ExposureTime", "FNumber", "ISO")}


def is_fraction(text):
    try:
        return Fraction(str(text)) > 0
    except (ValueError, ZeroDivisionError):
        return False


def capture_bracket(camera_config, folder, on_frame=None):
    """Takes all frames of the bracket, shortest exposure first.

    on_frame(index, path, exposure) is called after every frame, so that a
    frame can be decoded while the next one is taken. Returns a list with one
    record per frame.
    """
    name = camera_config["backend"]
    if name not in BACKENDS:
        raise NodeError(f"Unknown camera backend '{name}' in camera.json.")
    backend = BACKENDS[name](camera_config)
    folder = Path(folder)
    folder.mkdir(parents=True, exist_ok=True)

    records = []
    bracket = sorted(camera_config["bracket"], key=lambda e: e["exposure_s"])
    for index, exposure in enumerate(bracket):
        start = time.perf_counter()
        path = backend.shoot(exposure, folder / f"frame_{index:02d}", index == 0)
        exif = check_settings(path, exposure, camera_config)
        seconds = time.perf_counter() - start
        log(f"  frame {index + 1}/{len(bracket)}: {exposure['shutter']} s ({seconds:.1f} s)")
        records.append(
            {
                "file": path.name,
                "shutter": exposure["shutter"],
                "exposure_s": exposure["exposure_s"],
                "stored_settings": exif,
                "seconds": round(seconds, 2),
            }
        )
        if on_frame is not None:
            on_frame(index, path, exposure)
    return records
