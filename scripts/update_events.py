#!/usr/bin/env python3
"""LocalEvent: colectează evenimentele din toate sursele și scrie events.json.

Reguli:
- robotul se prezintă cu numele lui și respectă robots.txt;
- citește doar date structurate publice (schema.org / API public);
- o sursă căzută nu oprește rularea: evenimentele ei viitoare se păstrează;
- orașul vine din adresa evenimentului; dacă nu poate fi recunoscut,
  evenimentul se sare (nu se mai pune implicit la București);
- nimic inventat: ce nu spune sursa (preț, oră, durată) rămâne necompletat.

Rulare:  python scripts/update_events.py [--only sursa1,sursa2] [--limit N]
"""
import argparse
import hashlib
import html
import json
import re
import sys
import threading
import time
import unicodedata
from concurrent.futures import ThreadPoolExecutor
from difflib import SequenceMatcher
from datetime import date, datetime, timedelta
from pathlib import Path
from urllib import robotparser
from urllib.parse import urljoin, urlparse
from zoneinfo import ZoneInfo

import requests

ROOT = Path(__file__).resolve().parent.parent
DATA = Path(__file__).resolve().parent / "data"
EVENTS = ROOT / "events.json"
STATE = DATA / "stare.json"
TZ = ZoneInfo("Europe/Bucharest")
BOT = "LocalEventBot"
UA = f"{BOT}/2.0 (+https://localevent.ro/despre.html; contact@localevent.ro)"
MAX_DAYS = 400          # cât de departe în viitor afișăm
RECHECK_DAYS = 5        # reverificăm o pagină neschimbată la atâtea zile

# facts_only: termenii site-ului rezervă textele și pozele, deci păstrăm doar
# faptele (titlu, dată, loc) și linkul către sursă.
# zilesinopti și stiudelasorina sunt oprite: termenii lor interzic preluarea fără acord scris.
# enabled=False oprește sursa, iar evenimentele ei dispar la următoarea rulare.
SOURCES = {
    "ticketstore":    {"label": "ticketstore.ro",    "enabled": True,  "facts_only": False},
    "startickets":    {"label": "startickets.ro",    "enabled": True,  "facts_only": False},
    "bilet.ro":       {"label": "bilet.ro",          "enabled": True,  "facts_only": False},
    "eventbook":      {"label": "eventbook.ro",      "enabled": True,  "facts_only": False},
    "iticket":        {"label": "iticket.ro",        "enabled": True,  "facts_only": False},
    "tandarica":      {"label": "teatrultandarica.ro", "enabled": True, "facts_only": False},
    "odeon":          {"label": "teatrul-odeon.ro",  "enabled": True,  "facts_only": False},
    "institutii":     {"label": "program oficial",   "enabled": True,  "facts_only": False},
    "zilesinopti":    {"label": "zilesinopti.ro",    "enabled": False, "facts_only": True},
    "stiudelasorina": {"label": "stiudelasorina.ro", "enabled": False, "facts_only": True},
}
RANK = {name: i for i, name in enumerate(SOURCES)}


def log(*a):
    print(*a, file=sys.stderr, flush=True)


# ---------------------------------------------------------------- utilitare
def fold(s):
    s = "".join(c for c in unicodedata.normalize("NFKD", (s or "")).lower()
                if unicodedata.category(c) != "Mn")
    return re.sub(r"[^a-z0-9]+", " ", s).strip()


def clean(s):
    s = re.sub(r"<[^>]+>", " ", html.unescape(html.unescape(str(s or ""))))
    s = re.sub(r"<[^>]+>", " ", s)
    s = s.replace("ş", "ș").replace("ţ", "ț").replace("Ş", "Ș").replace("Ţ", "Ț")
    s = re.sub("[\U0001d400-\U0001d7ff]", lambda m: unicodedata.normalize("NFKC", m.group()), s)  # litere „fancy”
    s = re.sub("[\u200b-\u200f\ufeff\u2060]", "", s)
    return re.sub(r"\s+", " ", unicodedata.normalize("NFC", s)).strip()


def short(s, n=280):
    s = clean(s)
    return s if len(s) <= n else s[:n].rsplit(" ", 1)[0].rstrip(" ,.;:-–") + "…"


class Blocked(Exception):
    """Site-ul cere verificare anti-robot sau refuză accesul: ne oprim."""


class Web:
    def __init__(self, delay):
        self.s = requests.Session()
        self.s.headers.update({"User-Agent": UA, "Accept-Language": "ro,en;q=0.5"})
        self.delay, self.lock, self.last, self.robots = delay, threading.Lock(), 0.0, {}

    def allowed(self, url):
        host = urlparse(url).netloc
        with self.lock:
            if host not in self.robots:
                rp = robotparser.RobotFileParser()
                try:
                    r = self.s.get(f"https://{host}/robots.txt", timeout=20)
                    ok = r.status_code == 200 and "<html" not in r.text[:500].lower()
                    rp.parse(r.text.splitlines() if ok else [])
                except requests.RequestException:
                    rp.parse([])
                self.robots[host] = rp
        return self.robots[host].can_fetch(BOT, url)

    def get(self, url, **kw):
        if not self.allowed(url):
            raise Blocked(f"robots.txt interzice {url}")
        for attempt in (1, 2):
            with self.lock:
                wait = self.last + self.delay - time.monotonic()
                if wait > 0:
                    time.sleep(wait)
                self.last = time.monotonic()
            try:
                r = self.s.get(url, timeout=30, **kw)
            except requests.RequestException:
                if attempt == 2:
                    raise
                time.sleep(3)
                continue
            if r.status_code in (401, 403, 429) or (len(r.content) < 20000 and "One moment, please" in r.text):
                raise Blocked(f"{urlparse(url).netloc} refuză accesul (HTTP {r.status_code})")
            if r.status_code >= 500 and attempt == 1:
                time.sleep(3)
                continue
            return r


