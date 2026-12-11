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
- **The matrix:** 192×256, upright, in the same framing as the picture area of image 0. Values are q4 Kelvin uint16: `celsius = v / 16 - 273.15` (exact; resolution 0.0625 K).
- **Coordinates:** every x/y in Meta (spots, min, max, box, centre) refers to this matrix. `Meta.images` gives the matrix-to-picture mapping (picture rect and scale inside image 0).

## Quick start

`scripts/thermalcam_read.py` uses the standard library only (numpy optional):

```bash
python3 scripts/thermalcam_read.py photo.heic                  # summary: size, min..max, mean, time, gain, visible photo
python3 scripts/thermalcam_read.py photo.heic --csv temps.csv  # full matrix in °C
python3 scripts/thermalcam_read.py photo.heic --json meta.json # all metadata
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
- **Highlight a band**, e.g. 20–23 °C: a mask `(t >= 20) & (t <= 23)`, upscaled to the thermal picture's picture rect (`Meta.images`), drawn in red over `thermal.png`. Or over the visible photo, with the caveat below.
- **Hot spots:** threshold or local maxima on `t`; report °C and x/y in matrix coordinates.
- **Compare photos:** align by time (`Meta.capture.capturedAt`) and check `Meta.capture.gain`. High gain covers −20…150 °C; low gain covers 150…550 °C and is inaccurate at room temperature.
- **Export for a spreadsheet:** `--csv`. For NumPy, save `np.array(rows)`.

## Caveats
- **The visible photo is NOT pixel-aligned with the thermal matrix.** The lenses sit ~13–15 cm apart (parallax depends on distance), and the fields of view differ: thermal ≈56°×42°, the iPhone 1× wider. `Meta.geometry` holds the FOVs, focal length, orientation and `"alignment": "none"`. To overlay, register the images yourself, e.g. by matching edges of warm objects, and say that the overlay is approximate.
- **Emissivity:** `Meta.capture.environment.emissivity`. 1.0 means uncorrected. Shiny metals read far too cold.
- **Warm-up:** right after the camera is plugged in, readings can be off for up to ~1 min (being fixed in the app). Check `Meta.capture.warmingUp` if present.
- **Lost data:** if a file was sent through a messenger or email, or converted to JPEG, the metadata is usually stripped and `read()` raises "no ThermalCam temperature data". Ask for the original file, via AirDrop, Files, or the app's Share button.

## Improving this skill
When you build a useful analysis (a mask style, an alignment method, a report layout), add it here as a recipe, with a short script in `scripts/` if it is reusable.
