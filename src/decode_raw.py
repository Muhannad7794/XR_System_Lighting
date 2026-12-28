"""
decode_raw.py

Reads a RAW file into linear camera RGB.

A camera sensor measures only one colour per pixel, in a repeating 2 x 2 tile
with one red, two green and one blue pixel. Each tile becomes one RGB pixel, so
the output has half the width and height of the sensor. No interpolation, white
balance or tone curve is applied: the values stay proportional to the light.
"""

from dataclasses import dataclass

import cv2
import numpy as np
import rawpy

from common import XYZ_FROM_RGB, NodeError


@dataclass
class RawFrame:
    signal: np.ndarray  # H x W x 3, float32, sensor counts above the black level
    clipped: np.ndarray  # H x W, bool, at least one colour reached saturation
    to_rgb: np.ndarray  # 3 x 3, camera RGB to linear sRGB


def decode_raw(path, camera_config):
    try:
        with rawpy.imread(str(path)) as raw:
            if raw.raw_pattern is None or raw.raw_pattern.shape != (2, 2):
                raise NodeError("Only RAW files with a 2 x 2 colour pattern are supported.")
            mosaic = raw.raw_image_visible
            tile = raw.raw_colors_visible[:2, :2].copy()
            names = raw.color_desc.decode()
            file_black = list(raw.black_level_per_channel)
            file_white = raw.white_level
            xyz_to_camera = np.array(raw.rgb_xyz_matrix, dtype=float)[:3, :3]
            return _split_mosaic(
                mosaic, tile, names, file_black, file_white, xyz_to_camera, camera_config
            )
    except rawpy.LibRawError as error:
        raise NodeError(f"Cannot read the RAW file {path}: {error}") from None


def _split_mosaic(mosaic, tile, names, file_black, file_white, xyz_to_camera, config):
    height, width = mosaic.shape[0] // 2 * 2, mosaic.shape[1] // 2 * 2
    white = float(config.get("saturation_level") or file_white)
    clip_fraction = float(config.get("clip_fraction", 0.95))

    signal = np.zeros((height // 2, width // 2, 3), dtype=np.float32)
    clipped = np.zeros((height // 2, width // 2), dtype=bool)
    counts = [0, 0, 0]
    for row in range(2):
        for column in range(2):
            index = int(tile[row, column])
            channel = "RGB".index(names[index])
            black = config.get("black_level")
            black = float(file_black[index] if black is None else black)
            plane = mosaic[row:height:2, column:width:2]
            signal[:, :, channel] += plane.astype(np.float32) - black
            clipped |= plane >= black + clip_fraction * (white - black)
            counts[channel] += 1
    if 0 in counts:
        raise NodeError("The RAW file has no red, green or blue pixels.")
    for channel, count in enumerate(counts):
        if count > 1:
            signal[:, :, channel] /= count

    # A saturated pixel can also affect its direct neighbours.
    clipped = cv2.dilate(clipped.astype(np.uint8), np.ones((3, 3), np.uint8)) > 0
    return RawFrame(signal, clipped, colour_matrix(xyz_to_camera, config))


def colour_matrix(xyz_to_camera, config):
    """Matrix from camera RGB to linear sRGB.

    A measured matrix in camera.json has priority. Otherwise the matrix stored
    for this camera model in LibRaw is used. It is scaled so that neutral
    daylight (D65) with a green camera signal of 1 becomes RGB (1, 1, 1).
    """
    if config.get("colour_matrix") is not None:
        return np.array(config["colour_matrix"], dtype=np.float32).reshape(3, 3)
    if not np.any(xyz_to_camera):
        raise NodeError(
            "LibRaw has no colour data for this camera. Enter a colour_matrix in camera.json."
        )
    camera_from_rgb = xyz_to_camera @ XYZ_FROM_RGB
    green_of_white = camera_from_rgb.sum(axis=1)[1]
    return (np.linalg.inv(camera_from_rgb) * green_of_white).astype(np.float32)
