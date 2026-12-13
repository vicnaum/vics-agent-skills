"""Redraw the iPhone camera photo as seen from the thermal camera. The thermal picture stays untouched.

Usage: python3 photo_to_thermal.py <photo.heic> <visible.png> <out.png> [--blend mix.png] [--edges edges.png] [--heat heat.png]
  out.png     the camera photo in the thermal picture's framing, 768x1024 (4x the matrix)
  --blend     thermal colours and photo mixed half and half
  --edges     thermal colours with the photo's fine detail drawn in
  --heat      the thermal colours alone, same size

Pixel (x, y) of the result is matrix position (x / 4, y / 4). Transparent = the iPhone camera could not
see that place (hidden behind something nearer) or it lies outside the photo. Needs LiDAR distances.
"""
import sys

import numpy as np
from PIL import Image

from align import _smooth, nominal_pose
from depth_overlay import ACCEPT, Geometry, fill_holes, fit_seating, resize
from thermalcam_read import read, read_depth

UP = 4                            # result pixels per matrix pixel


def clean_edges(d):
    """Object edges in a distance map carry in-between values that belong to neither side; give each
    such pixel the nearer or farther neighbour, whichever is closer to it."""
    low, high = d.copy(), d.copy()
    for dy in (-2, 0, 2):
        for dx in (-2, 0, 2):
            n = np.roll(np.roll(d, dy, 0), dx, 1)
            low, high = np.minimum(low, n), np.maximum(high, n)
    jump = high > low * 1.12
    return np.where(jump, np.where(d - low < high - d, low, high), d)


def render(meta, t, photo, depth):
    raw = np.array([[np.nan if v is None else v for v in row] for row in depth], dtype=float)
    distance = fill_holes(raw)
    geometry = Geometry(meta, *photo.size)
    nominal = nominal_pose(meta, *photo.size)
    pose, score = fit_seating(geometry, t, photo, distance, np.isfinite(raw), nominal)
    if score < ACCEPT:
        pose = nominal
    d = resize(clean_edges(distance), *photo.size)
    x, y = geometry.to_matrix(d, pose)
    h, w = t.shape[0] * UP, t.shape[1] * UP
    i, j = np.floor((y + 0.5) * UP).astype(int).ravel(), np.floor((x + 0.5) * UP).astype(int).ravel()
    colour = np.asarray(photo, dtype=float).reshape(-1, 3)
    z = d.ravel()
    # Nearest first: the distance each result pixel shows, then the mean colour of what lies there.
    front = np.full((h + 2, w + 2), np.inf)
    ok = (i >= -1) & (i <= h) & (j >= -1) & (j <= w)
    i, j, z, colour = i[ok] + 1, j[ok] + 1, z[ok], colour[ok]
    np.minimum.at(front, (i, j), z)
    grown = front.copy()          # a near surface must not be seen through between its own samples
    for dy in (-1, 0, 1):
        for dx in (-1, 0, 1):
            grown = np.minimum(grown, np.roll(np.roll(front, dy, 0), dx, 1))
    keep = z <= grown[i, j] * 1.06
    total, count = np.zeros((h + 2, w + 2, 3)), np.zeros((h + 2, w + 2))
    np.add.at(count, (i[keep], j[keep]), 1)
    for c in range(3):
        np.add.at(total[..., c], (i[keep], j[keep]), colour[keep, c])
    total, count = total[1:-1, 1:-1], count[1:-1, 1:-1]
    out = total / np.maximum(count, 1)[..., None]
    have = count > 0
    for _ in range(2):            # close single-pixel gaps between samples, nothing larger
        s, n = np.zeros_like(out), np.zeros_like(count)
        for dy, dx in ((0, 1), (0, -1), (1, 0), (-1, 0)):
            k = np.roll(np.roll(have, dy, 0), dx, 1).astype(float)
            s += np.roll(np.roll(out, dy, 0), dx, 1) * k[..., None]
            n += k
        new = ~have & (n >= 2)
        out[new] = s[new] / n[new][:, None]
        have |= new
    return out, have, pose, score


def inferno(t):
    low, high = np.percentile(t, [1, 99.7])
    x = np.clip((t - low) / max(high - low, 1e-6), 0, 1)
    return np.stack([np.interp(x, [0, 0.25, 0.5, 0.75, 1], v) for v in
                     ([0, 87, 188, 249, 252], [0, 16, 55, 142, 255], [4, 110, 84, 9, 164])], -1)


def save(picture, flag):
    if flag in sys.argv:
        Image.fromarray(picture.clip(0, 255).astype(np.uint8)).save(sys.argv[sys.argv.index(flag) + 1])


def main() -> None:
    depth = read_depth(sys.argv[1])
    if depth is None:
        raise SystemExit("no distances in this photo")
    meta, rows = read(sys.argv[1])
    t = np.array(rows, dtype=float)
    photo = Image.open(sys.argv[2]).convert("RGB")
    out, have, pose, score = render(meta, t, photo, depth)
    size = (out.shape[1], out.shape[0])
    Image.fromarray(np.dstack([out, have * 255.0]).astype(np.uint8), "RGBA").save(sys.argv[3])
    heat = np.asarray(Image.fromarray(inferno(t).astype(np.uint8)).resize(size, Image.Resampling.BICUBIC), dtype=float)
    save(heat, "--heat")
    save(np.where(have[..., None], 0.5 * heat + 0.5 * out, heat), "--blend")
    grey = np.where(have, out.mean(-1), 0)
    weight = _smooth(have.astype(float), 2.0)
    detail = np.where(have & (weight > 0.95), grey - _smooth(grey, 2.0) / np.maximum(weight, 1e-6), 0)
    save(heat + np.clip(detail * 2.2, -70, 70)[..., None], "--edges")
    print(f"saved {sys.argv[3]}: {have.mean():.0%} of the thermal picture has a photo; seating {pose[0]:+.1f} deg, "
          f"{pose[1]:+.0f},{pose[2]:+.0f} px, score {score:.2f}")


if __name__ == "__main__":
    main()