# ---------------------------------------------------------------- orașe
class Places:
    ALIAS = {
        "bucharest": "bucuresti", "cluj": "cluj napoca", "turnu severin": "drobeta turnu severin",
        "drobeta": "drobeta turnu severin", "eforie nord": "eforie", "eforie sud": "eforie",
        "mamaia": "constanta", "tirgu mures": "targu mures", "marosvasarhely": "targu mures",
        "rosiorii de vede": "rosiori de vede", "sfantul gheorghe": "sfantu gheorghe",
        "popesti": "popesti leordeni", "neptun": "mangalia", "jupiter": "mangalia",
        "venus": "mangalia", "saturn": "mangalia", "olimp": "mangalia", "poiana brasov": "brasov",
        "tg mures": "targu mures", "tg jiu": "targu jiu", "rm valcea": "ramnicu valcea",
        "piatra neamt neamt": "piatra neamt", "odorheiul secuiesc": "odorheiu secuiesc",
    }

    def __init__(self):
        self.towns = json.loads((DATA / "orase.json").read_text("utf-8"))
        self.by_name, self.by_slug = {}, {}
        for t in self.towns:
            self.by_slug[t["slug"]] = t
            self.by_name.setdefault(fold(t["name"]), []).append(t)
        self.loc = {}
        for name, county, lat, lon, pop in json.loads((DATA / "localitati.json").read_text("utf-8")):
            self.loc.setdefault(fold(name), []).append((name, county, lat, lon, pop))

    def find(self, locality, address=""):
        raw = clean(locality)
        m = re.search(r"\(([^)]+)\)", raw)
        county = fold(m.group(1)) if m else ""
        k = fold(re.sub(r"\(.*?\)", "", raw))
        k = re.sub(r"^(municipiul|orasul|oras|comuna|com|sat|satul|loc|mun) ", "", k)
        k = re.sub(r" (sector(ul)? \d|romania|ro)$", "", k)
        k = re.sub(r"^bucuresti\b.*", "bucuresti", k)
        k = self.ALIAS.get(k, k)
        if not k:
            return None
        near = fold(address)
        if k in self.by_name:
            opts = self.by_name[k]
            return next((t for t in opts if fold(t["county"]) in (county, near) or
                         fold(t["county"]) in near), opts[0])
        opts = self.loc.get(k, [])
        if county:
            opts = [o for o in opts if fold(o[1]) == county]
        elif len(opts) > 1:
            opts = [o for o in opts if fold(o[1]) in near] or \
                   ([max(opts, key=lambda o: o[4])] if max(o[4] for o in opts) >= 1000 else [])
        if not opts:
            return None
        name, cty, lat, lon, pop = max(opts, key=lambda o: o[4])
        slug = fold(name).replace(" ", "-")
        if slug in self.by_slug and self.by_slug[slug]["county"] != cty:
            slug += "-" + fold(cty).replace(" ", "-")
        if slug not in self.by_slug:
            self.by_slug[slug] = {"slug": slug, "name": name, "county": cty, "lat": lat,
                                  "lon": lon, "pop": pop, "seat": False}
        return self.by_slug[slug]


