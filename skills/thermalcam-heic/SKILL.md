---
name: thermalcam-heic
description: Read and analyse ThermalCam radiometric HEIC photos (from Victor's ThermalCam iOS app for the P2 Pro thermal camera). Each .heic holds the thermal picture (HDR), an iPhone camera photo, and the exact per-pixel temperature matrix plus metadata. Use when the user shares a ThermalCam photo or a .heic from the thermal camera and wants temperatures, hot/cold spots, masks of a temperature band, overlays on the camera photo, comparisons between photos, CSV/NumPy exports, or plots.
---

# ThermalCam radiometric HEIC

Each ThermalCam photo is **one `.heic` file** that previews like a normal photo in Preview, Quick Look, Finder and Photos. The full format spec is in `references/radiometric-heic.md`; it is normative.

**Contents:**
- **Image 0 (primary):** the thermal picture as the user saw it on screen: palette, markers, colour band. It may carry an ISO HDR gain map, so it glows in HDR viewers.
- **Image 1 (optional):** the iPhone 1× camera photo taken at the same moment, about 1512×2016, upright. It's present when the app's "Also take a camera photo" setting is on.
- **XMP on image 0**, namespace `https://thermalcam.app/ns/1.0/`, prefix `tc`:
  - `tc:Format` = `thermalcam.radiometric-heic`, `tc:Version`;
  - `tc:Meta`: JSON with the capture, display, temperature, images, readouts and geometry;
  - `tc:Temperature`: the matrix. Very large matrices continue in `tc:Temperature2`… on later images, with `Meta.temperature.parts`.
- **Distances (optional, photos from 2026-12-13 on, iPhones with LiDAR):** 576×768, whole millimetres, covering the whole camera photo, not the thermal picture. Stored in an own block at the end of the file; survives Photos and AirDrop.
- **The matrix:** 192×256, upright, in the same framing as the picture area of image 0. Values are q4 Kelvin uint16: `celsius = v / 16 - 273.15` (exact; resolution 0.0625 K).
- **Coordinates:** every x/y in Meta (spots, min, max, box, centre) refers to this matrix. `Meta.images` gives the matrix-to-picture mapping (picture rect and scale inside image 0).

## Quick start

`scripts/thermalcam_read.py` uses the standard library only (numpy optional):

```bash
python3 scripts/thermalcam_read.py photo.heic                  # summary: size, min..max, mean, time, gain, visible photo
python3 scripts/thermalcam_read.py photo.heic --csv temps.csv  # full matrix in °C
python3 scripts/thermalcam_read.py photo.heic --json meta.json # all metadata
python3 scripts/thermalcam_read.py photo.heic --depth dist.csv # LiDAR distances in metres, empty = no value
```

```python
import sys; sys.path.insert(0, "<skill>/scripts")
from thermalcam_read import read
meta, rows = read("photo.heic")          # rows[y][x] in °C, upright
import numpy as np; t = np.array(rows)   # 256 x 192
```

**Viewing the pictures yourself** (agents can't open HEIC directly; convert first):

```bash
sips -s format png photo.heic --out thermal.png                    # image 0
swift scripts/extract_image.swift photo.heic 1 visible.png         # image 1 (camera photo), macOS
```

## Recipes
- **Temperatures on the camera photo: first look at the summary line.** If it says `distances:`, use `depth_overlay.py`; otherwise `overlay.py`.
  ```bash
  python3 scripts/depth_overlay.py photo.heic visible.png out.jpg                # whole picture
  python3 scripts/depth_overlay.py photo.heic visible.png out.jpg --band 20 23   # only 20-23 °C, in red
  python3 scripts/depth_overlay.py photo.heic visible.png out.jpg --npy t.npy    # °C per point of the photo, 576x768, NaN = unknown
  ```
  It shifts every part by its own distance, so near and far objects line up together. About 2 s. With `--npy` you can ask "how warm is the thing at photo position (x, y)": `t[int(y / H * 768), int(x / W * 576)]`.
  - Gaps are on purpose: outside the thermal view, or hidden from the thermal lens by something nearer.
  - The LiDAR has no value on glass, screens at an angle and beyond roughly 5 m. There the nearest measured distance is used, so a spot can be off: check important ones by eye.
  - Checked on 8 photos (0.3-5.5 m, both orientations): right by eye; 20 of 20 wrong pairs scored below the limit.
- **Keep the thermal picture untouched, bend the photo to it** (Victor's preferred way; needs `distances:`): the camera photo redrawn from the thermal lens's viewpoint, 768x1024 = 4x the matrix.
  ```bash
  python3 scripts/photo_to_thermal.py photo.heic visible.png as_seen.png --edges detail.png --blend mix.png --heat heat.png
  ```
  `--edges` draws the photo's fine detail (letters, outlines) into the thermal colours: the most readable single picture. Temperatures keep their exact place: result pixel (x, y) is `t[y // 4, x // 4]`. Transparent parts of `as_seen.png` were hidden from the iPhone camera or lie outside its photo (close up, the lower part of the thermal picture). Thin near things (fir twigs) and glass can tear.
- **Highlight a band without distances,** e.g. 20-23 °C in red: `python3 scripts/overlay.py photo.heic visible.png out.jpg --band 20 23`. It aligns automatically. Without `--band` it draws the whole thermal image semi-transparent. On the thermal picture itself, use a mask `(t >= 20) & (t <= 23)` scaled to the picture rect in `Meta.images`.
- **Hot spots:** threshold or local maxima on `t`; report °C and x/y in matrix coordinates.
- **Compare photos:** align by time (`Meta.capture.capturedAt`) and check `Meta.capture.gain`. High gain covers −20…150 °C; low gain covers 150…550 °C and is inaccurate at room temperature.
- **Export for a spreadsheet:** `--csv`. For NumPy, save `np.array(rows)`.

## Caveats
- **The visible photo is NOT pixel-aligned with the thermal matrix.** `scripts/overlay.py` aligns them; `scripts/align.py` prints only the pose.
  - **Scale is fixed:** thermal FOV 41.7 x 53.9 deg (+-0.5), measured 2026-12-12 on scenes 50-100+ m away. Use it if `Meta.geometry` still says 56 x 42 with source `vendor (approximate)`.
  - **Rotation and offset are fitted per photo** from shared edges (about 1 s), because the camera sits on an extension that can move. Typical values, used when the fit is rejected: 2.5 deg clockwise, centre 5 px right and 53 px up in a 1512x2016 photo; mirrored offset for `upsideDown` captures.
  - **How it decides:** it compares edge strength and edge direction. Direction score of real pairs: 0.23-0.41; of wrong pairs: at most 0.11. Below 0.18 the fit is not used.
  - **Checked on:** 4 outdoor photos (GOOD), a close-up at roughly 0.7 m and a room (both BEST FIT, right by eye); 44 of 44 mismatched pairs and 2 photos with a covered lens rejected. Small sample: always look at the result, and say when the tool reports "BEST FIT" (weaker match) or "not fitted" (typical values used).
  - **Lens geometry (iPhone 16 Pro Max + USB-C adapter, measured, about +-2 mm):** the thermal lens is 174 mm below and 21 mm left of the 1x lens, as the photographer sees it. At distance d (metres) the matrix centre moves about 240/d px down and 29/d px left from its far-scene position, in a 1512x2016 upright photo. The tool prints a rough subject distance from this.
  - **Near subjects shift a lot:** about 350 px of 2016 in that close-up. The search goes down to about 40 cm. "Not fitted" typical values are for far scenes, so on a close-up they are clearly wrong: use `--shift` there.
  - **One transform fits one distance.** The lenses sit 17.5 cm apart, so in a room a near lamp and a far oven need different shifts. The tool follows whatever matches best overall (in the test room: the far wall with the oven and door, so the lamp is off). `--nominal` suits far objects; `--shift` aligns on any object you choose. Say which one you aligned on.
  - **A covered lens:** the iPhone lens is easily covered by the hand holding the phone. Look at the camera photo before using it.
- **Emissivity:** `Meta.capture.environment.emissivity`. 1.0 means uncorrected. Shiny metals read far too cold.
- **Warm-up:** right after the camera is plugged in, readings can be off for up to ~1 min (being fixed in the app). Check `Meta.capture.warmingUp` if present.
- **Lost data:** if a file was sent through a messenger or email, or converted to JPEG, the metadata is usually stripped and `read()` raises "no ThermalCam temperature data". Ask for the original file, via AirDrop, Files, or the app's Share button.

## Improving this skill
When you build a useful analysis (a mask style, an alignment method, a report layout), add it here as a recipe, with a short script in `scripts/` if it is reusable.
