#!/usr/bin/env python3
"""Verifică events.json înainte de publicare. Iese cu 1 dacă ceva e greșit."""
import json
import sys
from datetime import date
from pathlib import Path

ROOT = Path(__file__).resolve().parent.parent
CATS = {"concert", "teatru", "standup", "party", "expo", "cinema", "festival", "workshop",
        "family", "conferinta", "sport", "altele"}
d = json.loads((ROOT / "events.json").read_text("utf-8"))
ev = [(c, e) for c in d["cities"] for e in c["events"]]
bad = []
ids = [e["id"] for _, e in ev]
if len(ids) != len(set(ids)):
    bad.append(f"{len(ids) - len(set(ids))} ID-uri dublate")
key = [(c["slug"], e["date"], e["time"], e["title"].lower(), e["venue"].lower()) for c, e in ev]
if len(key) != len(set(key)):
    bad.append(f"{len(key) - len(set(key))} evenimente dublate")
if len({c["slug"] for c in d["cities"]}) != len(d["cities"]):
    bad.append("orașe dublate")
for c in d["cities"]:
    if not (43.5 < c["lat"] < 48.4 and 20.2 < c["lon"] < 29.8):
        bad.append(f"{c['name']}: coordonate în afara României")
for c, e in ev:
    if e["category"] not in CATS:
        bad.append(f"{e['title']}: categoria {e['category']}")
    if not e["url"].startswith("https://"):
        bad.append(f"{e['title']}: link greșit")
    if (e.get("end_date") or e["date"]) < date.today().isoformat():
        bad.append(f"{e['title']}: a trecut")
    if e.get("image") and not (ROOT / e["image"]).exists():
        bad.append(f"{e['title']}: lipsește imaginea")
if len(ev) < 50:
    bad.append(f"doar {len(ev)} evenimente")
print("\n".join("✗ " + b for b in bad[:20]) or f"✓ {len(ev)} evenimente verificate, fără probleme", file=sys.stderr)
sys.exit(bool(bad))