# ---------------------------------------------------------------- categorii
RULES = [
    ("sport", r"handbal|baschet|volei|rugby|hochei|fotbal|atletism|mma|kickbox\w*|superliga|liga campionilor|champions league|cupa romaniei|meciul?"),
    ("standup", r"stand ?up|comedy (show|club|night)|roast|impro|improvizatie|radu isac|doru octavian dumitru|teo vio si costel|micutzu|bordea|natanticu|toma si cristi popesco"),
    ("family", r"(pentru|de) (toti )?copii(i|lor)?|copiilor|cei mici|kids|baby|marionete|bebelusi\w*|gradinita|atelier copii"
               r"|scufita rosie|motanul(ui)? incaltat|purcelusi|capra cu (trei|3) iezi|craiasa zapezii|iepurasul\w*|fetita cu chibrituri"
               r"|cenusareasa|alba ca zapada|albinuta maya|peppa|pinocchio|aladdin|rapunzel|dumbo|frozen|regatul de gheata"
               r"|vrajitorul din oz|punguta cu doi bani|ursul pacalit|degetica|fata babei|apolodor|play session|(?<!casa de )papusi"),
    ("cinema", r"film|filmul|cinema(teca)?|proiectie|documentar|scurtmetraj"),
    ("festival", r"festival\w*|fest"),
    ("expo", r"expozitie|expozitii|vernisaj|muzeu\w*|targ|targul|galerie|tur (cu ghid|ghidat)|guided tour"),
    ("conferinta", r"conferint\w+|summit|dezbatere|lansare de carte|simpozion|vizionarii"),
    ("workshop", r"workshop|atelier|ateliere|masterclass|curs|degustare"),
    ("party", r"party|nye|new year s eve|petrecere\w*|revelion\w*"),
    ("teatru", r"teatru|piesa|comedi[ea]|drama|monolog|one (wo)?man show|caragiale|shakespeare|cehov|moliere|musical|opera(?! rock)|opereta|balet|ballet|lacul lebedelor|spargatorul de nuci|la traviata|tosca|carmen|nabucco|rigoletto|liliacul|dans|circ"),
    ("concert", r"concert\w*|recital|simfonic\w*|jazz|rock|folk|live|orchestr\w+|filarmonic\w*|tribute|turneu|quartet|trio|dj|colinde|lansare (de )?(album|single|ep)|band|gospel"),
]
RULES = [(c, re.compile(rf"\b(?:{p})\b")) for c, p in RULES]
TYPE_CAT = {"TheaterEvent": "teatru", "MusicEvent": "concert", "ComedyEvent": "standup",
            "ChildrensEvent": "family", "SportsEvent": "sport",
            "ExhibitionEvent": "expo", "ScreeningEvent": "cinema", "DanceEvent": "teatru",
            "EducationEvent": "workshop", "BusinessEvent": "conferinta"}
VIBE = {"concert": "loud", "party": "loud", "standup": "loud", "teatru": "intim", "expo": "intim",
        "cinema": "intim", "conferinta": "intim", "family": "family"}


def categorize(title, hint=None, venue="", desc=""):
    """Categoria oficială a sursei (hint) e baza; titlul o corectează doar când
    spune clar altceva (copii, stand-up, sport). Fără hint: titlu, loc, descriere."""
    t = fold(title)
    hits = [c for c, rx in RULES if rx.search(t)]
    if hint in ("family", "standup", "conferinta", "expo"):
        return hint
    strong = [c for c in hits if c in ("sport", "standup", "family")]
    if strong:
        return strong[0]
    if hint:
        return hint
    if hits:
        return hits[0]
    v = fold(venue)
    if re.search(r"\b(teatr\w+|opera|cinema)\b", v):
        return "cinema" if "cinema" in v else "teatru"
    if re.search(r"\b(pub|club|jazz\w*|filarmonic\w*|ateneu\w*|arena|berari\w*|quantic|expirat|music|live\w*|bar)\b", v):
        return "concert"
    d = fold(desc)
    return next((c for c, rx in RULES if rx.search(d)), "altele")


# categoriile publicate de surse -> categoriile LocalEvent, în ordinea priorității
OFFICIAL = [
    ("family", "pentru copii|spectacole pentru copii|teatru copii|copii|familie|junior"),
    ("standup", "stand up comedy|stand up"),
    ("conferinta", "conferinte|conferinta|business"),
    ("sport", "sport"),
    ("cinema", "film|filme|proiectii"),
    ("expo", "expozitii|expozitie|tur|muzeu|targuri|arta vizuala"),
    ("festival", "festival|festivaluri"),
    ("workshop", "workshop|ateliere|cursuri"),
    ("party", "party|petreceri|clubbing"),
    ("teatru", "teatru|comedie|balet|balet dans|dans|opera|opereta|musical|spectacol|spectacole|magie|circ|spectacole de teatru"),
    ("concert", "concert|concerte|recital|jazz|muzica clasica|muzica populara|muzica live|tango|folclor|rock"),
]


def official(names):
    names = {fold(n) for n in names}
    if any("film" in n for n in names):
        names.add("film")
    return next((c for c, opts in OFFICIAL if names & set(opts.split("|"))), None)


# ---------------------------------------------------------------- normalizare
def parse_dt(s):
    """-> (YYYY-MM-DD, HH:MM sau '') în ora României."""
    s = str(s or "").strip().replace(" ", "T", 1)
    if not re.match(r"\d{4}-\d\d-\d\d", s):
        return None, ""
    if len(s) == 10:
        return s, ""
    try:
        d = datetime.fromisoformat(s.replace("Z", "+00:00"))
    except ValueError:
        return s[:10], ""
    if d.tzinfo:
        d = d.astimezone(TZ)
    hm = d.strftime("%H:%M")
    return d.strftime("%Y-%m-%d"), "" if hm == "00:00" else hm


def jsonld(text):
    out = []
    for b in re.findall(r"<script[^>]*ld\+json[^>]*>(.*?)</script>", text, re.S | re.I):
        try:
            d = json.loads(b.strip(), strict=False)
        except ValueError:
            continue
        for x in d if isinstance(d, list) else [d]:
            if isinstance(x, dict):
                out += x.get("@graph", [x])
    return [x for x in out if isinstance(x, dict)]


def ev_type(x):
    t = x.get("@type")
    t = t if isinstance(t, list) else [t]
    return next((k for k in t if isinstance(k, str) and (k.endswith("Event") or k == "Festival")), None)


