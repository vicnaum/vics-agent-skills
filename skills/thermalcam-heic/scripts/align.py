"""Find how the thermal matrix sits in the iPhone camera photo, from the two images themselves.

The scale is known (the thermal FOV is a property of the lens). Rotation and offset change with how
the camera sits in the port and, for near subjects, with distance (the lenses are 17.5 cm apart), so
they are searched by matching edges around the nominal values. Both the strength and the direction of
the edges are compared: strength alone also fits when the picture slides along a long line, and wrong
photos can reach the same strength score as right ones. Direction tells them apart.

Usage: python3 align.py <photo.heic> <visible.png>     # prints the fitted pose and its confidence
Needs numpy and Pillow.
"""
import math
import sys

import numpy as np
from PIL import Image

from thermalcam_read import read

THERMAL_SHORT_FOV = 41.7          # degrees, measured (+-0.5)
NOMINAL_CLOCKWISE = 2.5           # degrees, one seating of the camera
NOMINAL_OFFSET = (5 / 1512, -53 / 2016)  # matrix centre from photo centre, upright phone, far scene
# Thermal lens relative to the 1x lens, measured on a photo of the assembled phone (iPhone 16 Pro Max
# with the USB-C adapter) against Apple's dimensional drawing; about +-2 mm, upright phone.
LENS_BELOW_M = 0.174
LENS_LEFT_M = 0.021               # left as the photographer sees it
NEAREST_M = 0.4                   # nearest subject the search allows for
GRID_HEIGHT = 384                 # photo rows used for matching


def visible_info(meta):
    for image in meta["images"]:
        if isinstance(image, dict) and image.get("role") == "visible":
            return image
    raise SystemExit("this photo has no camera image")


def nominal_pose(meta, width, height):
    """(clockwise degrees, dx, dy) in photo pixels for a far scene."""
    dx, dy = NOMINAL_OFFSET[0] * width, NOMINAL_OFFSET[1] * height
    if meta.get("capture", {}).get("orientation") == "upsideDown":
        dx, dy = -dx, -dy         # both pictures are stored turned by 180 degrees
    return NOMINAL_CLOCKWISE, dx, dy


def photo_scale(meta, height):
    """Photo pixels per thermal pixel."""
    focal = (height / 2) / math.tan(math.radians(visible_info(meta)["horizontalFOVDegrees"] / 2))
    return focal * math.tan(math.radians(THERMAL_SHORT_FOV / 2)) / 96


def _smooth(a, sigma):
    radius = int(3 * sigma + 1)
    k = np.exp(-0.5 * (np.arange(-radius, radius + 1) / sigma) ** 2)
    k /= k.sum()
    for axis in (0, 1):
        pad = [(radius, radius) if i == axis else (0, 0) for i in (0, 1)]
        a = np.apply_along_axis(np.convolve, axis, np.pad(a, pad, mode="edge"), k, "valid")
    return a


def _edges(a, sigma):
    """Edge strength, and edge direction as a doubled angle (a dark-to-light edge equals light-to-dark)."""
    gy, gx = np.gradient(_smooth(a, sigma))
    g = np.hypot(gx, gy) + 1e-9
    w = np.sqrt(np.minimum(g, np.percentile(g, 98)))
    c, s = gx / g, gy / g
    return w, w * (c * c - s * s), w * 2 * c * s


def _fast_length(n):
    while True:
        m = n
        for f in (2, 3, 5):
            while m % f == 0:
                m //= f
        if m == 1:
            return n
        n += 1


def _warp(a, scale, clockwise, size):
    """Place the matrix, scaled and turned about its centre, in the middle of a size x size array."""
    r = math.radians(clockwise)
    c, s = math.cos(r) / scale, math.sin(r) / scale
    h, w = a.shape
    m = size / 2
    inverse = (c, s, w / 2 - (c + s) * m, -s, c, h / 2 + (s - c) * m)
    return np.asarray(Image.fromarray(a.astype(np.float32)).transform(
        (size, size), Image.Transform.AFFINE, inverse, Image.Resampling.BILINEAR), dtype=np.float64)


