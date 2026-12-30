#!/usr/bin/env python3
"""LocalEvent: scrie sitemap.xml. Prima pagină poartă data ultimei colectări."""
import json
import sys
from pathlib import Path

ROOT = Path(__file__).resolve().parent.parent
BASE = "https://localevent.ro/"
PAGES = ["despre.html", "terms.html", "privacy.html"]

day = json.loads((ROOT / "events.json").read_text("utf-8"))["generated_at"][:10]
urls = [f"  <url><loc>{BASE}</loc><lastmod>{day}</lastmod></url>"]
urls += [f"  <url><loc>{BASE}{p}</loc></url>" for p in PAGES if (ROOT / p).exists()]
(ROOT / "sitemap.xml").write_text(
    '<?xml version="1.0" encoding="UTF-8"?>\n'
    '<urlset xmlns="http://www.sitemaps.org/schemas/sitemap/0.9">\n' + "\n".join(urls) + "\n</urlset>\n", "utf-8")
print(f"✓ sitemap.xml: {len(urls)} pagini", file=sys.stderr)