def first(x):
    while isinstance(x, list):
        x = next((y for y in x if y), {})
    return x or {}


def min_price(offers):
    """Cel mai mic preț publicat, în lei. Fără preț publicat -> None."""
    vals = []
    for o in offers if isinstance(offers, list) else [offers]:
        if isinstance(o, dict) and o.get("priceCurrency", "RON") in ("RON", "LEI"):
            for k in ("price", "lowPrice"):
                try:
                    vals.append(float(str(o[k]).replace(",", ".")))
                except (KeyError, ValueError):
                    pass
    return min(vals) if vals else None


NOT_EVENT = re.compile(r"\b(voucher\w*|gift ?card|card cadou|abonament\w*|donati\w+|\d+ intrari|eveniment test|test|anulat[ae]?|amanat[ae]?|sold cadou|guided tour of)\b")


def make(source, places, *, title, start, end=None, venue="", locality="", street="", url="",
         price=None, free=False, image="", desc="", hint=None, lat=None, lon=None):
    title = clean(title)
    day, hour = parse_dt(start)
    if not title or not day or NOT_EVENT.search(fold(title)):
        return None
    last, _ = parse_dt(end)
    if last and last > day and (datetime.fromisoformat(last) - datetime.fromisoformat(day)).days == 1 \
            and hour >= "17:00":
        last = day  # se termină după miezul nopții, nu ține două zile
    town = places.find(locality, street)
    if not town:
        return None
    facts = SOURCES[source]["facts_only"]
    cat = categorize(title, hint, venue, desc)
    try:
        lat, lon = float(lat), float(lon)
        # acceptăm coordonatele doar dacă sunt chiar lângă orașul evenimentului
        exact = abs(lat - town["lat"]) < 0.35 and abs(lon - town["lon"]) < 0.45
    except (TypeError, ValueError):
        exact = False
    ev = {
        "id": source[:3] + "-" + hashlib.sha1(f"{url}|{day}|{hour}".encode()).hexdigest()[:10],
        "title": title[:160], "category": cat, "vibe": VIBE.get(cat, "casual"),
        "date": day, "time": hour, "venue": clean(venue) or town["name"], "address": clean(street),
        "price": "free" if free else "paid" if price else "unknown",
        "price_value": round(price) if price else 0,
        "source": source, "organizer": SOURCES[source]["label"], "url": url,
        "description": "" if facts else short(desc),
        "image": "", "image_src": "" if facts or not isinstance(image, str) else image,
        "city": town["slug"],
    }
    if last and last > day:
        ev["end_date"] = last
    if exact:
        ev.update(lat=round(lat, 5), lon=round(lon, 5), geocode_quality="source")
    return ev


def eventon_dt(s):
    """Pluginul EventON scrie ora locală cu un decalaj greșit: „2027-2-28T10:00+2:00”."""
    m = re.match(r"(\d{4})-(\d{1,2})-(\d{1,2})(?:T(\d{1,2}):(\d\d))?", str(s or ""))
    if not m:
        return s
    y, mo, d, h, mi = m.groups()
    return f"{y}-{int(mo):02d}-{int(d):02d}" + (f"T{int(h):02d}:{mi}" if h else "")


def from_jsonld(source, places, text, page_url, hint=None, city=None, eventon=False):
    evs, found = [], False
    for x in jsonld(text):
        kind = ev_type(x)
        if not kind:
            continue
        found = True
        if re.search(r"Cancelled|Postponed", str(x.get("eventStatus"))):
            continue
        loc = first(x.get("location"))
        if not isinstance(loc, dict):
            continue
        adr = loc.get("address") or {}
        if not isinstance(adr, dict):
            adr = {"streetAddress": str(adr), "addressLocality": str(adr).split(",")[-1]}
        country = adr.get("addressCountry") or "RO"
        country = country.get("name") if isinstance(country, dict) else country
        if fold(country) not in ("ro", "romania", "rou"):
            continue
        geo = loc.get("geo") if isinstance(loc.get("geo"), dict) else {}
        img = first(x.get("image"))
        img = img.get("url", "") if isinstance(img, dict) else img
        price = min_price(x.get("offers") or [])
        evs.append(make(
            source, places, title=x.get("name"),
            start=eventon_dt(x.get("startDate")) if eventon else x.get("startDate"),
            end=eventon_dt(x.get("endDate")) if eventon else x.get("endDate"),
            venue=loc.get("name") or (SOURCE_VENUE.get(source) if eventon else ""),
            locality=city or adr.get("addressLocality"), street=adr.get("streetAddress"),
            url=page_url, price=price, free=x.get("isAccessibleForFree") is True,
            image=urljoin(page_url, img) if img else "", desc=x.get("description"),
            hint=None if hint == "?" else hint or TYPE_CAT.get(kind), lat=geo.get("latitude"), lon=geo.get("longitude")))
    return [e for e in evs if e], found


# ---------------------------------------------------------------- surse
def sitemap(web, url):
    text = web.get(url).text
    out = {}
    for block in re.findall(r"<url>(.*?)</url>", text, re.S):
        m = re.search(r"<loc>\s*(?:<!\[CDATA\[)?\s*(.*?)\s*(?:\]\]>)?\s*</loc>", block, re.S)
        if m:
            d = re.search(r"<lastmod>\s*(.*?)\s*</lastmod>", block)
            out[html.unescape(m.group(1))] = d.group(1) if d else ""
    return out