def fit(meta, celsius, photo):
    """Returns dict(clockwise, dx, dy, score, direction, margin, quality). Offsets are in photo pixels.

    quality: "good", "best-fit" (weaker match, typically a near subject or objects at several
    distances: check it by eye) or "none" (do not use).
    """
    width, height = photo.size
    shrink = height / GRID_HEIGHT
    grey = np.asarray(photo.convert("L").resize((round(width / shrink), GRID_HEIGHT), Image.Resampling.BOX), dtype=np.float64)
    strength, along, across = _edges(grey, 1.5)
    target = (strength - strength.mean(), along, across)
    matrix = np.asarray(celsius, dtype=np.float64)
    matrix = matrix - matrix.mean()
    scale = photo_scale(meta, height) / shrink
    angle0, dx0, dy0 = nominal_pose(meta, width, height)

    size = int(math.ceil(math.hypot(192, 256) * scale)) + 2
    # The photo sits at the origin; negative template positions wrap around into the zero padding.
    shape = tuple(_fast_length(n + size) for n in grey.shape)

    def spectrum(a):
        return np.fft.rfft2(a, shape)

    f_in = spectrum(np.ones(grey.shape))
    f_img = [spectrum(t) for t in target]
    f_sq = [spectrum(t * t) for t in target]

    focal = scale * 96 / math.tan(math.radians(THERMAL_SHORT_FOV / 2))
    reach = focal * LENS_BELOW_M / NEAREST_M
    slack = 90 / shrink           # seating tolerance, +-90 px in a 2016 px photo
    toward = -1 if meta.get("capture", {}).get("orientation") == "upsideDown" else 1
    y_range = sorted((dy0 / shrink - toward * slack, dy0 / shrink + toward * (reach + slack)))
    # Near subjects shift along the line between the lenses, so sideways follows from down.
    lean = -LENS_LEFT_M / LENS_BELOW_M
    ends = (0, lean * toward * reach)
    x_range = (dx0 / shrink + min(ends) - slack, dx0 / shrink + max(ends) + slack)
    ys = np.arange(math.ceil(y_range[0]), math.floor(y_range[1]) + 1)
    xs = np.arange(math.ceil(x_range[0]), math.floor(x_range[1]) + 1)
    off_line = np.abs(xs[None, :] - dx0 / shrink - lean * (ys[:, None] - dy0 / shrink)) > slack
    # Offset (x, y) from the photo centre -> top-left corner of the template in the photo.
    top = np.round(GRID_HEIGHT / 2 + ys - size / 2).astype(int) % shape[0]
    left = np.round(grey.shape[1] / 2 + xs - size / 2).astype(int) % shape[1]

    def score_maps(angle):
        t = _edges(_warp(matrix, scale, angle, size), 1.1 * scale)
        # Keep clear of the border of the warped matrix, it would count as an edge.
        mask = (_smooth((_warp(np.ones_like(matrix), scale, angle, size) > 0.99).astype(float), 2) > 0.97).astype(float)

        def corr(f, template):
            return np.fft.irfft2(f * np.conj(spectrum(template)), shape)[np.ix_(top, left)]

        n = np.maximum(corr(f_in, mask), 1)
        st = (t[0] - t[0][mask > 0].mean()) * mask
        s_i, s_t = corr(f_img[0], mask), corr(f_in, st)
        var = (corr(f_sq[0], mask) - s_i ** 2 / n) * (corr(f_in, st ** 2) - s_t ** 2 / n)
        by_strength = (corr(f_img[0], st) - s_i * s_t / n) / np.sqrt(np.maximum(var, 1e-9))
        u, v = t[1] * mask, t[2] * mask
        var = (corr(f_sq[1], mask) + corr(f_sq[2], mask)) * corr(f_in, u ** 2 + v ** 2)
        by_direction = (corr(f_img[1], u) + corr(f_img[2], v)) / np.sqrt(np.maximum(var, 1e-9))
        return np.where(off_line, -1, (by_strength + by_direction) / 2), by_direction

    scored = {float(a): score_maps(a) for a in angle0 + np.arange(-4, 4.1, 1.0)}
    best = max(scored, key=lambda a: scored[a][0].max())
    for a in (best - 0.5, best + 0.5):
        scored[a] = score_maps(a)
    angles = sorted(scored)
    maps = np.array([scored[a][0] for a in angles])
    k, iy, ix = np.unravel_index(np.argmax(maps), maps.shape)
    score = float(maps[k, iy, ix])
    direction = float(scored[angles[k]][1][iy, ix])
    far = (np.abs(ys - ys[iy])[:, None] > 11) | (np.abs(xs - xs[ix])[None, :] > 11)
    margin = score - float(np.max(np.where(far[None], maps, -1)))
    at_border = (iy in (0, len(ys) - 1) or ix in (0, len(xs) - 1) or k in (0, len(angles) - 1)
                 or off_line[iy, ix - 1] or off_line[iy, ix + 1])
    nearer = toward * (ys[iy] * shrink - dy0)      # shift beyond the far-scene position, photo pixels
    distance = focal * shrink * LENS_BELOW_M / nearer if nearer > 60 else None
    quality = "none"
    if not at_border and direction >= BEST_FIT:
        quality = "good" if direction >= GOOD[0] and margin >= GOOD[1] else "best-fit"
    return {"clockwise": float(angles[k]), "dx": float(xs[ix] * shrink), "dy": float(ys[iy] * shrink),
            "score": score, "direction": direction, "margin": margin, "at_border": bool(at_border),
            "quality": quality, "distance_m": distance}


# Acceptance limits for the direction score, set from real pairs (0.2-0.4) versus deliberately
# mismatched pairs (at most 0.12), see SKILL.md.
GOOD = (0.30, 0.05)       # direction score, margin over the next-best position
BEST_FIT = 0.18


def main() -> None:
    meta, rows = read(sys.argv[1])
    photo = Image.open(sys.argv[2]).convert("RGB")
    nominal = nominal_pose(meta, *photo.size)
    got = fit(meta, rows, photo)
    print(f"fitted: {got['clockwise']:+.1f} deg clockwise, centre {got['dx']:+.0f},{got['dy']:+.0f} px "
          f"(nominal {nominal[0]:+.1f}, {nominal[1]:+.0f},{nominal[2]:+.0f}); direction {got['direction']:.2f}, "
          f"margin {got['margin']:.2f}, at border {got['at_border']} -> {got['quality']}"
          + (f"; subject roughly {got['distance_m']:.1f} m away" if got['distance_m'] and got['quality'] != 'none' else ""))


if __name__ == "__main__":
    main()
