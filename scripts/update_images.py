#!/usr/bin/env python3
"""LocalEvent: miniaturi WebP pentru evenimentele viitoare.

Descarcă doar pozele lipsă, le micșorează la 640 px și șterge din
events-images/ tot ce nu mai folosește niciun eveniment (GitHub Pages are
limită de 1 GB pentru tot site-ul).
"""
import hashlib
import io
import json
import sys
from concurrent.futures import ThreadPoolExecutor
from pathlib import Path

import requests
from PIL import Image, ImageOps

ROOT = Path(__file__).resolve().parent.parent
EVENTS, IMG = ROOT / "events.json", ROOT / "events-images"
UA = "LocalEventBot/2.0 (+https://localevent.ro/despre.html; contact@localevent.ro)"
WIDTH, QUALITY, MAX_BYTES = 640, 72, 15_000_000


def grab(src):
    name = hashlib.sha1(src.encode()).hexdigest()[:16] + ".webp"
    path = IMG / name
    if path.exists():
        return src, name, None
    try:
        r = requests.get(src, headers={"User-Agent": UA}, timeout=30)
        r.raise_for_status()
        if len(r.content) > MAX_BYTES:
            raise ValueError("fișier prea mare")
        im = ImageOps.exif_transpose(Image.open(io.BytesIO(r.content))).convert("RGB")
        if min(im.size) < 80:
            raise ValueError("imagine prea mică")
        im.thumbnail((WIDTH, WIDTH * 2))
        im.save(path, "WEBP", quality=QUALITY, method=4)
        return src, name, None
    except Exception as e:
        return src, None, f"{src[:90]}: {str(e)[:80]}"


def main():
    IMG.mkdir(exist_ok=True)
    data = json.loads(EVENTS.read_text("utf-8"))
    events = [e for c in data["cities"] for e in c["events"]]
    for e in events:
        if e.get("image") and not (ROOT / e["image"]).exists():
            e["image"] = ""
    todo = sorted({e["image_src"] for e in events if e.get("image_src", "").startswith("http")})
    with ThreadPoolExecutor(6) as ex:
        res = list(ex.map(grab, todo))
    ok = {src: name for src, name, err in res if name}
    errors = [err for _, _, err in res if err]
    for e in events:
        if e.get("image_src") in ok:
            e["image"] = "events-images/" + ok[e.pop("image_src")]
    used = {Path(e["image"]).name for e in events if e.get("image")}
    removed = 0
    for f in IMG.iterdir():
        if f.is_file() and f.name not in used:
            f.unlink()
            removed += 1
    EVENTS.write_text(json.dumps(data, ensure_ascii=False, separators=(",", ":")), "utf-8")
    size = sum(f.stat().st_size for f in IMG.iterdir()) / 1e6
    print(f"✓ {len(used)} imagini ({size:.1f} MB), {removed} șterse, {len(errors)} erori", file=sys.stderr)
    for x in errors[:5]:
        print("   " + x, file=sys.stderr)


if __name__ == "__main__":
    main()