SOURCE_VENUE = {"tandarica": "Teatrul Țăndărică", "odeon": "Teatrul Odeon"}


PARSER = 4   # crește când se schimbă regulile de citire: toate paginile se recitesc


def crawl(source, urls, places, old, state, web, limit, hint_fn=None, workers=4, **parse):
    """Descarcă doar paginile noi sau schimbate; restul vin din rularea trecută."""
    if not urls:
        raise RuntimeError("lista de evenimente e goală")
    if state.get("parser") != PARSER:
        state.clear()
        state["parser"] = PARSER
    seen = state.setdefault(source, {})
    for u in set(seen) - set(urls):
        del seen[u]
    today = date.today()
    keep, todo = [], []
    for u, mod in urls.items():
        s = seen.get(u)
        # împrăștiem reverificările ca să nu cadă toate în aceeași zi
        age = RECHECK_DAYS + int(hashlib.sha1(u.encode()).hexdigest(), 16) % 3
        if s and s["m"] == mod and (today - date.fromisoformat(s["c"])).days < age:
            keep += old.get(u, [])
        else:
            todo.append(u)
    skipped = todo[limit:] if limit else []
    todo = todo[:limit] if limit else todo
    for u in skipped:
        keep += old.get(u, [])
    stop, errors, lock = threading.Event(), [], threading.Lock()

    def one(u):
        if stop.is_set():
            return old.get(u, [])
        try:
            r = web.get(u)
            if r.status_code in (404, 410):
                return []
            r.raise_for_status()
            evs, found = from_jsonld(source, places, r.text, u, hint_fn(r.text) if hint_fn else None, **parse)
            with lock:
                seen[u] = {"m": urls[u], "c": today.isoformat()}
            return evs
        except Blocked as e:
            stop.set()
            errors.append(str(e))
        except Exception as e:                       # o pagină stricată nu oprește sursa
            errors.append(f"{u}: {str(e)[:90]}")
        return old.get(u, [])

    with ThreadPoolExecutor(workers) as ex:
        fresh = [e for evs in ex.map(one, todo) for e in evs]
    if errors:
        log(f"   {source}: {len(errors)} erori, ex.: {errors[0]}")
    if stop.is_set() and not fresh and not keep:
        raise Blocked(errors[0])
    log(f"   {source}: {len(urls)} pagini, {len(todo)} descărcate, {len(keep)} evenimente refolosite")
    return keep + fresh


def smart_hint(text):
    """Categoriile proprii ale evenimentului au iconița fa-tag (cele din meniu nu)."""
    return official(re.findall(r'/categorie/[^"]+"[^>]*>\s*([^<]+?)\s*<i class="fa\w* fa-tag"', text))


def src_ticketstore(places, old, state, limit):
    web = Web(0.25)
    urls = {u: m for u, m in sitemap(web, "https://ticketstore.ro/sitemap-events.xml").items() if "/ro/bilete/" in u}
    return crawl("ticketstore", urls, places, old, state, web, limit, smart_hint)


def src_startickets(places, old, state, limit):
    """Aceeași rețea cu ticketstore: luăm doar evenimentele care nu sunt acolo."""
    web = Web(0.25)
    num = lambda u: re.search(r"/bilete/(\d+)/", u).group(1)
    common = {num(u) for u in sitemap(web, "https://ticketstore.ro/sitemap-events.xml") if "/ro/bilete/" in u}
    urls = {u: m for u, m in sitemap(web, "https://www.startickets.ro/sitemap-events.xml").items()
            if "/ro/bilete/" in u and num(u) not in common}
    return crawl("startickets", urls, places, old, state, web, limit, smart_hint) if urls else []


def src_bilet(places, old, state, limit):
    web = Web(0.5)

    def hint(text):
        m = re.search(r"<title[^>]*>(.*?)</title>", text, re.S)
        parts = [fold(p) for p in clean(m.group(1)).split("|")] if m else []
        return official(parts[-2:])
    urls = {u: m for u, m in sitemap(web, "https://www.bilet.ro/sitemap-ev-g.xml").items()
            if not re.search(r"voucher|abonament|gift", u)}
    return crawl("bilet.ro", urls, places, old, state, web, limit, hint, workers=2)


def src_eventbook(places, old, state, limit):
    web, urls = Web(0.7), {}
    for page in ("", "music", "theater", "film", "sport", "other"):
        text = web.get("https://eventbook.ro/" + page).text
        for p in re.findall(r'href="(?:https://eventbook\.ro)?(/(?:music|theater|film|sport|other)/[^"?#]+)"', text):
            urls["https://eventbook.ro" + p] = ""
    cat = {"music": "concert", "theater": "teatru", "film": "cinema", "sport": "sport"}
    evs = crawl("eventbook", urls, places, old, state, web, limit, workers=2)
    for e in evs:
        c = cat.get(e["url"].split("/")[3])
        if c and e["category"] in ("altele", "festival"):
            e["category"], e["vibe"] = c, VIBE.get(c, "casual")
    return evs


