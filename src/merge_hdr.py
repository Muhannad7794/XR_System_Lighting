"""
merge_hdr.py

Merges the frames of a bracket into one high dynamic range (HDR) image.

The sensor is linear, so (signal / exposure time) is the same light value in
every frame that is not clipped. For each pixel, the frames without clipping are
combined as

    light = sum of the signals / sum of the exposure times

This is the best estimate when the noise comes from the random arrival of light:
long exposures collect more light and automatically count more. The unit is
sensor counts per second.
"""

import numpy as np

from common import NodeError

# A frame pair is compared only where the shorter exposure has at least this
# signal (sensor counts), so that noise does not dominate the comparison.
MIN_COMPARE_SIGNAL = 200.0
MIN_COMPARE_PIXELS = 200


class HdrMerger:
    """Adds frames one at a time, from the shortest to the longest exposure, so
    that only the running sums and the previous frame are kept in memory."""

    def __init__(self):
        self._signal = None
        self._time = None
        self._shortest = None
        self._previous = None
        self.to_rgb = None
        self.frame_reports = []
        self.pair_reports = []

    def add(self, frame, exposure_s, label):
        if self._previous is not None and exposure_s <= self._previous[1]:
            raise NodeError("The frames must be added from the shortest to the longest exposure.")
        valid = ~frame.clipped
        if self._signal is None:
            self._signal = np.zeros_like(frame.signal)
            self._time = np.zeros(frame.clipped.shape, dtype=np.float32)
            self._shortest = frame.signal / exposure_s
            self.to_rgb = frame.to_rgb
        elif frame.signal.shape != self._signal.shape:
            raise NodeError("The frames of the bracket have different sizes.")
        self._signal += frame.signal * valid[:, :, None]
        self._time += valid * np.float32(exposure_s)
        self.frame_reports.append(
            {"shutter": label, "clipped_percent": round(100.0 * frame.clipped.mean(), 4)}
        )
        if self._previous is not None:
            self.pair_reports.append(self._compare(frame, exposure_s, label))
        self._previous = (frame, exposure_s, label)

    def _compare(self, frame, exposure_s, label):
        """Ratio between the light values of two neighbouring exposures. A
        median away from 1 points to a wrong exposure time or to flicker."""
        shorter, shorter_s, shorter_label = self._previous
        green, green_shorter = frame.signal[:, :, 1], shorter.signal[:, :, 1]
        usable = ~frame.clipped & ~shorter.clipped & (green_shorter > MIN_COMPARE_SIGNAL)
        report = {"frames": [shorter_label, label], "pixels": int(usable.sum())}
        if report["pixels"] < MIN_COMPARE_PIXELS:
            report.update(ratio_median=None, ratio_p10=None, ratio_p90=None)
            return report
        ratio = (green_shorter[usable] / shorter_s) / (green[usable] / exposure_s)
        low, median, high = np.percentile(ratio, [10, 50, 90])
        report.update(
            ratio_median=round(float(median), 4),
            ratio_p10=round(float(low), 4),
            ratio_p90=round(float(high), 4),
        )
        return report

    def result(self):
        """Returns the HDR image in linear sRGB and the mask of pixels that are
        clipped even in the shortest exposure."""
        if self._signal is None:
            raise NodeError("The bracket contains no frames.")
        clipped = self._time == 0
        camera_rgb = self._signal / np.where(clipped, 1.0, self._time)[:, :, None]
        # The shortest exposure gives a lower limit for pixels clipped everywhere.
        camera_rgb[clipped] = self._shortest[clipped]
        rgb = camera_rgb @ self.to_rgb.T
        np.maximum(rgb, 0.0, out=rgb)
        return rgb.astype(np.float32), clipped
