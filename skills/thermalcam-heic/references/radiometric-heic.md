# M21: radiometric HEIC (one file per photo)

Decided by Victor and tc-lead on 2026-12-10, after a spike that proved every part on macOS 15 and iOS 27.
Spike tools: `/Users/vicnaum/github/thermalcam/.scratch/rheic/tools/` (`prep.py`, `make_rheic.swift`, `thermalcam_read.py`, `verify.py`, `inspect_heic.swift`, `probe_xmp_limits.swift`). Test file: `.scratch/rheic/thermal-test.heic`.

## Goal
Each photo is ONE `.heic` that previews on a stock Mac (Preview, Quick Look, Finder, Photos) and contains everything needed for analysis. An agent can decode it with a small standard-library Python script.

## Container
- **Image 0 (primary):** the thermal picture as seen: framing, orientation, palette and overlays, as `photo.png` today.
  - SDR base plus ISO gain map when captured in HDR.
  - **Gain map:** encode from the HDR CGImage with `kCGImageDestinationEncodeRequest: kCGImageDestinationEncodeToISOGainmap` through `CGImageDestinationAddImageAndMetadata`, or use the existing `HDRPhotoEncoder` path if it can carry metadata.
  - **Copying a gain map from another file with `CGImageDestinationAddAuxiliaryDataInfo` does NOT work.** The aux data is silently lost, as is `AddImageFromSource` together with metadata. Proven in the spike.
- **Image 1:** the visible-light photo from the iPhone 1× camera, about 2–3 MP (e.g. 2016×1512), lossy HEVC at about 0.8. Rotated to the same upright orientation as image 0.
  - With no camera photo (permission denied, toggle off, or no still within 1 s), there is no visible image. Image 1 may then be a tiny `data` image (below) or absent.
- **Data images (only when needed):** tiny 64×64 black images that carry nothing but an XMP part of the matrix, appended after image 0 (and after the visible photo when there is one). A reader never treats them as pictures.
- **Which image is which:** `Meta.images[]` lists every image with its `index` and `role`: `thermal` (always index 0), `visible`, or `data`. Readers find the visible photo by `role == "visible"`, never by assuming index 1.
- `kCGImagePropertyPrimaryImage = 0`.

## Metadata: XMP on image 0
- **Namespace** `https://thermalcam.app/ns/1.0/`, prefix `tc`.
- **Fields:**
  - `tc:Format`: `thermalcam.radiometric-heic`
  - `tc:Version`: `1`
  - `tc:Meta`: JSON, see below
  - `tc:Temperature`: the matrix, see below
- **HARD LIMIT: ImageIO silently drops custom XMP once one image's packet exceeds about 64 KB.** A single 64,000 B value survives, 70,000 B is dropped; 2×30 KB survive, 4×30 KB keep only 2. Extended XMP is not written for HEIC.
  - **Budget:** the worst of Victor's 21 real captures is 49 KB of base64 matrix plus about 3–5 KB of Meta.
  - **Required:** after writing, read the file back and verify every field is present and exact. Never ship a file that silently lost its data.
  - **Split (decided 2026-12-10, tc-lead):** the base64 matrix text is cut into parts so no image's packet exceeds about 56 KB (escaped). Part 1 is `tc:Temperature` on image 0 (after Format, Version, Meta); part k (k >= 2) is `tc:Temperature<k>` on the next image in order: the visible photo first when there is one, then `data` images. `Meta.temperature.parts` records the number of parts (1 when not split). Readers concatenate `tc:Temperature`, `tc:Temperature2`, ... up to `parts`, then check the decompressed length (width × height × 2). If a read-back loses a field, the writer retries with smaller parts, else keeps the internal files and reports an error.

## Temperature encoding
- **Values:** q4 Kelvin, `uint16`, `celsius = value / 16 - 273.15`. This is the pipeline's native radiometric value, so it's exact.
- **Framing:** the matrix is in the SAME framing and orientation as image 0's picture area, upright as seen, before overlays. `width` and `height` go in Meta.
- **Bytes:**
  1. per row, horizontal delta mod 65536, where the first pixel of each row is its own value;
  2. concatenate all low bytes, then all high bytes;
  3. xz (LZMA2). Apple Compression `COMPRESSION_LZMA` writes xz; Python's `lzma.decompress` reads it;
  4. base64.
