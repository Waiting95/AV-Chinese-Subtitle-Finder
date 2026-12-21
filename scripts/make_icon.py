"""Install the approved A1 brand icon; never redraw it.

Source of truth (kept untouched):
  resources/branding/A1/SubtitleFinder-A1.ico  (16,20,24,32,40,48,64,96,128,256)
  resources/branding/A1/SubtitleFinder-A1.png

v2.0.1 no longer synthesizes a generic columns glyph.  Build and packaging run
this script only to copy + verify the official assets.  The ICO frames are
validated so a later regression to a single frame is caught immediately.
"""

from __future__ import annotations

import hashlib
from pathlib import Path
import shutil
import struct
import sys

ROOT = Path(__file__).resolve().parents[1]
BRAND = ROOT / "resources" / "branding" / "A1"
REQUIRED_ICO_SIZES = (16, 20, 24, 32, 40, 48, 64, 96, 128, 256)


def ico_sizes(path: Path) -> tuple[int, ...]:
    data = path.read_bytes()
    if len(data) < 6:
        return ()
    reserved, kind, count = struct.unpack_from("<HHH", data, 0)
    if reserved != 0 or kind != 1:
        return ()
    sizes = []
    for i in range(count):
        width, height = struct.unpack_from("<BB", data, 6 + 16 * i)
        sizes.append(256 if width == 0 else width)
    return tuple(sizes)


def install_and_verify() -> bool:
    source_ico = BRAND / "SubtitleFinder-A1.ico"
    source_png = BRAND / "SubtitleFinder-A1.png"
    target_ico = ROOT / "resources" / "app.ico"
    target_png = ROOT / "resources" / "app.png"
    sizes = ico_sizes(source_ico)
    if sizes != REQUIRED_ICO_SIZES:
        print(f"A1 ICO frame sizes are {sizes}; expected {REQUIRED_ICO_SIZES}", file=sys.stderr)
        return False
    shutil.copyfile(source_ico, target_ico)
    shutil.copyfile(source_png, target_png)
    for a, b in ((source_ico, target_ico), (source_png, target_png)):
        if hashlib.sha256(a.read_bytes()).digest() != hashlib.sha256(b.read_bytes()).digest():
            print(f"Brand copy verification failed: {b}", file=sys.stderr)
            return False
    print(f"A1 icon installed: {target_ico} ({target_ico.stat().st_size} bytes, frames {sizes})")
    print(f"A1 image installed: {target_png} ({target_png.stat().st_size} bytes)")
    return True


if __name__ == "__main__":
    raise SystemExit(0 if install_and_verify() else 1)
