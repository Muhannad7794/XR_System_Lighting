"""
state.py

Remembers the lights between captures.

A light keeps its number, position, tilt, size and type as long as it is found in the
same direction. A capture without a new scan can therefore update brightness and
colour while the position stays valid.

New scans and new lights
------------------------
A scan describes the room at one moment. The first capture after a scan uses it
to position the lights, then the scan is "closed". A light that appears later in
a new direction was switched on, added or moved, and the scan cannot tell which.
Its position therefore stays unknown until the next scan, and the report asks
for one.
"""

import numpy as np

from common import angle_deg, read_json, write_json

# Fields that are measured once per scan and then reused.
FIXED_FIELDS = (
    "position_m",
    "distance_m",
    "position_source",
    "normal",
    "normal_source",
    "width_axis",
    "size_m",
    "type",
    "type_reason",
)


class LightRegistry:
    def __init__(self, path):
        self.path = path
        self._clear()
        if path.is_file():
            stored = read_json(path)
            self.lights = stored["lights"]
            self.next_id = stored["next_id"]
            self.scan_open = stored["scan_open"]
            self.scan = stored["scan"]
            if self.scan is not None and "room_turn_deg" not in self.scan:
                # Written by an earlier version: a new scan is needed.
                next_id = self.next_id
                self._clear()
                self.next_id = next_id

    def _clear(self):
        self.lights = []  # dictionaries: id, direction and FIXED_FIELDS
        self.next_id = 1
        self.scan_open = False  # True between a scan and the next capture
        self.scan = None  # description of the last scan

    def save(self):
        write_json(
            self.path,
            {
                "scan": self.scan,
                "scan_open": self.scan_open,
                "next_id": self.next_id,
                "lights": self.lights,
            },
        )

    def start_scan(self, description, keep_lights):
        """Called after a scan. A complete scan forgets all lights, an added
        view only allows missing positions to be filled in."""
        next_id = self.next_id
        if not keep_lights:
            self._clear()
            # Numbers are not reused, so an old light is never mistaken for a
            # new one.
            self.next_id = next_id
        self.scan = description
        self.scan_open = True

    def match(self, directions, max_angle_deg):
        """Assigns each measured direction to a stored light, closest pairs
        first. Returns one stored light or None per direction."""
        pairs = []
        for i, direction in enumerate(directions):
            for j, light in enumerate(self.lights):
                angle = float(angle_deg(direction, np.array(light["direction"])))
                if angle <= max_angle_deg:
                    pairs.append((angle, i, j))
        result = [None] * len(directions)
        used = set()
        for _, i, j in sorted(pairs):
            if result[i] is None and j not in used:
                result[i] = self.lights[j]
                used.add(j)
        return result

    def add(self, direction):
        light = {"id": self.next_id, "direction": [float(v) for v in direction]}
        light.update({name: None for name in FIXED_FIELDS})
        self.next_id += 1
        self.lights.append(light)
        return light
