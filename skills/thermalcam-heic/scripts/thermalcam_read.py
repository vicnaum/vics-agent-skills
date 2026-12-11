"""Read a ThermalCam radiometric HEIC: the temperature matrix and its metadata, standard library only.

Usage:
  python3 thermalcam_read.py <file.heic>                 # summary
  python3 thermalcam_read.py <file.heic> --csv out.csv   # full matrix in degrees C
  python3 thermalcam_read.py <file.heic> --json out.json # metadata (Meta JSON)
  python3 thermalcam_read.py <file.heic> --q4k out.bin   # raw matrix, uint16 little-endian, row-major

As a module:
  from thermalcam_read import read
  meta, celsius_rows = read("photo.heic")   # celsius_rows[y][x], upright as the picture shows
  meta, q4k_rows = read("photo.heic", raw=True)  # exact q4 Kelvin integers (celsius = v / 16 - 273.15)

Format: docs/radiometric-heic.md. Every x/y in the metadata refers to this matrix.
The pictures: `sips -s format png photo.heic --out photo.png` (macOS) gives the thermal picture
(image 0). The visible-light photo, when present, is the image whose Meta.images role is
"visible": open that index with an image library (sips only converts image 0).
"""
import base64
import json
import lzma
import re
import sys
import xml.etree.ElementTree as ET

TC = "https://thermalcam.app/ns/1.0/"
FORMAT = "thermalcam.radiometric-heic"


def _xmp_packets(data: bytes):
    for match in re.finditer(rb"<x:xmpmeta.*?</x:xmpmeta>", data, re.S):
        yield match.group(0)


def _tc_fields(packet: bytes) -> dict:
    root = ET.fromstring(packet)
    fields = {}
    for element in root.iter():
        for key, value in element.attrib.items():
            if key.startswith("{" + TC + "}"):
                fields[key[len(TC) + 2:]] = value
        if element.tag.startswith("{" + TC + "}") and element.text and element.text.strip():
            fields[element.tag[len(TC) + 2:]] = element.text.strip()
    return fields


def read(path: str, raw: bool = False):
    """(meta, rows): rows[y][x] in degrees C (or q4 Kelvin integers with raw=True)."""
    data = open(path, "rb").read()
    fields = {}
    for packet in _xmp_packets(data):
        fields.update(_tc_fields(packet))
    if "Temperature" not in fields or "Meta" not in fields:
        raise ValueError("no ThermalCam temperature data in this file (metadata stripped?)")
    if fields.get("Format") != FORMAT:
        raise ValueError(f"not a {FORMAT} file (Format={fields.get('Format')!r})")
    meta = json.loads(fields["Meta"])
    temperature = meta["temperature"]
    width, height, parts = temperature["width"], temperature["height"], temperature.get("parts", 1)
    names = ["Temperature"] + [f"Temperature{k}" for k in range(2, parts + 1)]
    missing = [name for name in names if name not in fields]
    if missing:
        raise ValueError(f"temperature part(s) missing: {', '.join(missing)} (file damaged or metadata stripped)")
    planes = lzma.decompress(base64.b64decode("".join(fields[name] for name in names)))
    count = width * height
    if len(planes) != 2 * count:
        raise ValueError(f"temperature data has {len(planes)} bytes, expected {2 * count}")
    low, high = planes[:count], planes[count:]
    rows = []
    for y in range(height):
        value, row = 0, []
        for x in range(width):
            i = y * width + x
            value = (value + (low[i] | high[i] << 8)) & 0xFFFF
            row.append(value if raw else value / 16.0 - 273.15)
        rows.append(row)
    return meta, rows


def main() -> None:
    if len(sys.argv) < 2:
        print(__doc__)
        sys.exit(2)
    meta, rows = read(sys.argv[1], raw=True)
    flat = [v / 16.0 - 273.15 for row in rows for v in row]
    capture = meta.get("capture", {})
    print(f"{meta.get('format')} v{meta.get('version')}: {len(rows[0])}x{len(rows)} px, "
          f"{min(flat):.2f}..{max(flat):.2f} C, mean {sum(flat) / len(flat):.2f} C, "
          f"captured {capture.get('capturedAt')}, gain {capture.get('gain')}, "
          f"emissivity {capture.get('environment', {}).get('emissivity')}, "
          f"parts {meta['temperature'].get('parts', 1)}")
    images = meta.get("images")
    visible = [i for i in images if isinstance(i, dict) and i.get("role") == "visible"] if isinstance(images, list) else []
    print(f"visible photo: image {visible[0]['index']} ({visible[0].get('width')}x{visible[0].get('height')})" if visible
          else "visible photo: none")
    if "--csv" in sys.argv:
        with open(sys.argv[sys.argv.index("--csv") + 1], "w") as handle:
            for row in rows:
                handle.write(",".join(f"{v / 16.0 - 273.15:.4f}" for v in row) + "\n")
    if "--json" in sys.argv:
        with open(sys.argv[sys.argv.index("--json") + 1], "w") as handle:
            json.dump(meta, handle, indent=2)
    if "--q4k" in sys.argv:
        with open(sys.argv[sys.argv.index("--q4k") + 1], "wb") as handle:
            handle.write(b"".join(v.to_bytes(2, "little") for row in rows for v in row))


if __name__ == "__main__":
    main()
