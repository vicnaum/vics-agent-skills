"""Overlay the temperatures on the iPhone camera photo, every part shifted by its own LiDAR distance.

Usage: python3 depth_overlay.py <photo.heic> <visible.png> <out.jpg> [--band LOW HIGH] [--npy temps.npy]
  visible.png   image 1 of the HEIC: swift extract_image.swift photo.heic 1 visible.png
  --band        paint only pixels between LOW and HIGH degrees C, in red
  --npy         also save degrees C per photo pixel at the distance map's size (576x768), NaN = unknown

Near and far objects line up at the same time, unlike with overlay.py. Only for photos that carry
distances (iPhones with LiDAR, app from 2026-12-13 on). Left out on purpose: places the thermal
camera can't see because something nearer is in the way, and the photo's border outside its view.
How the camera sits in the port (turn and offset) is fitted per photo within a small range.
Needs numpy and Pillow.
"""
import math
import sys

import numpy as np
from PIL import Image

from align import LENS_BELOW_M, LENS_LEFT_M, _edges, nominal_pose, photo_scale, visible_info
from thermalcam_read import read, read_depth

ACCEPT = 0.14                     # direction score below which the fitted seating is not trusted
                                  # (right pairs 0.16-0.36, wrong pairs at most 0.13)
USUAL = (1.5, 20, 20)             # how far the seating usually differs: degrees, px right, px down


def fill_holes(d):
    """Places without a value (glass, object edges) take the nearest measured distance around them."""
    d = np.where(np.isfinite(d), d, 0.0)
    known = d > 0
    if not known.any():
        raise SystemExit("no distances were measured in this photo (lens covered?): use overlay.py")
    while not known.all():
        total, n = np.zeros_like(d), np.zeros_like(d)
        for axis in (0, 1):
            for step in (1, -1):
                v, k = np.roll(d * known, step, axis), np.roll(known, step, axis).astype(float)
                edge = [slice(None), slice(None)]
                edge[axis] = 0 if step == 1 else -1
                v[tuple(edge)] = k[tuple(edge)] = 0
                total += v
                n += k
        new = ~known & (n > 0)
        d[new] = total[new] / n[new]
        known |= new
    return d


class Geometry:
    def __init__(self, meta, width, height):
        self.width, self.height = width, height
        info = visible_info(meta)
        inner = info.get("intrinsics") or {}
        fov = math.radians(info["horizontalFOVDegrees"] / 2)
        self.focal = inner.get("focalLengthX") or height / 2 / math.tan(fov) * 1.018
        offset = meta.get("geometry", {}).get("lensOffset") or {}
        turn = -1 if meta.get("capture", {}).get("orientation") == "upsideDown" else 1
        self.right = offset.get("xMillimetres", -LENS_LEFT_M * 1000 * turn) / 1000
        self.down = offset.get("yMillimetres", LENS_BELOW_M * 1000 * turn) / 1000
        self.scale = photo_scale(meta, height)

    def to_matrix(self, distance, pose):
        """Matrix coordinates (x, y) for a grid of distances that covers the whole photo."""
        clockwise, dx, dy = pose
        h, w = distance.shape
        y, x = np.mgrid[0:h, 0:w] + 0.5
        x = x * self.width / w - self.width / 2 - dx - self.focal * self.right / distance
        y = y * self.height / h - self.height / 2 - dy - self.focal * self.down / distance
        a = math.radians(clockwise)
        c, s = math.cos(a) / self.scale, math.sin(a) / self.scale
        return 96 + c * x + s * y - 0.5, 128 - s * x + c * y - 0.5


def sample(a, x, y):
    """Bilinear values and where they exist."""
    inside = (x >= 0) & (y >= 0) & (x < a.shape[1] - 1) & (y < a.shape[0] - 1)
    i, j = np.where(inside, y, 0).astype(int), np.where(inside, x, 0).astype(int)
    fy, fx = np.where(inside, y - i, 0), np.where(inside, x - j, 0)
    return ((a[i, j] * (1 - fx) + a[i, j + 1] * fx) * (1 - fy)
            + (a[i + 1, j] * (1 - fx) + a[i + 1, j + 1] * fx) * fy), inside


