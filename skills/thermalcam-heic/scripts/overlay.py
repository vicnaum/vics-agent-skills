"""Overlay the thermal matrix on the iPhone camera photo.

Usage: python3 overlay.py <photo.heic> <visible.png> <out.jpg> [--band LOW HIGH] [--nominal] [--force] [--shift DX DY]
  visible.png   image 1 of the HEIC: swift extract_image.swift photo.heic 1 visible.png
  --band        paint only pixels between LOW and HIGH degrees C, in red
  --nominal     skip the automatic alignment and use the typical rotation and offset
  --force       use the automatic alignment even when it found no match
  --shift       extra offset in photo pixels, for a manual correction

By default align.py finds rotation and offset from the edges both images share. A weak match is still
used and labelled BEST FIT. With no match at all (blank wall, covered lens) the typical values are
used and the output says so.
Needs numpy and Pillow.
"""
import math
import sys

import numpy as np
from PIL import Image

from align import fit, nominal_pose, photo_scale
from thermalcam_read import read

def option(name, count):
    if name not in sys.argv:
        return None
    at = sys.argv.index(name) + 1
    return [float(v) for v in sys.argv[at:at + count]]


def main() -> None:
    meta, rows = read(sys.argv[1])
    t = np.array(rows)
    photo = Image.open(sys.argv[2]).convert("RGB")
    scale = photo_scale(meta, photo.height)
    clockwise, ox, oy = nominal_pose(meta, *photo.size)
    how = "typical rotation and offset (not fitted to this photo)"
    if "--nominal" not in sys.argv:
        got = fit(meta, rows, photo)
        quality = f"direction {got['direction']:.2f}, margin {got['margin']:.2f}"
        if got["quality"] != "none" or "--force" in sys.argv:
            clockwise, ox, oy = got["clockwise"], got["dx"], got["dy"]
            how = {"good": "fitted to this photo",
                   "best-fit": "BEST FIT, weak match: objects at other distances will be off, check by eye",
                   "none": "UNRELIABLE fit, forced"}[got["quality"]] + f" ({quality})"
        else:
            how += f"; automatic alignment rejected ({quality})"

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
    cx = photo.width / 2 + ox + dx
    cy = photo.height / 2 + oy + dy
    a = math.radians(clockwise)
    c, s = math.cos(a) / scale, math.sin(a) / scale
    # Output (photo) pixel -> matrix pixel.
    inverse = (c, s, t.shape[1] / 2 - c * cx - s * cy, -s, c, t.shape[0] / 2 + s * cx - c * cy)
    warped = layer.transform(photo.size, Image.Transform.AFFINE, inverse, Image.Resampling.BILINEAR)
    Image.alpha_composite(photo.convert("RGBA"), warped).convert("RGB").save(sys.argv[3], quality=90)
    print(f"saved {sys.argv[3]}: {how}; {clockwise:+.1f} deg, centre {ox + dx:+.0f},{oy + dy:+.0f} px, "
          f"scale {scale:.2f}")


if __name__ == "__main__":
    main()
