"""Overlay the thermal matrix on the iPhone camera photo with the measured camera geometry.

Usage: python3 overlay.py <photo.heic> <visible.png> <out.jpg> [--band LOW HIGH] [--shift DX DY]
  visible.png   image 1 of the HEIC: swift extract_image.swift photo.heic 1 visible.png
  --band        paint only pixels between LOW and HIGH degrees C, in red
  --shift       extra offset in photo pixels, to correct parallax on near subjects

Needs numpy and Pillow. Geometry measured 2026-12-12 on an iPhone 16 Pro Max, 4 photos of a scene
50-100+ m away, phone upright: thermal FOV 41.7 x 53.9 deg (+-0.5), thermal picture turned 2.5 deg
clockwise, its centre 5 px right and 53 px up in a 1512x2016 photo. Rotation and offset depend on
how the camera sits in the port, so expect them to differ a little after a replug. For upside-down
captures the offset and rotation have not been measured.
"""
import math
import sys

import numpy as np
from PIL import Image

from thermalcam_read import read

THERMAL_SHORT_FOV = 41.7
CLOCKWISE_DEG = 2.5
CENTRE_OFFSET = (5 / 1512, -53 / 2016)  # fractions of the photo size


def option(name, count):
    if name not in sys.argv:
        return None
    at = sys.argv.index(name) + 1
    return [float(v) for v in sys.argv[at:at + count]]


def main() -> None:
    meta, rows = read(sys.argv[1])
    t = np.array(rows)
    photo = Image.open(sys.argv[2]).convert("RGB")
    visible = next(i for i in meta["images"] if i.get("role") == "visible")
    focal = (photo.height / 2) / math.tan(math.radians(visible["horizontalFOVDegrees"] / 2))
    scale = focal * math.tan(math.radians(THERMAL_SHORT_FOV / 2)) / (t.shape[1] / 2)

    band = option("--band", 2)
    if band:
        mask = (t >= band[0]) & (t <= band[1])
        rgb = np.zeros((*t.shape, 3), np.uint8)
        rgb[..., 0] = 255
        alpha = np.where(mask, 170, 0).astype(np.uint8)
    else:
        low, high = np.percentile(t, [2, 99.5])
        x = np.clip((t - low) / max(high - low, 1e-6), 0, 1)
        stops = [0, 0.25, 0.5, 0.75, 1]
        rgb = np.stack([np.interp(x, stops, c) for c in
                        ([0, 87, 188, 249, 252], [0, 16, 55, 142, 255], [4, 110, 84, 9, 164])], -1).astype(np.uint8)
        alpha = np.full(t.shape, 150, np.uint8)
    layer = Image.fromarray(np.dstack([rgb, alpha]), "RGBA")

    dx, dy = option("--shift", 2) or (0, 0)
    cx = photo.width * (0.5 + CENTRE_OFFSET[0]) + dx
    cy = photo.height * (0.5 + CENTRE_OFFSET[1]) + dy
    a = math.radians(CLOCKWISE_DEG)
    c, s = math.cos(a) / scale, math.sin(a) / scale
    # Output (photo) pixel -> matrix pixel.
    inverse = (c, s, t.shape[1] / 2 - c * cx - s * cy, -s, c, t.shape[0] / 2 + s * cx - c * cy)
    warped = layer.transform(photo.size, Image.Transform.AFFINE, inverse, Image.Resampling.BILINEAR)
    Image.alpha_composite(photo.convert("RGBA"), warped).convert("RGB").save(sys.argv[3], quality=90)
    print(f"saved {sys.argv[3]}; scale {scale:.2f} photo px per thermal px")


if __name__ == "__main__":
    main()
