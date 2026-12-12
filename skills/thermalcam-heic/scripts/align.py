"""Find how the thermal matrix sits in the iPhone camera photo, from the two images themselves.

The scale is known (the thermal FOV is a property of the lens). Rotation and offset change with how
the camera sits in the port and, for near subjects, with distance (the lenses are ~14 cm apart), so
they are searched by matching edges around the nominal values.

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
LENS_DISTANCE_M = 0.14            # approximate, along the phone's long side
NEAREST_M = 0.7                   # nearest subject the search allows for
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
    gy, gx = np.gradient(_smooth(a, sigma))
    g = np.hypot(gx, gy)
    return np.sqrt(np.minimum(g, np.percentile(g, 98)))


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
    """Returns dict(clockwise, dx, dy, peak, margin, quality). Offsets are in photo pixels.

    quality: "good", "best-fit" (weak but clearly better than any other position, typically a scene
    with objects at several distances) or "none" (do not use).
    """
    width, height = photo.size
    shrink = height / GRID_HEIGHT
    grey = np.asarray(photo.convert("L").resize((round(width / shrink), GRID_HEIGHT), Image.Resampling.BOX), dtype=np.float64)
    target = _edges(grey, 1.5)
    source = _edges(np.asarray(celsius, dtype=np.float64), 1.1)
    scale = photo_scale(meta, height) / shrink
    angle0, dx0, dy0 = nominal_pose(meta, width, height)

    size = int(math.ceil(math.hypot(192, 256) * scale)) + 2
    # The photo sits at the origin; negative template positions wrap around into the zero padding.
    shape = tuple(_fast_length(n + size) for n in target.shape)
    inside = np.zeros(shape, np.float32)
    padded = np.zeros(shape, np.float32)
    padded[:GRID_HEIGHT, :target.shape[1]] = target - target.mean()
    inside[:GRID_HEIGHT, :target.shape[1]] = 1
    f_img, f_sq, f_in = (np.fft.rfft2(x) for x in (padded, padded ** 2, inside))

    focal = scale * 96 / math.tan(math.radians(THERMAL_SHORT_FOV / 2))
    reach = focal * LENS_DISTANCE_M / NEAREST_M
    slack = 45 / shrink * 2       # seating tolerance, +-90 px in a 2016 px photo
    toward = -1 if meta.get("capture", {}).get("orientation") == "upsideDown" else 1
    y_range = sorted((dy0 / shrink - toward * slack, dy0 / shrink + toward * (reach + slack)))
    x_range = (dx0 / shrink - slack, dx0 / shrink + slack)
    ys = np.arange(math.ceil(y_range[0]), math.floor(y_range[1]) + 1)
    xs = np.arange(math.ceil(x_range[0]), math.floor(x_range[1]) + 1)
    # Offset (x, y) from the photo centre -> top-left corner of the template in the photo.
    top = np.round(GRID_HEIGHT / 2 + ys - size / 2).astype(int) % shape[0]
    left = np.round(target.shape[1] / 2 + xs - size / 2).astype(int) % shape[1]

    def score_map(angle):
        mask = (_warp(np.ones_like(source), scale, angle, size) > 0.99).astype(np.float32)
        template = _warp(source, scale, angle, size)
        template = ((template - template[mask > 0].mean()) * mask).astype(np.float32)
        f_mask, f_tpl, f_tpl2 = (np.conj(np.fft.rfft2(x, shape)) for x in (mask, template, template ** 2))

        def corr(a, b):
            return np.fft.irfft2(a * b, shape)[np.ix_(top, left)]

        n = np.maximum(corr(f_in, f_mask), 1)
        s_i, s_t = corr(f_img, f_mask), corr(f_in, f_tpl)
        cov = corr(f_img, f_tpl) - s_i * s_t / n
        var = (corr(f_sq, f_mask) - s_i ** 2 / n) * (corr(f_in, f_tpl2) - s_t ** 2 / n)
        return cov / np.sqrt(np.maximum(var, 1e-9))

    scored = {float(a): score_map(a) for a in angle0 + np.arange(-4, 4.1, 1.0)}
    best = max(scored, key=lambda a: scored[a].max())
    for a in (best - 0.5, best + 0.5):
        scored[a] = score_map(a)
    angles = sorted(scored)
    maps = np.array([scored[a] for a in angles])
    k, iy, ix = np.unravel_index(np.argmax(maps), maps.shape)
    peak = float(maps[k, iy, ix])
    far = (np.abs(ys - ys[iy])[:, None] > 11) | (np.abs(xs - xs[ix])[None, :] > 11)
    runner_up = float(np.max(np.where(far[None], maps, -1)))
    at_border = iy in (0, len(ys) - 1) or ix in (0, len(xs) - 1) or k in (0, len(angles) - 1)
    margin = peak - runner_up
    if not at_border and peak >= GOOD[0] and margin >= GOOD[1]:
        quality = "good"
    elif not at_border and peak >= BEST_FIT[0] and margin >= BEST_FIT[1]:
        quality = "best-fit"
    else:
        quality = "none"
    return {"clockwise": float(angles[k]), "dx": float(xs[ix] * shrink), "dy": float(ys[iy] * shrink),
            "peak": peak, "margin": margin, "at_border": bool(at_border), "quality": quality}


# Acceptance limits, set from real pairs versus deliberately mismatched pairs (see SKILL.md).
GOOD = (0.30, 0.05)       # peak correlation, margin over the next-best position
BEST_FIT = (0.20, 0.03)


def main() -> None:
    meta, rows = read(sys.argv[1])
    photo = Image.open(sys.argv[2]).convert("RGB")
    nominal = nominal_pose(meta, *photo.size)
    got = fit(meta, rows, photo)
    print(f"fitted: {got['clockwise']:+.1f} deg clockwise, centre {got['dx']:+.0f},{got['dy']:+.0f} px "
          f"(nominal {nominal[0]:+.1f}, {nominal[1]:+.0f},{nominal[2]:+.0f}); peak {got['peak']:.2f}, "
          f"margin {got['margin']:.2f}, at border {got['at_border']} -> {got['quality']}")


if __name__ == "__main__":
    main()