def src_iticket(places, old, state, limit):
    web = Web(0.7)
    urls = dict.fromkeys(re.findall(r"https://iticket\.ro/event/[a-z0-9-]+(?=[\"'])",
                                    web.get("https://iticket.ro/events").text), "")
    return crawl("iticket", urls, places, old, state, web, limit, workers=2)


def eventon(source, sitemap_url, hint):
    """Teatre din București al căror program folosește pluginul EventON."""
    def run(places, old, state, limit):
        web = Web(0.5)
        since = (date.today() - timedelta(days=120)).isoformat()
        urls = {u: m for u, m in sitemap(web, sitemap_url).items() if "/events/" in u and m[:10] >= since}
        return crawl(source, urls, places, old, state, web, limit, lambda _: hint, workers=2,
                     city="București", eventon=True)
    return run


INSTITUTII = [  # (site, nume afișat, categorie, oraș) - calendar public The Events Calendar
    ("filarmonicabanatul.ro", "Filarmonica Banatul", "concert", "Timișoara"),
    ("teatruldramaturgilor.ro", "Teatrul Dramaturgilor Români", "teatru", "București"),
    ("filarmonicabotosani.ro", "Filarmonica Botoșani", "concert", "Botoșani"),
]


def src_institutii(places, old, state, limit):
    out, failed = [], []
    for host, name, cat, city in INSTITUTII:
        try:
            d = Web(1.0).get(f"https://{host}/wp-json/tribe/events/v1/events", params={
                "per_page": 50, "start_date": date.today().isoformat()}).json()
        except Exception as e:
            failed.append(f"{host}: {str(e)[:60]}")
            out += [e for evs in old.values() for e in evs if urlparse(e["url"]).netloc.endswith(host)]
            continue
        for x in d.get("events", []):
            v = first(x.get("venue"))
            img = x.get("image") or {}
            e = make("institutii", places, title=x.get("title"), start=x.get("start_date"), end=x.get("end_date"),
                     venue=v.get("venue") or name, locality=v.get("city") or city, street=v.get("address"),
                     url=x.get("url"), desc=x.get("description"), hint=cat,
                     image=img.get("url", "") if isinstance(img, dict) else "")
            if e:
                e["organizer"] = name
                out.append(e)
    if failed:
        log("   institutii, indisponibile acum:", "; ".join(failed))
    return out


def src_zilesinopti(places, old, state, limit):
    web = Web(0.3)
    urls = {u: m for u, m in sitemap(web, "https://zilesinopti.ro/eveniment-sitemap.xml").items()
            if re.search(r"/evenimente/[^/]+", u)}
    hint = lambda t: official(x.replace("-", " ") for x in re.findall(r"/categorie-eveniment/([a-z-]+)", t)) or "?"
    return crawl("zilesinopti", urls, places, old, state, web, limit, hint)


def src_stiudelasorina(places, old, state, limit):
    web, evs, page = Web(1.0), [], 1
    cats = {"spectacol-de-teatru": "family", "concert": "concert", "film": "cinema", "festival": "festival",
            "expozitie": "expo", "targ": "expo", "sport": "sport", "atelier": "family"}
    while page <= 12:
        r = web.get("https://stiudelasorina.ro/wp-json/tribe/events/v1/events", params={
            "per_page": 50, "page": page, "start_date": date.today().isoformat(),
            "end_date": (date.today() + timedelta(days=90)).isoformat()})
        d = r.json()
        for x in d.get("events", []):
            v = first(x.get("venue"))
            cost = clean(x.get("cost"))
            m = re.search(r"\d+", cost)
            slugs = [c.get("slug") for c in x.get("categories") or []]
            evs.append(make(
                "stiudelasorina", places, title=x.get("title"), start=x.get("start_date"), end=x.get("end_date"),
                venue=v.get("venue"), locality=v.get("city") or "București", street=v.get("address"), url=x.get("url"),
                price=float(m.group()) if m else None, free=bool(re.search(r"gratuit|free", cost, re.I)),
                hint=next((cats[s] for s in slugs if s in cats), "family")))
        if page >= int(d.get("total_pages") or 1):
            break
        page += 1
    if not evs:
        raise RuntimeError("API-ul nu a întors evenimente")
    return [e for e in evs if e]


FETCH = {"ticketstore": src_ticketstore, "startickets": src_startickets, "bilet.ro": src_bilet,
         "eventbook": src_eventbook, "iticket": src_iticket, "institutii": src_institutii,
         "tandarica": eventon("tandarica", "https://www.teatrultandarica.ro/wp-sitemap-posts-ajde_events-2.xml", "family"),
         "odeon": eventon("odeon", "https://teatrul-odeon.ro/ajde_events-sitemap.xml", "teatru"),
         "zilesinopti": src_zilesinopti, "stiudelasorina": src_stiudelasorina}


# ---------------------------------------------------------------- deduplicare
STOP = set("de la in si cu pe un o din al a ale lui the and at spectacol spectacolul concert concertul live turneu "
           "bilete teatru teatrul premiera show extraordinar regia sala ora orele 2026 2027 2028 "
           "ianuarie februarie martie aprilie mai iunie iulie august septembrie octombrie noiembrie decembrie".split())