- **Reference decoder:** `.scratch/rheic/tools/thermalcam_read.py`. Move it into the repo as `tools/thermalcam_read.py`.

## Meta JSON (`schema: thermalcam.capture.v2`)
- **From the current `temperature.json`:**
  - capturedAt, camera identity, gain, environment / emissivity, orientation;
  - calibration epoch, cameraFrameIndex, vTemp, tableIndex, rmvcIntensity, run;
  - display settings: palette, range ends and pins, isotherm, HDR curve.
- **Plus `temperature`:** `{width, height, dtype, units, encoding}`.
- **Plus `images`:** every image in the file (`index`, `role`: thermal / visible / data, size), and for image 0 the mapping from its pixels to matrix pixels: scale factor and picture rect inside image 0, since the colour band is outside the picture. The visible image adds its horizontal FOV and focal length when known.
- **Plus `temperature.parts`:** the number of `tc:Temperature*` parts (see Split).
- **Readouts:** center, min, max, spots, boxes, all in **matrix pixel coordinates**, plus sensor coordinates.
- **Coordinate rule:** every `x`/`y` in Meta refers to the matrix as stored. **Fix the existing bug:** for upside-down captures, `temperature.json` readout x/y currently refer to the 180°-rotated frame. In capture `capture-20261210-191229-536-7037`, json min is (102,246) but the matrix min is at (89,9). The same applies to gallery edits and exports.
- **`geometry`:**
  - the thermal FOV in degrees: measured; the vendor says about 56°×42°;
  - the visible camera's horizontal FOV (`AVCaptureDevice.activeFormat.videoFieldOfView`) and focal length or intrinsics if available, plus image 1's size;
  - the phone orientation at capture;
  - the approximate lens offset between the thermal lens and the 1× camera in mm, in phone coordinates. The USB-C camera is about 13–15 cm from the rear camera; measure on the 16 Pro Max and the iPhone 8;
  - `"alignment": "none"`. Parallax depends on distance; registration comes later.

## App behaviour
- **Saving:** every photo saves this HEIC to Photos with `PHAssetCreationRequest.addResource(with: .photo, data:)`, never through UIImage, which would strip the metadata. The gallery folder keeps `capture.heic` next to its existing internal files: TIFF, display planes and so on, which re-analysis needs.
- **The gallery Share button for a photo shares the HEIC** (the original). Edited photos share a new HEIC built from the edit. The loose TIFF/JSON/PNG export can stay in Settings as an "export data files" extra.
- **Visible camera:**
  - AVCaptureSession with `.builtInWideAngleCamera` and an AVCapturePhotoOutput;
  - one still per shutter press, taken at the same moment as the thermal frame;
  - a Settings toggle "Also take a camera photo", default on;
  - ask for camera permission when the toggle is first used, or at first launch together with the Photos permission;
  - measure the power and heat cost of keeping the session running versus starting it on demand, and decide with the numbers.
  - **Optional:** `AVCaptureEventInteraction` for the volume-button shutter on iOS 17.2+, since we'd now have a capture session.
- **Timelapse and Analyse frame:** "Save as photo" writes the same HEIC, without image 1 unless a camera photo exists.
- **Videos and recordings:** unchanged in this milestone.

## Acceptance
- **Swift tests:**
  - encode, then decode with the Python reader, exact against the stored matrix;
  - a size-budget test on the noisiest available frames, including the split path;
  - read-back verification fails loudly if a field is missing;
  - coordinates: upright and upside-down fixtures, where readouts in Meta must equal the matrix values at their x/y.
- **Device, 16 Pro Max:**
  - photo → Photos → AirDrop to the Mac → `thermalcam_read.py` exact;
  - Preview shows the HDR glow, and the image-1 camera photo is present;
  - DoD on both phones.
- **Docs:** `docs/radiometric-heic.md` (this format, the normative spec) and `tools/thermalcam_read.py` with a short README section. tc-lead builds the agent skill from them.
