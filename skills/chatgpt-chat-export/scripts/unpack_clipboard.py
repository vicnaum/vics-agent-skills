#!/usr/bin/env python3
"""
Decode a clipboard bundle produced by the in-page attachment fetcher.

The browser side puts a JSON array [{"id", "name", "data": "<base64>"}, ...]
on the clipboard (see SKILL.md). This reads it via `pbpaste` (macOS) or
stdin, writes each file into the target directory, and records
file id -> local name in _index.json there (read by chatgpt2md.py).
The older {"<filename>": "<base64>", ...} object also works, without an index.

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

INDEX = '_index.json'


def safe_name(name):
    """Single path component, original letters kept, at most 240 UTF-8 bytes."""
    name = re.sub(r'[\x00-\x1f\x7f]', '_', Path(name).name)
    if name in ('', '.', '..'):
        name = 'file'
    stem, ext = Path(name).stem, Path(name).suffix
    if len(ext.encode()) > 20:
        stem, ext = name, ''
    return stem.encode()[:240 - len(ext.encode())].decode(errors='ignore') + ext


def key(name):
    """Comparison key: macOS ignores case and Unicode normalization."""
    return unicodedata.normalize('NFC', name).casefold()


def unique_name(name, used):
    """Avoid name clashes between attachments."""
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
    if isinstance(files, dict):
        files = [{'id': None, 'name': n, 'data': d} for n, d in files.items()]
    # Keep names from earlier runs stable, so bundles can arrive in batches.
    index_path = out_dir / INDEX
    index = json.loads(index_path.read_text(encoding='utf-8')) if index_path.exists() else {}
    used = {key(n) for n in index.values()} | {key(INDEX)}
    total = 0
    for f in files:
        fid = f['id']
        safe = index.get(fid) or unique_name(safe_name(f['name']), used)
        if fid:
            index[fid] = safe
        raw = base64.b64decode(f['data'])
        (out_dir / safe).write_bytes(raw)
        total += len(raw)
    if index:
        index_path.write_text(json.dumps(index, ensure_ascii=False, indent=1), encoding='utf-8')
    print(f'wrote {len(files)} files, {total} bytes -> {out_dir}')
    return 0


if __name__ == '__main__':
    sys.exit(main())