def tokens(e, town_words):
    return {w for w in fold(e["title"]).split() if w not in STOP and w not in town_words
            and (len(w) > 1 and not re.fullmatch(r"[0-3]?\d", w))}


def minutes(t):
    return int(t[:2]) * 60 + int(t[3:5]) if t else None


def same_place(a, b):
    """Aceeași sală scrisă diferit; „sala mare” și „sala mică” rămân săli diferite."""
    a, b = set(a.split()), set(b.split())
    rooms = {"mare", "mica", "studio", "atelier", "pictura", "media"}
    if (a & rooms) != (b & rooms):
        return False
    a, b = a - {"sala", "teatrul", "de", "la", "din", "bucuresti"}, b - {"sala", "teatrul", "de", "la", "din", "bucuresti"}
    return bool(a and b) and len(a & b) / min(len(a), len(b)) >= 0.6


def dedupe(events, places):
    groups, out = {}, []
    for e in sorted(events, key=lambda e: (RANK.get(e["source"], 99), e["url"])):
        g = groups.setdefault((e["city"], e["date"]), [])
        tw = set(fold(places.by_slug[e["city"]]["name"]).split())
        a, ta, va = tokens(e, tw), minutes(e["time"]), fold(e["venue"])
        dup = None
        for b, tb, vb, kept in g:
            cross = e["source"] != kept["source"]
            soft = SOURCES[e["source"]]["facts_only"]          # e vine dintr-un agregator
            same_title = fold(e["title"]).replace(" ", "") == fold(kept["title"]).replace(" ", "")
            if ta is not None and tb is not None and abs(ta - tb) > 60:
                # agregatoarele greșesc uneori ora; casa de bilete are prioritate
                close = len(a & b) >= 2 and len(a & b) / min(len(a), len(b)) >= 0.75 and same_place(va, vb)
                if cross and soft and (same_title or close):
                    dup = kept
                    break
                continue
            if cross and SequenceMatcher(None, fold(e["title"]).replace(" ", ""),
                                         fold(kept["title"]).replace(" ", "")).ratio() >= 0.9:
                dup = kept
                break
            common = len(a & b) / max(1, min(len(a), len(b)))
            same_hour = ta is not None and ta == tb
            if (common >= 0.75 and (len(a & b) >= 2 or same_hour)) or \
                    (same_hour and va == vb and common >= 0.4) or \
                    (same_hour and e["source"] != kept["source"] and a & b and same_place(va, vb)) or fold(e["title"]) == fold(kept["title"]):
                # două reprezentații la ore diferite, din aceeași sursă, nu sunt dubluri
                if e["source"] == kept["source"] and ta != tb:
                    continue
                dup = kept
                break
        if dup:
            if dup["price"] == "unknown" and e["price"] != "unknown":
                dup["price"], dup["price_value"] = e["price"], e["price_value"]
            continue
        g.append((a, ta, va, e))
        out.append(e)
    return out


def merge_days(events):
    """Expoziție sau experiență deschisă zile la rând: un card „până la”, nu unul pe zi."""
    g = {}
    for e in events:
        g.setdefault((e["source"], e["url"], fold(e["title"]), fold(e["venue"])), []).append(e)
    out = []
    for evs in g.values():
        days = sorted({e["date"] for e in evs})
        first_day, last = date.fromisoformat(days[0]), max(e.get("end_date") or e["date"] for e in evs)
        dense = len(days) / ((date.fromisoformat(days[-1]) - first_day).days + 1) >= 0.5
        expo = evs[0]["category"] == "expo"
        if dense and (len(days) >= 3 and expo or len(days) >= 6 and evs[0]["category"] != "cinema"
                      and len({e["time"] for e in evs}) == 1):
            e = min(evs, key=lambda e: (e["date"], e["time"]))
            e["end_date"] = last
            out.append(e)
        else:
            out += evs
    return out


def merge_times(events):
    """Același titlu, în același loc și în aceeași zi, la ore diferite: un singur card."""
    g, out = {}, []
    for e in sorted(events, key=lambda e: (e["date"], e["time"])):
        same = g.setdefault((e["city"], e["date"], fold(e["title"])), [])
        va = fold(e["venue"])
        kept = next((k for k in same if fold(k["venue"]) == va or same_place(fold(k["venue"]), va)), None)
        if kept and kept["time"] and e["time"]:
            kept["times"] = sorted(set(kept.get("times", [kept["time"]])) | {e["time"]})
            continue
        same.append(e)
        out.append(e)
    return out


def unify(events, places):
    """Același spectacol, în turneu, are aceeași categorie în toate orașele."""
    g = {}
    for e in events:
        tw = set(fold(places.by_slug[e["city"]]["name"]).split())
        key = " ".join(w for w in fold(e["title"]).split() if w not in tw and w not in ("la", "ora", "sala", "premiera"))
        g.setdefault(re.sub(r"\b\d\d 00\b", "", key).strip(), []).append(e)
    for evs in g.values():
        cats = [e["category"] for e in evs if e["category"] != "altele"]
        if len(evs) > 1 and cats:
            best = max(sorted(set(cats)), key=cats.count)
            for e in evs:
                e["category"], e["vibe"] = best, VIBE.get(best, "casual")


