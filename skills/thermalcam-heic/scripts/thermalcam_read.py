"""Read a ThermalCam radiometric HEIC: the temperature matrix and its metadata, standard library only.

Usage:
  python3 thermalcam_read.py <file.heic>                 # summary
  python3 thermalcam_read.py <file.heic> --csv out.csv   # full matrix in degrees C
  python3 thermalcam_read.py <file.heic> --json out.json # metadata (Meta JSON)
  python3 thermalcam_read.py <file.heic> --q4k out.bin   # raw matrix, uint16 little-endian, row-major
  python3 thermalcam_read.py <file.heic> --depth out.csv # distances in metres, empty = no value (if the photo has them)
  python3 thermalcam_read.py <file.heic> --depth-mm out.bin # distances as stored: millimetres, uint16 little-endian, 0 = no value

As a module:
  from thermalcam_read import read, read_depth
  meta, celsius_rows = read("photo.heic")   # celsius_rows[y][x], upright as the picture shows
  meta, q4k_rows = read("photo.heic", raw=True)  # exact q4 Kelvin integers (celsius = v / 16 - 273.15)
  metres = read_depth("photo.heic")              # None without depth; metres[y][x] is None where nothing was measured
The distances cover the whole VISIBLE photo (not the thermal picture), usually 576 x 768.

Format: docs/radiometric-heic.md. Every x/y in the metadata refers to this matrix.
The pictures: `sips -s format png photo.heic --out photo.png` (macOS) gives the thermal picture
(image 0). The visible-light photo, when present, is the image whose Meta.images role is
"visible": open that index with an image library (sips only converts image 0).
"""
import base64
import json
import lzma
import re
import struct
import sys
import uuid
import xml.etree.ElementTree as ET
import zlib

TC = "https://thermalcam.app/ns/1.0/"
FORMAT = "thermalcam.radiometric-heic"
DEPTH_BOX = uuid.UUID("d65e9597-1791-571a-a2d6-6a425aeb76c9").bytes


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


def _fields(path: str) -> dict:
    with open(path, "rb") as handle:
        data = handle.read()
    fields = {}
    for packet in _xmp_packets(data):
        fields.update(_tc_fields(packet))
    return fields


def _depth_box(data: bytes):
    """The content of the distances' box after its id, or None: walks the file's top-level boxes."""
    at = 0
    while at + 8 <= len(data):
        length, kind = struct.unpack(">I4s", data[at:at + 8])
        header = 8
        if length == 1:
            if at + 16 > len(data):
                return None
            length, header = struct.unpack(">Q", data[at + 8:at + 16])[0], 16
        elif length == 0:
            length = len(data) - at
        if length < header or at + length > len(data):
            return None
        if kind == b"uuid" and data[at + header:at + header + 16] == DEPTH_BOX:
            return data[at + header + 16:at + length]
        at += length
    return None


def _depth(path: str, meta: dict):
    """(rows in millimetres or None, why not)."""
    info = meta.get("depth")
    if not info:
        return None, "this photo has no distances"
    with open(path, "rb") as handle:
        box = _depth_box(handle.read())
    if box is None:
        return None, "the photo was taken with distances, but they were stripped from this file"
    if len(box) < 16:
        return None, "the distances are damaged"
    version, unit, coding, _, width, height, checksum = struct.unpack(">BBBBIII", box[:16])
    if (version, unit, coding) != (1, 1, 1):
        return None, f"the distances are in a newer format (version {version}, coding {coding}): update this script"
    try:
        planes = lzma.decompress(box[16:])
    except (lzma.LZMAError, EOFError):
        return None, "the distances are damaged"
    count = width * height
    if len(planes) != 2 * count or (width, height, checksum) != (info.get("width"), info.get("height"), info.get("crc32")):
        return None, "the distances are damaged"
    above, rows = [0] * width, []
    for y in range(height):
        low, high = planes[y * width:(y + 1) * width], planes[count + y * width:count + (y + 1) * width]
        above = [(a + ((z >> 1) ^ -(z & 1))) & 0xFFFF for a, z in zip(above, (l | h << 8 for l, h in zip(low, high)))]
        rows.append(above)
    if zlib.crc32(b"".join(struct.pack(f"<{width}H", *row) for row in rows)) != checksum:
        return None, "the distances are damaged (wrong checksum)"
    return rows, ""


def read_depth(path: str, raw: bool = False):
    """Distances from the visible camera over the whole visible photo, upright: rows[y][x] in metres,
    None where nothing was measured (raw=True: millimetres, 0 = no value). None for a photo without
    readable distances; when it should have them, the reason goes to stderr."""
    fields = _fields(path)
    if "Meta" not in fields:
        raise ValueError("no ThermalCam data in this file (metadata stripped?)")
    meta = json.loads(fields["Meta"])
    rows, why = _depth(path, meta)
    if rows is None:
        if meta.get("depth"):
            print(f"{path}: {why}", file=sys.stderr)
        return None
    return rows if raw else [[v / 1000.0 if v else None for v in row] for row in rows]


def read(path: str, raw: bool = False):
    """(meta, rows): rows[y][x] in degrees C (or q4 Kelvin integers with raw=True)."""
    fields = _fields(path)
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
    depth, why = _depth(sys.argv[1], meta)
    if depth:
        valid = sorted(v for row in depth for v in row if v)
        print(f"distances: {len(depth[0])}x{len(depth)}, {100 * len(valid) / (len(depth) * len(depth[0])):.0f} % measured"
              + (f", {valid[0] / 1000:.2f}..{valid[-1] / 1000:.2f} m, median {valid[len(valid) // 2] / 1000:.2f} m" if valid else ""))
    else:
        print(f"distances: none ({why})")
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
    # Last: unreadable distances must not stop the temperature exports above.
    if not depth and ("--depth" in sys.argv or "--depth-mm" in sys.argv):
        sys.exit(why)
    if "--depth" in sys.argv:
        with open(sys.argv[sys.argv.index("--depth") + 1], "w") as handle:
            for row in depth:
                handle.write(",".join(f"{v / 1000:.3f}" if v else "" for v in row) + "\n")
    if "--depth-mm" in sys.argv:
        with open(sys.argv[sys.argv.index("--depth-mm") + 1], "wb") as handle:
            handle.write(b"".join(v.to_bytes(2, "little") for row in depth for v in row))


if __name__ == "__main__":
    main()
