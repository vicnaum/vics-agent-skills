#!/usr/bin/env python3
"""
Decode a clipboard bundle produced by the in-page attachment fetcher.

The browser side puts a single JSON object {"<filename>": "<base64>", ...}
on the clipboard (see SKILL.md). This reads it via `pbpaste` (macOS) or
stdin and writes each file into the target directory.

Usage:
    python3 unpack_clipboard.py <out-dir>            # macOS, reads pbpaste
    xclip -o | python3 unpack_clipboard.py <out-dir> --stdin   # Linux

Filenames are reduced to a single safe path component; non-ASCII letters are
kept so chatgpt2md.py can match them. Names that still clash get a " (2)"
suffix instead of overwriting each other. Stdlib only.
"""
import base64
import json
import re
import subprocess
import sys
import unicodedata
from pathlib import Path


def safe_name(name):
    """Single path component, original letters kept, at most 240 UTF-8 bytes."""
    name = re.sub(r'[\x00-\x1f\x7f]', '_', Path(name).name)
    if name in ('', '.', '..'):
        name = 'file'
    stem, ext = Path(name).stem, Path(name).suffix
    if len(ext.encode()) > 20:
        stem, ext = name, ''
    return stem.encode()[:240 - len(ext.encode())].decode(errors='ignore') + ext


def unique_name(name, used):
    """Avoid clashes within one bundle (macOS ignores case and normalization)."""
    def key(s):
        return unicodedata.normalize('NFC', s).casefold()
    stem, ext = Path(name).stem, Path(name).suffix
    candidate, n = name, 2
    while key(candidate) in used:
        candidate, n = f'{stem} ({n}){ext}', n + 1
    used.add(key(candidate))
    return candidate


def main():
    if len(sys.argv) < 2:
        print(__doc__)
        return 1
    out_dir = Path(sys.argv[1])
    out_dir.mkdir(parents=True, exist_ok=True)
    if '--stdin' in sys.argv:
        data = sys.stdin.read()
    else:
        data = subprocess.run(['pbpaste'], capture_output=True).stdout.decode()
    files = json.loads(data)
    total = 0
    used = set()
    for name, b64 in files.items():
        safe = unique_name(safe_name(name), used)
        raw = base64.b64decode(b64)
        (out_dir / safe).write_bytes(raw)
        total += len(raw)
    print(f'wrote {len(files)} files, {total} bytes -> {out_dir}')
    return 0


if __name__ == '__main__':
    sys.exit(main())