# ---------------------------------------------------------------- principal
def main():
    ap = argparse.ArgumentParser()
    ap.add_argument("--only", default="")
    ap.add_argument("--limit", type=int, default=0)
    args = ap.parse_args()
    only = set(filter(None, args.only.split(",")))
    now = datetime.now(TZ)
    today, horizon = now.strftime("%Y-%m-%d"), (now + timedelta(days=MAX_DAYS)).strftime("%Y-%m-%d")
    alive = lambda e: (e.get("end_date") or e["date"]) >= today and e["date"] <= horizon

    places = Places()
    prev = json.loads(EVENTS.read_text("utf-8")) if EVENTS.exists() else {"cities": []}
    state = json.loads(STATE.read_text("utf-8")) if STATE.exists() else {}
    old = {name: [] for name in SOURCES}
    if "raw" in state:
        found = state["raw"]
    else:
        found = [dict(e, city=c["slug"]) for c in prev["cities"] for e in c["events"]]
    for e in found:
        if e["source"] in old and alive(e):
            old[e["source"]].append(e)
    if prev.get("version") != 2:
        state = {}
        old = {name: migrate(name, evs, places) for name, evs in old.items()}
    for evs in old.values():
        for e in evs:   # localitățile mici apărute în rulările trecute
            c = next((c for c in prev["cities"] if c["slug"] == e["city"]), None)
            if e["city"] not in places.by_slug and c:
                places.by_slug[e["city"]] = {k: c.get(k) for k in ("slug", "name", "county", "lat", "lon")}

    report, events = {}, []
    for name, cfg in SOURCES.items():
        if not cfg["enabled"]:
            state.pop(name, None)
            continue
        by_url = {}
        for e in old[name]:
            by_url.setdefault(e["url"], []).append(e)
        got, status = old[name], "neatinsă"
        if not only or name in only:
            log(f"▶ {name}")
            t = time.time()
            try:
                got = FETCH[name](places, by_url, state, args.limit)
                status = "ok"
            except Exception as e:
                status = f"indisponibilă: {str(e)[:120]}"
            log(f"   {name}: {status}, {len(got)} evenimente, {time.time() - t:.0f}s")
        got = [e for e in {e["id"]: e for e in got}.values() if alive(e)]
        report[name] = {"status": status, "events": len(got)}
        events += got

    # memoria robotului: tot ce s-a găsit, înainte de eliminarea dublurilor
    state["raw"] = [dict(e) for e in events]
    events = merge_times(dedupe(merge_days(events), places))
    unify(events, places)
    before = sum(1 for c in prev["cities"] for e in c["events"] if alive(e))
    if len(events) < 50 or (not only and before > 200 and len(events) < before * 0.4):
        log(f"✗ Doar {len(events)} evenimente față de {before} înainte. Nu suprascriu datele bune.")
        sys.exit(1)

    cities = {s: {k: t[k] for k in ("slug", "name", "county", "lat", "lon")} | {"events": []}
              for s, t in places.by_slug.items()}
    for e in events:
        cities[e.pop("city")]["events"].append(e)
    official = {t["slug"] for t in places.towns}
    listed = [c for c in cities.values() if c["events"] or c["slug"] in official]
    for c in listed:
        c["events"].sort(key=lambda e: (e["date"], e["time"], e["title"]))
    listed.sort(key=lambda c: fold(c["name"]))
    kept = {n: sum(e["source"] == n for e in events) for n in report}
    for n in report:
        report[n]["shown"] = kept[n]
    out = {"version": 2, "generated_at": now.isoformat(timespec="minutes"), "sources": report, "cities": listed}
    EVENTS.write_text(json.dumps(out, ensure_ascii=False, separators=(",", ":")), "utf-8")
    STATE.write_text(json.dumps(state, ensure_ascii=False, separators=(",", ":"), sort_keys=True), "utf-8")
    withev = sum(bool(c["events"]) for c in listed)
    log(f"\n✓ {len(events)} evenimente viitoare în {withev} localități (din {len(listed)} listate)")
    for n, r in report.items():
        log(f"   {n:15} {r['shown']:5} afișate / {r['events']:5} găsite   {r['status']}")


def migrate(source, evs, places):
    """Trecerea de la formatul vechi: oraș corect din adresă, ID stabil, fără date inventate."""
    out = []
    for e in evs:
        addr = e.get("address") or ""
        locality = addr.split(",")[-1].strip()
        t = places.find(locality, addr) or (places.by_slug.get(e["city"]) if e["city"] != "bucuresti" else None)
        if not t:
            continue
        n = make(source, places, title=e["title"], start=f"{e['date']}T{e.get('time') or '00:00'}",
                 venue=e.get("venue"), locality=t["name"], street=addr, url=e["url"],
                 price=e.get("price_value") if e.get("price") == "paid" else None, free=e.get("price") == "free",
                 hint=None if source == "zilesinopti" else e.get("category"))
        if n:
            n["city"] = t["slug"]
            out.append(n)
    return out


if __name__ == "__main__":
    main()
