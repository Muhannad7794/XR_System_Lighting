"""
node.py

The live service of the lighting node. It waits for requests, runs one job at a
time and publishes the results.

    capture   bracket -> HDR image -> lights and maps -> new result number
    scan      depth snapshot from the camera rig -> points in the stage frame

A result becomes visible only when all of its files are complete: they are
written to a temporary folder, which then receives its final name. A failed job
leaves the last valid result in place.
"""

import os
import shutil
import signal
import sys
import threading
import time
import traceback
from datetime import datetime

# pipeline sets the EXR switch of OpenCV and is therefore imported first.
from pipeline import (
    CAPTURES_DIR,
    REGISTRY_FILE,
    RESULTS_DIR,
    SCAN_FILE,
    BracketDecoder,
    process,
    write_result,
)

import numpy as np

from capture import capture_bracket
from common import Config, NodeError, log, utc_now, write_json
from geometry import load_points, request_snapshot, save_points, snapshot_to_points, thin_out
from server import make_server
from state import LightRegistry


class LightNode:
    def __init__(self):
        self._lock = threading.Lock()
        self._job = None
        self._job_count = 0
        RESULTS_DIR.mkdir(parents=True, exist_ok=True)
        for unfinished in RESULTS_DIR.glob("unfinished_*"):
            shutil.rmtree(unfinished, ignore_errors=True)
        self._sequence = max(self._result_numbers(), default=0)
        self._started = utc_now()

    # ---- interface used by server.py --------------------------------------

    def status(self):
        with self._lock:
            job = dict(self._job) if self._job else None
            sequence = self._sequence
        return {
            "node": "light_node",
            "started_utc": self._started,
            "state": job["kind"] if job and job["state"] == "running" else "idle",
            "sequence": sequence,
            "job": job,
        }

    def result_file(self, number, name):
        with self._lock:
            number = self._sequence if number == "latest" else int(number)
        return RESULTS_DIR / f"{number:06d}" / name if number > 0 else None

    def start_capture(self):
        return self._start("capture", self._capture)

    def start_scan(self, add):
        return self._start("scan", lambda: self._scan(add))

    # ---- jobs ---------------------------------------------------------------

    def _start(self, kind, work):
        """Starts a job in the background. Returns None if one is running."""
        with self._lock:
            if self._job and self._job["state"] == "running":
                return None
            self._job_count += 1
            self._job = {
                # The start time keeps numbers unique after a restart.
                "id": f"{self._started}/{self._job_count}",
                "kind": kind,
                "state": "running",
                "step": "starting",
                "error": None,
                "result": None,
            }
            job = dict(self._job)
        threading.Thread(target=self._run, args=(kind, work), daemon=True).start()
        return job

    def _run(self, kind, work):
        log(f"[{kind.upper()}] started")
        start = time.perf_counter()
        try:
            outcome = work()
            self._update(state="done", step="done", result=outcome)
            log(f"[{kind.upper()}] finished in {time.perf_counter() - start:.1f} s")
        except NodeError as error:
            log(f"[{kind.upper()}] [ERROR] {error}")
            self._update(state="failed", error=str(error))
        except Exception as error:
            traceback.print_exc()
            self._update(state="failed", error=f"{type(error).__name__}: {error}")

    def _update(self, **values):
        with self._lock:
            self._job.update(values)

    def _capture(self):
        config = Config()
        start = time.perf_counter()
        # A clock that was set back must not lead to an existing folder.
        name = base = datetime.now().strftime("%Y%m%d_%H%M%S")
        for number in range(2, 1000):
            if not (CAPTURES_DIR / name).exists():
                break
            name = f"{base}_{number}"
        folder = CAPTURES_DIR / name

        decoder = BracketDecoder(config.camera)
        try:
            self._update(step="capturing")
            frames = capture_bracket(config.camera, folder, decoder.add)
            captured = time.perf_counter()
            write_json(
                folder / "capture.json",
                {"created_utc": utc_now(), "studio": config.studio_name, "frames": frames},
            )
            self._update(step="merging")
            rgb, clipped, merge_report = decoder.merge()
        except Exception:
            # An incomplete bracket cannot be processed again.
            decoder.close()
            shutil.rmtree(folder, ignore_errors=True)
            raise
        decoder.close()
        merged = time.perf_counter()

        self._update(step="processing")
        registry = LightRegistry(REGISTRY_FILE)
        result = process(rgb, clipped, merge_report, config, registry, load_points(SCAN_FILE))
        result.report["frames"] = frames
        result.report["seconds"] = {
            "capture": round(captured - start, 2),
            "remaining decoding and merge": round(merged - captured, 2),
            **result.report["seconds"],
        }

        self._update(step="publishing")
        sequence = self._publish(result, name, start)
        registry.save()

        if not config.node["keep_raw"]:
            shutil.rmtree(folder, ignore_errors=True)
        self._remove_old(CAPTURES_DIR, config.node["keep_captures"])
        self._remove_old(RESULTS_DIR, config.node["keep_results"])
        for warning in result.report["warnings"]:
            log(f"  [WARN] {warning}")
        return {"sequence": sequence}

    def _publish(self, result, capture_name, start):
        sequence = self._sequence + 1
        result.document["sequence"] = sequence
        result.document["capture_id"] = capture_name
        result.report["sequence"] = sequence
        result.report["capture_id"] = capture_name
        result.report["total_seconds"] = round(time.perf_counter() - start, 2)
        unfinished = RESULTS_DIR / f"unfinished_{sequence:06d}"
        write_result(result, unfinished)
        os.replace(unfinished, RESULTS_DIR / f"{sequence:06d}")
        with self._lock:
            self._sequence = sequence
        log(f"  result {sequence} published, {len(result.document['lights'])} light(s)")
        return sequence

    def _scan(self, add):
        config = Config()
        self._update(step="waiting for the camera rig")
        snapshot = request_snapshot(config.node["camera_rig"])
        self._update(step="converting")
        points = snapshot_to_points(snapshot, config.studio, config.geometry)
        views = 1
        registry = LightRegistry(REGISTRY_FILE)
        if add:
            stored = load_points(SCAN_FILE)
            if stored is None or registry.scan is None:
                raise NodeError("There is no scan to add to. Run setup_scan.sh without --add first.")
            points = thin_out(np.concatenate([stored, points]), config.geometry["voxel_m"])
            views = registry.scan["views"] + 1
        low, high = np.percentile(points, [1, 99], axis=0)
        description = {
            "created_utc": utc_now(),
            "views": views,
            "points": len(points),
            "extent_m": [[round(float(v), 2) for v in low], [round(float(v), 2) for v in high]],
        }
        save_points(SCAN_FILE, points)
        registry.start_scan(description, keep_lights=add)
        registry.save()
        log(f"  {len(points)} points from {views} view(s)")
        return description

    # ---- files ----------------------------------------------------------------

    @staticmethod
    def _result_numbers():
        return [int(p.name) for p in RESULTS_DIR.iterdir() if p.is_dir() and p.name.isdigit()]

    @staticmethod
    def _remove_old(folder, keep):
        """Deletes the oldest folders. Their names sort by age."""
        folders = sorted(p for p in folder.iterdir() if p.is_dir())
        for old in folders[: max(0, len(folders) - max(1, int(keep)))]:
            shutil.rmtree(old, ignore_errors=True)


def main():
    # The container writes as root. Without a mask, the files can also be
    # changed and deleted by the normal user of the host.
    os.umask(0)
    signal.signal(signal.SIGTERM, lambda *_: sys.exit(0))
    try:
        config = Config()
    except NodeError as error:
        log(f"[ERROR] {error}")
        return 1
    node = LightNode()
    server = make_server(node, int(config.node["port"]))
    log(f"Lighting node ready on port {config.node['port']}")
    log(f"  studio: {config.studio_name} | last result: {node.status()['sequence']}")
    if not config.pose_calibrated:
        log("  [WARN] The probe pose of this studio is not calibrated yet.")
    try:
        server.serve_forever()
    except KeyboardInterrupt:
        pass
    return 0


if __name__ == "__main__":
    sys.exit(main())
