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
from geometry import (
    Scan,
    SweepCollector,
    ceiling_height,
    load_scan,
    request_snapshot,
    room_turn,
    save_scan,
    snapshot_to_scan,
    thin_out,
)
from server import make_server
from state import LightRegistry

# Longest sweep, in seconds. It also ends a sweep whose client was closed.
SWEEP_LIMIT_S = 120.0

# Largest accepted height error of the tracking, in metres.
MAX_HEIGHT_SHIFT_M = 0.4

# Largest difference of the room angle between two views of one scan, in degrees.
MAX_TURN_CHANGE_DEG = 5.0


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
        self._stop_sweep = threading.Event()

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

    def start_scan(self, add, sweep):
        self._stop_sweep.clear()
        return self._start("scan", lambda: self._scan(add, sweep))

    def stop_sweep(self):
        self._stop_sweep.set()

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
        result = process(rgb, clipped, merge_report, config, registry, load_scan(SCAN_FILE))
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

    def _scan(self, add, sweep):
        config = Config()
        registry = LightRegistry(REGISTRY_FILE)
        stored = load_scan(SCAN_FILE) if add else None
        if add and (stored is None or registry.scan is None):
            raise NodeError("There is no scan to add to. Run setup_scan.sh without --add first.")
        self._update(step="waiting for the camera rig")
        if sweep:
            scan = self._sweep(config)
        else:
            snapshot = request_snapshot(config.node["camera_rig"])
            self._update(step="converting")
            scan = snapshot_to_scan(snapshot, config.studio, config.geometry)

        if add:
            # An added view belongs to the same tracking session.
            turn = registry.scan["room_turn_deg"]
            shift = registry.scan["height_shift_m"]
            corrected = registry.scan["height_corrected"]
            measured = room_turn(scan.points)
            if measured is not None and abs(measured - turn) > MAX_TURN_CHANGE_DEG:
                raise NodeError(
                    f"The room is turned by {measured:.1f} degrees in this view, but by {turn:.1f} "
                    "in the last scan. The rig was probably restarted: scan without --add."
                )
        else:
            turn, shift, corrected = self._align(scan, config)
        scan.points[:, 2] += shift
        for view in scan.views:
            view.position[2] += shift
        if add:
            points = np.concatenate([stored.points, scan.points])
            scan = Scan(thin_out(points, config.geometry["voxel_m"]), stored.views + scan.views)

        low, high = np.percentile(scan.points, [1, 99], axis=0)
        description = {
            "created_utc": utc_now(),
            "views": len(scan.views),
            "points": len(scan.points),
            "room_turn_deg": round(turn, 2),
            "height_shift_m": round(shift, 3),
            "height_corrected": corrected,
            "extent_m": [[round(float(v), 2) for v in low], [round(float(v), 2) for v in high]],
        }
        save_scan(SCAN_FILE, scan)
        registry.start_scan(description, keep_lights=add)
        registry.save()
        log(f"  {len(scan.points)} points from {len(scan.views)} view(s)")
        return description

    def _align(self, scan, config):
        """Measures the angle between the room and the start direction of the
        rig, and the height error of the tracking from the known ceiling."""
        turn = room_turn(scan.points)
        if turn is None:
            raise NodeError(
                "The direction of the room is not clear in this scan. "
                "Show the camera rig more of the walls, for example with --sweep."
            )
        shift, corrected = 0.0, False
        expected = config.studio.get("ceiling_height_m")
        measured = ceiling_height(scan.points) if expected is not None else None
        if measured is not None:
            shift, corrected = expected - measured, True
            if abs(shift) > MAX_HEIGHT_SHIFT_M:
                raise NodeError(
                    f"The ceiling is at {measured:.2f} m in the scan, but at {expected:.2f} m in "
                    "studio.json. Check ceiling_height_m, or restart the rig software."
                )
        log(f"  room turned by {turn:.1f} degrees, height corrected by {100 * shift:.0f} cm")
        if expected is not None and not corrected:
            log("  [WARN] The ceiling is not visible in this scan, the height is not corrected.")
        return turn, shift, corrected

    def _sweep(self, config):
        """Collects frames until the sweep is stopped or the time is over."""
        collector = SweepCollector(config.studio, config.geometry)
        end = time.monotonic() + SWEEP_LIMIT_S
        failures = 0
        while not self._stop_sweep.is_set() and time.monotonic() < end:
            try:
                collector.add(request_snapshot(config.node["camera_rig"], frames=1))
                failures = 0
            except NodeError:
                # A single lost frame does not matter during a sweep.
                failures += 1
                if failures >= 5:
                    raise
                time.sleep(0.2)
            self._update(step=f"scanning, {collector.used} frames")
        self._update(step="converting")
        log(f"  sweep: {collector.used} frames used, {collector.skipped} too fast")
        return collector.result()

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