def fit_seating(geometry, t, photo, distance, measured, start):
    """(pose, score). Edges are taken in the thermal picture itself, never after the shift: the shift
    would add false edges wherever the distance jumps."""
    grey = np.asarray(photo.convert("L").resize((288, 384), Image.Resampling.BOX), dtype=float)
    _, u, v = _edges(grey, 1.5)
    _, a, b = _edges(t, 1.1)
    pick = np.s_[::2, ::2]
    d, known, u, v = (z[pick] for z in (resize(distance, 288, 384), resize(measured, 288, 384), u, v))

    def score(pose):
        x, y = geometry.to_matrix(d, pose)
        p, ok = sample(a, x, y)
        q, _ = sample(b, x, y)
        ok &= known > 0.5
        p, q, r, s = p[ok], q[ok], u[ok], v[ok]
        return float((p * r + q * s).sum() / math.sqrt((p * p + q * q).sum() * (r * r + s * s).sum() + 1e-9))

    k = geometry.height / 2016
    def rated(pose):
        # One photo alone can pull the fit off by dozens of pixels; stay near the usual seating
        # unless the picture clearly says otherwise.
        away = ((pose[0] - start[0]) / USUAL[0], (pose[1] - start[1]) / k / USUAL[1], (pose[2] - start[2]) / k / USUAL[2])
        return score(pose) - 0.015 * sum(z * z for z in away)

    best = max((rated((start[0] + r, start[1] + x * k, start[2] + y * k)), r, x * k, y * k)
               for r in (-2.5, -1.25, 0, 1.25, 2.5) for x in range(-48, 49, 12) for y in range(-60, 61, 12))
    value, pose = best[0], [start[0] + best[1], start[1] + best[2], start[2] + best[3]]
    step = [0.6, 6 * k, 6 * k]
    while step[1] > 1:
        moved = False
        for i in range(3):
            for sign in (1, -1):
                trial = list(pose)
                trial[i] += sign * step[i]
                new = rated(trial)
                if new > value:
                    value, pose, moved = new, trial, True
        if not moved:
            step = [s / 2 for s in step]
    return tuple(pose), score(pose)


def resize(a, width, height):
    return np.asarray(Image.fromarray(np.asarray(a, dtype=np.float32)).resize((width, height), Image.Resampling.NEAREST), dtype=float)


def temperatures(meta, t, photo, depth):
    """Degrees C for every pixel of the distance map (NaN = unknown), pose, score."""
    raw = np.array([[np.nan if v is None else v for v in row] for row in depth], dtype=float)
    distance = fill_holes(raw)
    geometry = Geometry(meta, *photo.size)
    nominal = nominal_pose(meta, *photo.size)
    pose, score = fit_seating(geometry, t, photo, distance, np.isfinite(raw), nominal)
    if score < ACCEPT:
        pose = nominal
    x, y = geometry.to_matrix(distance, pose)
    out, ok = sample(t, x, y)
    # What the thermal camera sees in each of its pixels is the nearest thing there.
    i, j = np.clip(np.round(y).astype(int), 0, 255), np.clip(np.round(x).astype(int), 0, 191)
    nearest = np.full(t.shape, np.inf)
    np.minimum.at(nearest, (i[ok], j[ok]), distance[ok])
    ok &= distance < nearest[i, j] * 1.15
    return np.where(ok, out, np.nan), pose, score


def main() -> None:
    depth = read_depth(sys.argv[1])
    if depth is None:
        raise SystemExit("no distances in this photo: use overlay.py")
    meta, rows = read(sys.argv[1])
    t = np.array(rows, dtype=float)
    photo = Image.open(sys.argv[2]).convert("RGB")
    celsius, pose, score = temperatures(meta, t, photo, depth)
    if "--npy" in sys.argv:
        np.save(sys.argv[sys.argv.index("--npy") + 1], celsius.astype(np.float32))
    c = resize(celsius, *photo.size)
    seen = np.isfinite(c)
    if "--band" in sys.argv:
        at = sys.argv.index("--band")
        low, high = float(sys.argv[at + 1]), float(sys.argv[at + 2])
        colour = np.zeros((*c.shape, 3))
        colour[..., 0] = 255
        alpha = np.where(seen & (c >= low) & (c <= high), 0.65, 0)
    else:
        low, high = np.percentile(t, [2, 99.5])
        x = np.clip((np.where(seen, c, low) - low) / max(high - low, 1e-6), 0, 1)
        colour = np.stack([np.interp(x, [0, 0.25, 0.5, 0.75, 1], v) for v in
                           ([0, 87, 188, 249, 252], [0, 16, 55, 142, 255], [4, 110, 84, 9, 164])], -1)
        alpha = np.where(seen, 0.6, 0)
    base = np.asarray(photo, dtype=float)
    Image.fromarray((base * (1 - alpha[..., None]) + colour * alpha[..., None]).astype(np.uint8)).save(sys.argv[3], quality=90)
    trusted = "fitted" if score >= ACCEPT else "typical values, the fit was too weak"
    print(f"saved {sys.argv[3]}: shifted by distance, {np.isfinite(celsius).mean():.0%} of the photo has temperatures; "
          f"seating {trusted}: {pose[0]:+.1f} deg, {pose[1]:+.0f},{pose[2]:+.0f} px, score {score:.2f}")


if __name__ == "__main__":
    main()
