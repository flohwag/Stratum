#!/usr/bin/env python3
"""Abfahrtsdisplay Baunach (VGN) fuer Raspberry Pi + Watterott RPi-Display (320x240, fbtft).

Daten: EFA-Fahrplanauskunft (Bayern-Fahrplan/Bahnland Bayern bzw. VGN, Echtzeit) und Open-Meteo (Wetter).
Abgeleitet vom MVG-/KVV-Display; Haltestellen: Baunach Raiffeisenbank und Baunach Bahnhof (VGN).

Abhaengigkeit: python3-pil, fonts-dejavu-core   (sudo apt install python3-pil fonts-dejavu-core)

Bildschirme (links/rechts antippen):  Raiffeisenbank -> Bahnhof -> Wetter -> (von vorn)
Bedienung am Touchscreen (oder Maus im Fenster / Pfeiltasten):
  links / rechts antippen   -> vorheriger/naechster Bildschirm (nach 2 min zurueck auf den ersten)
  Mitte antippen            -> Abfahrten Seite 2 <-> Seite 1
  2 s halten                -> Statusseite fuer 60 s, erneut halten = zurueck
Optionaler Taster an GPIO22 (BUTTON_GPIO): kurz = Seite wechseln, lang = Status.
Nachtmodus: 22:00-06:00 (Sa/So morgens bis 08:30) ist das Display dunkel; Antippen macht es
  fuer WAKE_SECONDS wieder hell (die Beruehrung zaehlt dabei nur als "aufwecken").
Netzfehler: Bei kurzen Aussetzern bleiben die letzten Abfahrten stehen (Uhr wird orange); eine
  Fehlerseite erscheint erst, wenn die Daten aelter als STALE_SECONDS sind.

ERSTER START: Die Haltestellen werden beim ersten Abruf automatisch gesucht. Pruefen/festlegen:
  python3 baunach_display.py --find-stop Baunach      # Server testen, Haltestellen + Kennung auflisten
  python3 baunach_display.py --dump                   # Rohdaten der ersten Abfahrt je Haltestelle zeigen
Die gefundene Kennung (z.B. de:09471:...) kann man in STATIONS als "id" eintragen.

Aufruf:
  python3 baunach_display.py                         # Dauerbetrieb, schreibt auf /dev/fb1
  python3 baunach_display.py --demo --window         # Fenster am PC, Maus = Touch (Beispieldaten)
  python3 baunach_display.py --demo --preview a.png  # nur PNG erzeugen
      [--screen N] [--page N] [--gestures tap_right,tap_center,...] [--ticker-time S]
      [--at "2026-12-05 07:00"]   # Uhrzeit vortaeuschen (Nachtmodus testen)
  python3 baunach_display.py --touch-test            # am Pi: Touch-Rohwerte und erkannte Gesten ausgeben
  python3 baunach_display.py --benchmark             # Zeichen-/Umrechnungszeiten messen (am Pi ausfuehren)
  python3 baunach_display.py --memtest               # Speicherverbrauch pro Programmteil messen
"""
import argparse, gc, glob, gzip, http.client, json, math, os, queue, re, socket, ssl, struct, sys, threading, time, urllib.request
from urllib.parse import quote, urlsplit, urljoin
from array import array
from datetime import datetime, timedelta
from functools import lru_cache
from PIL import Image, ImageChops, ImageDraw, ImageFont

# ---------------- Einstellungen ----------------
STATIONS = [   # erste Haltestelle = Startbildschirm
    # "search": Suchwort fuer die VGN-Haltestellensuche, "match": muss im Haltestellennamen vorkommen.
    # Optional "id": Haltestellenkennung (z.B. de:09471:...), dann entfaellt die Suche (siehe --find-stop).
    {"name": "Raiffeisenbank", "id": "de:09471:21033", "types": "BUS"},
    {"name": "Baunach Bahnhof", "id": "de:09471:21030", "types": "BUS, BAHN"},
]
# EFA-Server (Fahrplanauskunft); es wird der Reihe nach probiert, der erste funktionierende wird gemerkt.
EFA_BASES = ("https://bahnland-bayern.de/efa/",        # ganz Bayern (BEG), unterstuetzt rapidJSON
             "https://efa.vgn.de/vgnExt_oeffi/")       # VGN selbst
COORD = "coordOutputFormat=WGS84%5Bdd.ddddd%5D"
LIMIT = 30                                # so viele naechste Abfahrten abfragen
NEAR = (49.90, 10.86)                     # ungefaehre Lage von Baunach (hilft, die richtige Haltestelle zu finden)
NEAR_RADIUS = 0.10                        # Grad (~10 km)
ROWS = 7                                  # Anzahl angezeigter Abfahrten
UPDATE_SECONDS = 60
STALE_SECONDS = 300                       # aelter als das: bei Abruffehlern Fehlerseite statt alter Daten
SHOW_WEATHER = True                       # Wetterseite
WEATHER = {"name": "Baunach", "lat": 49.90, "lon": 10.86}
WEATHER_INTERVAL = 900                    # Sekunden zwischen Wetter-Abrufen
SCREEN_TIMEOUT = 120                      # Sekunden, dann zurueck auf Bildschirm 1 (0 = nie)
PAGE_TIMEOUT = 30                         # Sekunden bis zurueck auf Seite 1 der Abfahrten
STATUS_TIMEOUT = 60
LONG_PRESS = 2.0
SWIPE_MIN = 0.20                          # Mindest-Wischweg (nur Fenster-Modus/Long-Press-Pruefung)
BUTTON_GPIO = 22                          # SW1 auf dem RPi-Display v10 (BCM-Nummer); None = aus
USE_TOUCH = True                          # Touchscreen (ADS7846) als Eingabe nutzen
TOUCH_MAX = 4095                          # Wertebereich des ADS7846 (12 Bit)
TOUCH_X_MIN, TOUCH_X_MAX = 300, 3800      # Rohwerte-Kalibrierung X (bei Bedarf anpassen)
TOUCH_Y_MIN, TOUCH_Y_MAX = 300, 3800      # Rohwerte-Kalibrierung Y (bei Bedarf anpassen)
TOUCH_SWAP_XY, TOUCH_INVERT_X, TOUCH_INVERT_Y = True, False, True     # falls Touchrichtung nicht stimmt
FRAMEBUFFER = "/dev/fb1"                  # Watterott-Display (fb0 = HDMI)

NIGHT_MODE = True                         # Display nachts dunkel (Hintergrundbeleuchtung aus)
NIGHT_START = (22, 0)                     # ab dieser Uhrzeit dunkel
NIGHT_END_WEEKDAY = (6, 0)                # Morgen von Mo-Fr: ab hier wieder hell
NIGHT_END_WEEKEND = (8, 30)               # Morgen von Sa/So: ab hier wieder hell
WAKE_SECONDS = 30                         # Antippen in der Nacht: so lange hell, dann wieder dunkel
NIGHT_UPDATE_SECONDS = 300                # nachts seltener abrufen (spart Strom/Last)
BACKLIGHT_MODE = "gpio"                   # "gpio" (GPIO18, bei dir bewaehrt) | "sysfs" | "auto" (erst sysfs, dann gpio) | "off" (nur schwarz malen)
BACKLIGHT_SYSFS = "/sys/class/backlight"  # fuer "sysfs"/"auto"
BACKLIGHT_GPIO = 18                       # fuer "gpio"/"auto" (RPi-Display: high = an)

SHOW_TICKER = True                        # Stoerungsleiste ein/aus
TICKER_TYPES = {"INCIDENT", "EARLY_TERMINATION"}   # Meldungstypen, die angezeigt werden (INFO nicht)
TICKER_SPEED = 45                         # Laufschrift in Pixel pro Sekunde
TICKER_HEIGHT = 22
TICKER_GAP = 70                           # Luecke zwischen Textende und Wiederholung
TICKER_MAX_CHARS = 700

FONT_REG = ("/usr/share/fonts/truetype/dejavu/DejaVuSans.ttf", "DejaVuSans.ttf",   # Pi/Linux
            "C:/Windows/Fonts/segoeui.ttf", "arial.ttf",                          # Windows
            "/System/Library/Fonts/Supplemental/Arial.ttf", "Helvetica.ttc")      # macOS
FONT_BOLD = ("/usr/share/fonts/truetype/dejavu/DejaVuSans-Bold.ttf", "DejaVuSans-Bold.ttf",
             "C:/Windows/Fonts/segoeuib.ttf", "arialbd.ttf",
             "/System/Library/Fonts/Supplemental/Arial Bold.ttf", "Helvetica.ttc")
WEATHER_API = ("https://api.open-meteo.com/v1/forecast?latitude=%s&longitude=%s"
               "&current=temperature_2m,apparent_temperature,is_day,weather_code,wind_speed_10m"
               "&daily=weather_code,temperature_2m_max,temperature_2m_min,precipitation_probability_max"
               "&timezone=auto&forecast_days=4")

LINE_COLORS = {   # Beispiel: "941": "D82020",  (Linienname -> Hex-Farbe); sonst Farbe nach Verkehrsmittel
}
TYPE_COLORS = {
    "SBAHN": "00975F", "UBAHN": "0065AE", "TRAM": "D82020",
    "BUS": "005262", "REGIONAL_BUS": "005262", "BAHN": "6E6E6E", "SEV": "E08A00",
}
BG, FG, DIM, RED, ORANGE = (0, 0, 0), (255, 255, 255), (150, 150, 150), (255, 70, 70), (255, 170, 0)
BLACK = (0, 0, 0)


def hex2rgb(h):
    return tuple(int(h[i:i + 2], 16) for i in (0, 2, 4))


def line_style(label, ttype, sev=False):
    c = LINE_COLORS.get(str(label).upper().replace(" ", ""))
    if c is None:
        c = "E08A00" if sev else TYPE_COLORS.get(ttype, "6E6E6E")
    cols = [hex2rgb(x) for x in ((c,) if isinstance(c, str) else c)]
    lum = sum(0.299 * r + 0.587 * g + 0.114 * b for r, g, b in cols) / len(cols)
    return cols, (BLACK if lum > 150 else FG)


@lru_cache(maxsize=None)
def load_font(candidates, size):
    for c in candidates:
        try:
            return ImageFont.truetype(c, size)
        except OSError:
            pass
    return ImageFont.load_default(size)


class HttpStatusError(OSError):
    pass


_conns, _conn_lock = {}, threading.Lock()
_ssl_ctx = None


def ssl_context():
    """Ein einziger SSL-Kontext fuer alle Verbindungen (statt bei jedem Neuaufbau einen neuen anzulegen und das
    CA-Verzeichnis neu zu laden - das kostet auf dem Pi 1 Zeit und Speicher)."""
    global _ssl_ctx
    if _ssl_ctx is None:
        _ssl_ctx = ssl.create_default_context()
    return _ssl_ctx


def http_json(url, _depth=0):
    """GET + JSON. Verbindung bleibt offen (spart TLS-Aufbau); bei Aussetzern (z.B. Namensaufloesung)
    wird bis zu 3x versucht. Fehlermeldungen nennen den Server."""
    u = urlsplit(url)
    key = (u.scheme, u.netloc)
    path = (u.path or "/") + ("?" + u.query if u.query else "")
    hdr = {"User-Agent": "Mozilla/5.0 (private departure display Baunach)", "Accept": "application/json",
           "Accept-Encoding": "gzip"}
    with _conn_lock:
        for attempt in range(3):
            conn = _conns.get(key)
            if conn is None:
                if u.scheme == "https":
                    conn = http.client.HTTPSConnection(u.netloc, timeout=15, context=ssl_context())
                else:
                    conn = http.client.HTTPConnection(u.netloc, timeout=15)
                _conns[key] = conn
            try:
                conn.request("GET", path, headers=hdr)
                r = conn.getresponse()
                body = r.read()
                status, enc, loc = r.status, r.getheader("Content-Encoding"), r.getheader("Location")
                break
            except (http.client.HTTPException, OSError) as e:
                conn.close()
                _conns.pop(key, None)
                if attempt == 2 or isinstance(e, socket.timeout):
                    raise OSError("%s: %s" % (u.netloc, e)) from e
                if isinstance(e, socket.gaierror):       # DNS-Aussetzer: kurz warten, dann nochmal
                    time.sleep(2)
    if status in (301, 302, 307, 308) and loc and _depth < 3:
        return http_json(urljoin(url, loc), _depth + 1)
    if status >= 400:
        raise HttpStatusError("%s: HTTP %d" % (u.netloc, status))
    if enc == "gzip":
        body = gzip.decompress(body)
    return json.loads(body.decode("utf-8"))


# EFA-Produktklassen -> Darstellung (0 Zug, 1 S-Bahn, 2 U-Bahn, 3 Stadtbahn, 4 Tram, 5-7 Bus, 8 Seilbahn, 9 Schiff, 10 AST)
CLASS_MAP = {0: "BAHN", 1: "SBAHN", 2: "UBAHN", 3: "TRAM", 4: "TRAM", 5: "BUS", 6: "BUS", 7: "BUS", 8: "BUS", 9: "BUS", 10: "BUS"}


def ci(d, *names, default=None):
    """Wert aus einem Dict holen, ohne auf Gross-/Kleinschreibung der Schluessel zu achten."""
    if not isinstance(d, dict):
        return default
    low = {str(k).lower(): v for k, v in d.items()}
    for n in names:
        if n.lower() in low and low[n.lower()] not in (None, ""):
            return low[n.lower()]
    return default


def parse_iso(s):
    """ISO-Zeit (mit Zeitzone, auch 'Z') -> Sekunden seit 1970; None bei Fehlern."""
    if not s:
        return None
    try:
        return datetime.fromisoformat(str(s).replace("Z", "+00:00")).timestamp()
    except ValueError:
        return None


_working = {}          # merkt sich, welcher EFA-Server funktioniert hat


def efa_get(query, ok):
    """Fragt die EFA-Server der Reihe nach ab; liefert die erste brauchbare Antwort (ok(data) == True)."""
    order = list(range(len(EFA_BASES)))
    if "base" in _working:
        order.sort(key=lambda i: i != _working["base"])
    last = None
    for i in order:
        try:
            data = http_json(EFA_BASES[i] + query)
        except (OSError, ValueError) as e:            # Netz-/HTTP-/JSON-Fehler: naechster Server
            last = e
            continue
        if ok(data):
            _working["base"] = i
            return data
    if last is not None:
        raise last
    return None


def stop_list(data):
    lst = ci(data, "locations", default=[])
    return [c for c in lst if isinstance(c, dict) and ci(c, "type", default="stop") in ("stop", "any")]


def stop_search_query(name):
    return ("XML_STOPFINDER_REQUEST?outputFormat=rapidJSON&type_sf=any&name_sf=%s&locationServerActive=1&"
            "anyObjFilter_sf=2&%s" % (quote(name), COORD))


def departures_query(sid):
    return ("XML_DM_REQUEST?outputFormat=rapidJSON&type_dm=stop&name_dm=%s&mode=direct&useRealtime=1&"
            "limit=%d&depType=stopEvents&includeCompleteStopSeq=0&%s" % (quote(str(sid)), LIMIT, COORD))


def stop_candidates(search):
    return stop_list(efa_get(stop_search_query(search), lambda d: bool(stop_list(d))))


def _latlon(c):
    co = ci(c, "coord")
    if isinstance(co, (list, tuple)) and len(co) >= 2:
        try:
            a, b = float(co[0]), float(co[1])
        except (TypeError, ValueError):
            return None
        return (a, b) if a > b else (b, a)           # Deutschland: Breite (~50) ist groesser als Laenge (~10)
    return None


def _dist(c):
    ll = _latlon(c)
    return None if ll is None else (ll[0] - NEAR[0]) ** 2 + (ll[1] - NEAR[1]) ** 2


def resolve_stop(station):
    """Kennung der Haltestelle; wird einmal gesucht und dann gemerkt."""
    if station.get("id"):
        return str(station["id"])
    cands = stop_candidates(station.get("search") or station["name"])
    match = str(station.get("match", "")).lower()
    pool = [c for c in cands if match in str(ci(c, "name", default="")).lower()
            or match in str(ci(c, "disassembledName", default="")).lower()] or cands
    near = [c for c in pool if (_dist(c) is None) or _dist(c) <= NEAR_RADIUS ** 2] or pool
    if not near:
        raise OSError("Haltestelle '%s' nicht gefunden (siehe --find-stop)" % station["name"])
    best = min(near, key=lambda c: _dist(c) if _dist(c) is not None else 1e9)
    station["id"] = str(ci(best, "id"))
    station["resolved"] = ci(best, "name", default="?")
    return station["id"]


def extract_messages(ev):
    out = []
    for inf in ci(ev, "infos", default=[]) or []:
        if isinstance(inf, dict):
            txt = ci(inf, "subtitle", "content", "title", default="")
            if txt:
                out.append({"type": "INCIDENT", "text": txt})
        elif isinstance(inf, str):
            out.append(inf)
    return out


def _extract_efa_label(tr):
    """Echte Liniennummer (z. B. 941, 943, 944) ohne fuehrendes 'Bus ...' zurueckgeben."""
    prefixes = ("Regionalbus ", "Stadtbus ", "Bus ", "SEV ")

    def _strip_prefix(val):
        s = str(val or "").strip()
        for p in prefixes:
            if s.startswith(p):
                s = s[len(p):].strip()
                break
        return s

    number = _strip_prefix(ci(tr, "number", default=""))
    if number:
        return number

    name = _strip_prefix(ci(tr, "name", default=""))
    if name:
        return name

    return _strip_prefix(ci(tr, "disassembledName", default="?")) or "?"

def _extract_destination(ev, tr):
    for obj in (ci(ev, "destination", default=None), ci(tr, "destination", default=None)):
        if isinstance(obj, dict):
            dest = str(ci(obj, "name", "Name", default="") or "").strip()
            if dest:
                return dest
    return ""


def parse_departures(data):
    out = []
    for ev in ci(data, "stopEvents", default=[]) or []:
        planned = parse_iso(ci(ev, "departureTimePlanned", "departureTimeBaseTimetable"))
        est = parse_iso(ci(ev, "departureTimeEstimated"))
        if planned is None:
            planned = est
        if planned is None:
            continue
        tr = ci(ev, "transportation", default={})
        prod = ci(tr, "product", default={})
        status = [str(x).upper() for x in (ci(ev, "realtimeStatus", default=[]) or [])]
        label = _extract_efa_label(tr)
        cls = ci(prod, "class")
        if isinstance(cls, int) and cls in CLASS_MAP:
            ttype = CLASS_MAP[cls]
        elif label.startswith(("RB", "RE")):
            ttype = "BAHN"
        else:
            ttype = "BUS"
        out.append(dict(plannedDepartureTime=int(planned * 1000),
                        delayInMinutes=int(round((est - planned) / 60.0)) if est is not None else 0,
                        label=label,
                        destination=_extract_destination(ev, tr),
                        transportType=ttype,
                        cancelled=any("CANCEL" in x for x in status),
                        messages=extract_messages(ev)))
    return out


def departures_json(sid):
    return efa_get(departures_query(sid), lambda d: isinstance(d, dict) and ("stopEvents" in d or "locations" in d))


def fetch(station):
    return parse_departures(departures_json(resolve_stop(station)))


def http_text(url):
    """Rohe Antwort fuer die Diagnose: (Status, Inhaltstyp, Text)."""
    req = urllib.request.Request(url, headers={"User-Agent": "Mozilla/5.0 (private departure display Baunach)"})
    try:
        with urllib.request.urlopen(req, timeout=15) as r:
            return r.status, r.headers.get("Content-Type", "?"), r.read().decode("utf-8", "replace")
    except urllib.error.HTTPError as e:
        return e.code, e.headers.get("Content-Type", "?"), e.read().decode("utf-8", "replace")


def _probe(query, show_stops=True):
    """Fragt jeden EFA-Server ab und zeigt, was zurueckkommt; liefert die Haltestellen des ersten Treffers."""
    found = []
    for base in EFA_BASES:
        url = base + query
        try:
            st, ct, txt = http_text(url)
        except Exception as e:
            print("  FEHLER  %s\n          %s" % (base, e))
            continue
        try:
            lst = stop_list(json.loads(txt))
        except ValueError:
            lst = []
        print("  %-7s %s\n          HTTP %s, %s, %d Zeichen, %d Haltestellen\n          Anfang: %s" % (
            "TREFFER" if lst else "leer", base, st, ct.split(";")[0], len(txt), len(lst), txt[:140].replace("\n", " ")))
        if lst and not found:
            found = lst
    return found


def _print_stops(lst):
    for c in lst:
        d = _dist(c)
        print("  Kennung %-24s %-44s %s" % (ci(c, "id"), ci(c, "name"),
              "(%.1f km von Baunach)" % (d ** 0.5 * 100) if d is not None else ""))


def find_stop_cli(name):
    print("Suche '%s' auf allen EFA-Servern:" % name)
    found = _probe(stop_search_query(name))
    if found:
        print("\n%d Haltestellen gefunden (Kennung in STATIONS als \"id\" eintragbar):" % len(found))
        _print_stops(found)
        return
    print("\nKontrolle: Suche nach 'Bamberg' (muss es geben):")
    ctrl = _probe(stop_search_query("Bamberg"))
    print("\n-> Die Kontrolle liefert %d Treffer." % len(ctrl) if ctrl else
          "\n-> Auch die Kontrolle liefert nichts: Server nicht erreichbar oder Anfrage nicht akzeptiert (siehe Anfang der Antworten oben).")


def dump_cli():
    for st in STATIONS:
        st = dict(st)
        sid = resolve_stop(st)
        data = departures_json(sid)
        evs = ci(data, "stopEvents", default=[]) or []
        print("== %s (Kennung %s, gefunden als '%s'): %d Abfahrten" % (st["name"], sid, st.get("resolved", "-"), len(evs)))
        if evs:
            print(json.dumps(evs[0], indent=2, ensure_ascii=False)[:3000])
        else:
            print(json.dumps(data, indent=2, ensure_ascii=False)[:800])


# ---------------- Wetter ----------------
WMO_TEXT = {0: "Klar", 1: "Überwiegend klar", 2: "Teils bewölkt", 3: "Bedeckt", 45: "Nebel", 48: "Reifnebel",
            51: "Leichter Nieselregen", 53: "Nieselregen", 55: "Starker Nieselregen",
            56: "Gefrierender Nieselregen", 57: "Gefrierender Nieselregen", 61: "Leichter Regen",
            63: "Regen", 65: "Starker Regen", 66: "Gefrierender Regen", 67: "Gefrierender Regen",
            71: "Leichter Schneefall", 73: "Schneefall", 75: "Starker Schneefall", 77: "Schneegriesel",
            80: "Leichte Regenschauer", 81: "Regenschauer", 82: "Heftige Regenschauer",
            85: "Leichte Schneeschauer", 86: "Schneeschauer", 95: "Gewitter",
            96: "Gewitter mit Hagel", 99: "Gewitter mit Hagel"}
WEEKDAYS = ["Mo", "Di", "Mi", "Do", "Fr", "Sa", "So"]


def weather_kind(code):
    if code == 0:
        return "clear"
    if code in (1, 2):
        return "partly"
    if code in (45, 48):
        return "fog"
    if code in (51, 53, 55, 56, 57, 61, 63, 65, 66, 67, 80, 81, 82):
        return "rain"
    if code in (71, 73, 75, 77, 85, 86):
        return "snow"
    if code in (95, 96, 99):
        return "thunder"
    return "cloud"


def fetch_weather():
    j = http_json(WEATHER_API % (WEATHER["lat"], WEATHER["lon"]))
    c, dly = j["current"], j["daily"]
    n = len(dly["time"])
    pop = dly.get("precipitation_probability_max") or [None] * n
    days = [dict(date=dly["time"][i], code=dly["weather_code"][i], tmax=dly["temperature_2m_max"][i],
                 tmin=dly["temperature_2m_min"][i], pop=pop[i]) for i in range(n)]
    return dict(temp=c["temperature_2m"], feels=c.get("apparent_temperature"), code=c["weather_code"],
                is_day=c.get("is_day", 1), wind=c.get("wind_speed_10m"), days=days)


def deg(v):
    return "-" if v is None else "%d°" % round(v)


def draw_weather_icon(img, cx, cy, s, kind, is_day=True):
    ic = weather_icon_image(s, kind, is_day)
    img.paste(ic, (cx - s // 2, cy - s // 2), ic)


@lru_cache(maxsize=64)
def weather_icon_image(s, kind, is_day=True):
    k = 4
    S = s * k
    ic = Image.new("RGBA", (S, S), (0, 0, 0, 0))
    d = ImageDraw.Draw(ic)
    YEL, LIGHT, DARK = (255, 200, 0, 255), (205, 210, 220, 255), (140, 146, 158, 255)
    P = lambda v: int(v * S)

    def sun(x, y, r):
        for i in range(8):
            a = i * math.pi / 4
            d.line([(P(x + math.cos(a) * r * 1.55), P(y + math.sin(a) * r * 1.55)),
                    (P(x + math.cos(a) * r * 2.15), P(y + math.sin(a) * r * 2.15))], fill=YEL, width=max(2, P(0.05)))
        d.ellipse([P(x - r), P(y - r), P(x + r), P(y + r)], fill=YEL)

    def moon(x, y, r):
        d.ellipse([P(x - r), P(y - r), P(x + r), P(y + r)], fill=(235, 235, 245, 255))
        d.ellipse([P(x - r + 0.12), P(y - r - 0.07), P(x + r + 0.12), P(y + r - 0.07)], fill=(0, 0, 0, 0))

    def cloud(ox, oy, sc, col):
        for (x, y, r) in ((0.30, 0.58, 0.17), (0.50, 0.46, 0.23), (0.72, 0.58, 0.16)):
            d.ellipse([P(ox + (x - r) * sc), P(oy + (y - r) * sc), P(ox + (x + r) * sc), P(oy + (y + r) * sc)], fill=col)
        d.rounded_rectangle([P(ox + 0.28 * sc), P(oy + 0.56 * sc), P(ox + 0.78 * sc), P(oy + 0.75 * sc)],
                            radius=P(0.08 * sc), fill=col)

    if kind == "clear":
        sun(0.5, 0.5, 0.2) if is_day else moon(0.5, 0.5, 0.26)
    elif kind == "partly":
        sun(0.36, 0.34, 0.14) if is_day else moon(0.36, 0.34, 0.18)
        cloud(0.10, 0.12, 0.9, LIGHT)
    elif kind == "cloud":
        cloud(0.0, 0.0, 1.0, LIGHT)
    elif kind == "fog":
        for i, y in enumerate((0.34, 0.5, 0.66)):
            d.line([(P(0.18 + 0.05 * (i % 2)), P(y)), (P(0.82 - 0.05 * (i % 2)), P(y))], fill=LIGHT, width=P(0.07))
    elif kind == "rain":
        cloud(0.0, -0.08, 1.0, DARK)
        for x in (0.32, 0.50, 0.68):
            d.line([(P(x + 0.04), P(0.66)), (P(x - 0.04), P(0.82))], fill=(90, 170, 255, 255), width=P(0.05))
    elif kind == "snow":
        cloud(0.0, -0.08, 1.0, LIGHT)
        for x, y in ((0.32, 0.72), (0.50, 0.84), (0.68, 0.72)):
            d.ellipse([P(x - 0.045), P(y - 0.045), P(x + 0.045), P(y + 0.045)], fill=(255, 255, 255, 255))
    elif kind == "thunder":
        cloud(0.0, -0.08, 1.0, DARK)
        d.polygon([(P(0.54), P(0.58)), (P(0.38), P(0.80)), (P(0.50), P(0.80)), (P(0.44), P(0.96)),
                   (P(0.66), P(0.72)), (P(0.54), P(0.72))], fill=YEL)
    return ic.resize((s, s), Image.LANCZOS)


def render_weather(size, wx, err, dots):
    w, h = size
    img = Image.new("RGB", size, BG)
    d = ImageDraw.Draw(img)
    f, fb, fs = load_font(FONT_REG, 15), load_font(FONT_BOLD, 15), load_font(FONT_REG, 12)
    header(d, size, "Wetter " + WEATHER["name"], dots=dots, stale=bool(err and wx is not None))
    if wx is None:
        d.text((6, 44), "Fehler beim Abruf:" if err else "Lade Wetterdaten ...", font=fb, fill=RED if err else DIM)
        if err:
            d.text((6, 66), fit(d, str(err), f, w - 12), font=f, fill=DIM)
        return img
    draw_weather_icon(img, 52, 80, 78, weather_kind(wx["code"]), bool(wx.get("is_day", 1)))
    d.text((108, 32), deg(wx["temp"]), font=load_font(FONT_BOLD, 44), fill=FG)
    d.text((108, 86), fit(d, WMO_TEXT.get(wx["code"], "-"), fb, w - 114), font=fb, fill=FG)
    wind = "-" if wx.get("wind") is None else "%d km/h" % round(wx["wind"])
    d.text((108, 108), fit(d, "gefühlt %s · Wind %s" % (deg(wx.get("feels")), wind), fs, w - 114), font=fs, fill=DIM)
    today = wx["days"][0] if wx["days"] else None
    if today:
        pop = "" if today.get("pop") is None else " · Regen %d %%" % today["pop"]
        d.text((108, 124), fit(d, "Heute %s / %s%s" % (deg(today["tmax"]), deg(today["tmin"]), pop), fs, w - 114),
               font=fs, fill=DIM)
    d.line([(8, 146), (w - 8, 146)], fill=(60, 60, 60), width=1)
    for i, day in enumerate(wx["days"][1:4]):
        cx = 53 + i * 107
        try:
            wd = WEEKDAYS[datetime.strptime(day["date"], "%Y-%m-%d").weekday()]
        except ValueError:
            wd = "?"
        d.text((cx, 152), wd, font=fb, fill=FG, anchor="ma")
        draw_weather_icon(img, cx, 190, 36, weather_kind(day["code"]), True)
        d.text((cx, 208), "%s / %s" % (deg(day["tmax"]), deg(day["tmin"])), font=f, fill=FG, anchor="ma")
        if day.get("pop") is not None:
            d.text((cx, 226), "Regen %d %%" % day["pop"], font=load_font(FONT_REG, 11), fill=DIM, anchor="ma")
    return img


# ---------------- Beispieldaten (Zeiten, Ziele und Meldungen erfunden) ----------------
def _mk(now):
    return lambda m, label, dest, t="BUS", d=0, c=False, msgs=(): dict(
        plannedDepartureTime=now + m * 60000, delayInMinutes=d, label=label, destination=dest,
        transportType=t, cancelled=c, messages=list(msgs))


def demo_raiffeisenbank():
    mk = _mk(int(time.time() * 1000))
    msg = [{"type": "INCIDENT", "text": "Umleitung wegen Baustelle, Haltestelle wird nicht bedient"}]
    return [mk(4, "941", "Bamberg"), mk(11, "942", "Ebern", d=3), mk(18, "943", "Memmelsdorf"),
            mk(35, "944", "Bamberg ZOB", d=1, msgs=msg), mk(52, "947", "Zapfendorf"), mk(70, "941", "Bamberg"),
            mk(85, "942", "Ebern", c=True), mk(100, "943", "Memmelsdorf"), mk(130, "944", "Bamberg ZOB")]


def demo_bahnhof():
    mk = _mk(int(time.time() * 1000))
    return [mk(7, "RB", "Bamberg", "BAHN"), mk(22, "RB", "Ebern", "BAHN", d=2), mk(37, "RB", "Bamberg", "BAHN"),
            mk(51, "941", "Bamberg"), mk(67, "RB", "Ebern", "BAHN"), mk(82, "RB", "Bamberg", "BAHN", d=5),
            mk(97, "947", "Zapfendorf"), mk(112, "RB", "Ebern", "BAHN")]


def demo_weather():
    t = datetime.now().date()
    codes = [(2, 11, 3, 20), (61, 9, 4, 80), (3, 8, 2, 30), (71, 1, -3, 60)]
    return dict(temp=10.4, feels=8.2, code=2, is_day=1, wind=14.0,
                days=[dict(date=(t + timedelta(days=i)).isoformat(), code=c, tmax=mx, tmin=mn, pop=p)
                      for i, (c, mx, mn, p) in enumerate(codes)])


DEMO_STATIONS = [{"name": "Baunach Raiffeisenbank", "id": "demo-1", "demo": demo_raiffeisenbank},
                 {"name": "Baunach Bahnhof", "id": "demo-2", "demo": demo_bahnhof}]


def fit(draw, text, font, width):
    while text and draw.textlength(text, font=font) > width:
        text = text[:-1]
    return text


# ---------------- Stoerungsleiste ----------------
def msg_text(m):
    if isinstance(m, str):
        return m
    if isinstance(m, dict):
        t = m.get("type")
        if t and TICKER_TYPES and t not in TICKER_TYPES:
            return None
        for k in ("text", "message", "title", "description"):
            if m.get(k):
                return str(m[k])
    return None


def upcoming(deps):
    now_ms = time.time() * 1000
    rows = [d for d in deps if d.get("plannedDepartureTime") is not None
            and d["plannedDepartureTime"] >= now_ms - 30000]
    rows.sort(key=lambda x: x["plannedDepartureTime"])
    return rows


def clean(t):
    return re.sub(r"\s+", " ", re.sub(r"<[^>]+>", " ", str(t))).strip()


def ticker_text(deps):
    groups = {}
    near = upcoming(deps)[:ROWS * 2]
    for dep in near:
        for m in dep.get("messages") or []:
            t = msg_text(m)
            if t:
                labels = groups.setdefault(clean(t), [])
                if str(dep.get("label", "?")) not in labels:
                    labels.append(str(dep.get("label", "?")))
    parts = ["%s: %s" % ("/".join(sorted(l)), t) for t, l in groups.items() if t]
    for d in [d for d in near if d.get("cancelled")][:3]:
        parts.append("%s %s %s f\u00e4llt aus" % (
            d.get("label", "?"), d.get("destination", ""),
            datetime.fromtimestamp(d["plannedDepartureTime"] / 1000).strftime("%H:%M")))
    return "   +++   ".join(dict.fromkeys(parts))[:TICKER_MAX_CHARS]


class Ticker:
    ICON_W = 24

    def __init__(self, width):
        self.w, self.h = width, TICKER_HEIGHT
        self.font = load_font(FONT_BOLD, 13)
        self.text, self.wide, self.cycle = "", None, 0

    def set_text(self, text):
        if text == self.text:
            return
        self.text = text
        if not text:
            self.wide = None
            return
        d = ImageDraw.Draw(Image.new("RGB", (1, 1)))
        tw = int(d.textlength(text, font=self.font))
        avail = self.w - self.ICON_W - 4
        y = (self.h - 13) // 2 - 2
        if tw <= avail:
            self.cycle = 0
            self.wide = Image.new("RGB", (avail, self.h), ORANGE)
            ImageDraw.Draw(self.wide).text((0, y), text, font=self.font, fill=BLACK)
        else:
            self.cycle = tw + TICKER_GAP
            self.wide = Image.new("RGB", (self.cycle + avail, self.h), ORANGE)
            dd = ImageDraw.Draw(self.wide)
            for x in (0, self.cycle):
                dd.text((x, y), text, font=self.font, fill=BLACK)
        self._prepare_raw()

    @property
    def active(self):
        return self.wide is not None

    @property
    def scrolls(self):
        return self.active and self.cycle > 0

    def _icon(self):
        img = Image.new("RGB", (self.ICON_W, self.h), ORANGE)
        d = ImageDraw.Draw(img)
        cy = self.h // 2
        d.polygon([(12, cy - 8), (3, cy + 7), (21, cy + 7)], fill=BLACK)
        d.text((12, cy + 2), "!", font=load_font(FONT_BOLD, 10), fill=ORANGE, anchor="mm")
        return img

    def _prepare_raw(self):
        wd, h = self.wide.width, self.h
        data = to_rgb565(self.wide)
        self._wide_rows = [data[y * wd * 2:(y + 1) * wd * 2] for y in range(h)]
        idata = to_rgb565(self._icon())
        self._icon_rows = [idata[y * self.ICON_W * 2:(y + 1) * self.ICON_W * 2] for y in range(h)]
        self._pad = to_rgb565(Image.new("RGB", (4, 1), ORANGE))

    def frame(self, t):
        img = Image.new("RGB", (self.w, self.h), ORANGE)
        avail = self.w - self.ICON_W - 4
        off = int(t * TICKER_SPEED) % self.cycle if self.cycle else 0
        img.paste(self.wide.crop((off, 0, off + avail, self.h)), (self.ICON_W, 0))
        img.paste(self._icon(), (0, 0))
        return img

    def frame_raw(self, t):
        avail = self.w - self.ICON_W - 4
        off = int(t * TICKER_SPEED) % self.cycle if self.cycle else 0
        a, b = off * 2, (off + avail) * 2
        return b"".join(self._icon_rows[y] + self._wide_rows[y][a:b] + self._pad for y in range(self.h))


# ---------------- Zeichnen ----------------
def header(d, size, title, page=0, dots=None, stale=False):
    """Kopfzeile: Titel (bei Bedarf kleiner geschrieben), Seitenpunkte unten mittig, Uhr rechts."""
    w = size[0]
    fb, fs = load_font(FONT_BOLD, 15), load_font(FONT_REG, 11)
    d.rectangle([0, 0, w, 27], fill=(30, 30, 30))
    avail = (206 if page else 250)
    tf = fb
    for size_ in (15, 14, 13, 12, 11):
        tf = load_font(FONT_BOLD, size_)
        if d.textlength(title, font=tf) <= avail:
            break
    d.text((6, 4 + (15 - size_) // 2), fit(d, title, tf, avail), font=tf, fill=FG)
    if dots and dots[0] > 1:
        n, cur = dots
        for i in range(n):
            x = w // 2 - (n - 1) * 5 + i * 10
            d.ellipse([x - 2, 23, x + 2, 27], fill=FG if i == cur else (90, 90, 90))
    if page:
        d.text((w - 62, 8), "Seite %d" % (page + 1), font=fs, fill=DIM, anchor="ra")
    d.text((w - 6, 4), datetime.now().strftime("%H:%M"), font=fb, fill=ORANGE if stale else FG, anchor="ra")


@lru_cache(maxsize=256)
def badge_image(label, ttype, sev, w, h):
    cols, tcol = line_style(label, ttype, sev)
    k = 3 if len(cols) > 1 else 1
    badge = Image.new("RGB", (w * k, h * k), cols[0])
    if len(cols) > 1:
        ImageDraw.Draw(badge).polygon([(0, h * k), (w * k, 0), (w * k, h * k)], fill=cols[1])
        badge = badge.resize((w, h), Image.LANCZOS)
    mask = Image.new("L", (w * 4, h * 4), 0)
    ImageDraw.Draw(mask).rounded_rectangle([0, 0, w * 4 - 1, h * 4 - 1], radius=20, fill=255)
    ImageDraw.Draw(badge).text((w // 2, h // 2), str(label), font=load_font(FONT_BOLD, 15), fill=tcol, anchor="mm")
    badge = badge.convert("RGBA")
    badge.putalpha(mask.resize((w, h), Image.LANCZOS))
    return badge


def draw_badge(img, x, y, w, h, label, ttype, sev, font=None):
    b = badge_image(str(label), ttype, bool(sev), w, h)
    img.paste(b, (x, y), b)


def render(deps, size, error=None, page=0, ticker_strip=None, title="", dots=None, loading=False, stale=False):
    w, h = size
    img = Image.new("RGB", size, BG)
    d = ImageDraw.Draw(img)
    f = load_font(FONT_REG, 15)
    fb = load_font(FONT_BOLD, 15)
    header(d, size, title, page, dots, stale)
    if error:
        d.text((6, 40), "Fehler beim Abruf:", font=fb, fill=RED)
        d.text((6, 62), fit(d, str(error), f, w - 12), font=f, fill=DIM)
        d.text((6, 84), "Neuer Versuch in 10 s ...", font=f, fill=DIM)
        return img
    y0 = 30
    if ticker_strip is not None:
        img.paste(ticker_strip, (0, 28))
        y0 = 28 + TICKER_HEIGHT + 2
    rows = upcoming(deps)
    rh = (h - y0) // ROWS
    for i, dep in enumerate(rows[page * ROWS:(page + 1) * ROWS]):
        y = y0 + i * rh
        cancelled = dep.get("cancelled", False)
        draw_badge(img, 4, y + 2, 54, rh - 5, dep.get("label", "?"), dep.get("transportType"),
                   dep.get("sev", False), fb)
        t = datetime.fromtimestamp(dep["plannedDepartureTime"] / 1000).strftime("%H:%M")
        delay = int(dep.get("delayInMinutes") or 0)
        tcol = RED if cancelled else FG
        d.text((w - 6, y + rh // 2), t, font=fb, fill=tcol, anchor="rm")
        tw = d.textlength(t, font=fb)
        if cancelled:
            d.line([w - 6 - tw, y + rh // 2, w - 6, y + rh // 2], fill=RED, width=2)
            right = w - 6 - tw - 6
        elif delay >= 1 or delay <= -3:
            ds = "%+d" % max(-99, min(99, delay))
            d.text((w - 6 - tw - 6, y + rh // 2), ds, font=f, fill=ORANGE if delay > 0 else FG, anchor="rm")
            right = w - 6 - tw - 6 - d.textlength(ds, font=f) - 6
        else:
            right = w - 6 - tw - 6
        dest = fit(d, str(dep.get("destination", "")), f, right - 66)
        d.text((66, y + rh // 2), dest, font=f, fill=DIM if cancelled else FG, anchor="lm")
    if not rows[page * ROWS:(page + 1) * ROWS]:
        d.text((6, y0 + 20), "Lade Abfahrten ..." if loading else "Keine (weiteren) Abfahrten", font=f, fill=DIM)
    return img


def rss_mb():
    """Speicherverbrauch dieses Prozesses in MB (aus /proc; None, wenn nicht verfuegbar)."""
    try:
        with open("/proc/self/status") as fh:
            for line in fh:
                if line.startswith("VmRSS"):
                    return int(line.split()[1]) / 1024.0
    except (OSError, ValueError):
        pass
    return None


def status_lines(info, station_ids):
    fmt = lambda t: t.strftime("%d.%m. %H:%M:%S") if t else "-"
    cutoff = datetime.now() - timedelta(hours=24)
    errs = [t for t, _ in info["errors"] if t > cutoff]
    return [("Start", fmt(info["start"])),
            ("Letzter Abruf", fmt(info["last_ok"])),
            ("Letztes Wetter", fmt(info["weather_ok"])),
            ("Fehler (24 h)", str(len(errs))),
            ("Speicher", "%d MB" % rss_mb() if rss_mb() is not None else "-"),
            ("Stationen", ", ".join(station_ids))], len(errs)


def render_status(size, info, station_ids):
    w, h = size
    img = Image.new("RGB", size, BG)
    d = ImageDraw.Draw(img)
    f = load_font(FONT_REG, 15)
    fb = load_font(FONT_BOLD, 15)
    header(d, size, "Status")
    lines, errs = status_lines(info, station_ids)
    for i, (k, v) in enumerate(lines):
        d.text((6, 34 + i * 22), k, font=f, fill=DIM)
        d.text((w - 6, 34 + i * 22), fit(d, v, fb, w - 130), font=fb,
               fill=RED if (k.startswith("Fehler") and errs) else FG, anchor="ra")
    if info["errors"]:
        d.text((6, 174), "Letzter Fehler:", font=f, fill=DIM)
        d.text((6, 196), fit(d, str(info["errors"][-1][1]), f, w - 12), font=f, fill=ORANGE)
    return img


# ---------------- Ausgabe ----------------
def to_rgb565_slow(img):
    data = img.convert("RGB").tobytes()
    px = array("H", [((data[i] & 0xF8) << 8) | ((data[i + 1] & 0xFC) << 3) | (data[i + 2] >> 3)
                     for i in range(0, len(data), 3)])
    if sys.byteorder == "big":
        px.byteswap()
    return px.tobytes()


_LUT_R = [v & 0xF8 for v in range(256)]
_LUT_G_HI = [v >> 5 for v in range(256)]
_LUT_G_LO = [((v >> 2) & 7) << 5 for v in range(256)]
_LUT_B = [v >> 3 for v in range(256)]


def to_rgb565(img):
    r, g, b = img.convert("RGB").split()
    hi = ImageChops.add(r.point(_LUT_R), g.point(_LUT_G_HI))
    lo = ImageChops.add(g.point(_LUT_G_LO), b.point(_LUT_B))
    return Image.merge("LA", (lo, hi) if sys.byteorder == "little" else (hi, lo)).tobytes()


def fb_size():
    base = "/sys/class/graphics/%s/" % os.path.basename(FRAMEBUFFER)
    with open(base + "virtual_size") as fh:
        w, h = (int(x) for x in fh.read().strip().split(","))
    with open(base + "bits_per_pixel") as fh:
        bpp = int(fh.read())
    if bpp != 16:
        sys.exit("Framebuffer hat %d bpp, erwartet 16 (RGB565)." % bpp)
    return w, h


class Framebuffer:
    def __init__(self, path, size):
        self.f, self.w, self.prev = open(path, "r+b", buffering=0), size[0], None

    def full(self, img):
        prev, self.prev = self.prev, img
        y0, y1 = 0, img.height
        if prev is not None and prev.size == img.size:
            bbox = ImageChops.difference(prev, img).getbbox()
            if bbox is None:
                return
            y0, y1 = bbox[1], bbox[3]
        self.f.seek(y0 * self.w * 2)
        self.f.write(to_rgb565(img.crop((0, y0, img.width, y1))))

    def strip(self, img, y):
        self.prev = None
        self.f.seek(y * self.w * 2)
        self.f.write(to_rgb565(img))

    def strip_raw(self, data, y):
        self.prev = None
        self.f.seek(y * self.w * 2)
        self.f.write(data)


def is_night(dt):
    t = (dt.hour, dt.minute)
    if t >= NIGHT_START:
        return True
    return t < (NIGHT_END_WEEKEND if dt.weekday() >= 5 else NIGHT_END_WEEKDAY)


class Backlight:
    """Hintergrundbeleuchtung schalten; Art ueber BACKLIGHT_MODE ("gpio", "sysfs", "auto", "off")."""

    def __init__(self):
        self.sysfs, self.max, self.gpio = None, 1, None
        if not NIGHT_MODE or BACKLIGHT_MODE == "off":
            return
        if BACKLIGHT_MODE in ("sysfs", "auto"):
            for p in sorted(glob.glob(os.path.join(BACKLIGHT_SYSFS, "*"))):
                try:
                    with open(os.path.join(p, "max_brightness")) as fh:
                        self.max = int(fh.read().strip() or 1)
                    if os.access(os.path.join(p, "brightness"), os.W_OK):
                        self.sysfs = p
                        return
                except (OSError, ValueError):
                    continue
        if BACKLIGHT_MODE in ("gpio", "auto") and BACKLIGHT_GPIO is not None:
            try:
                import RPi.GPIO as GPIO
                GPIO.setwarnings(False)
                GPIO.setmode(GPIO.BCM)
                GPIO.setup(BACKLIGHT_GPIO, GPIO.OUT, initial=GPIO.HIGH)
                self.gpio = GPIO
            except Exception as e:
                print("Hintergrundbeleuchtung nicht schaltbar (%s) - nachts wird nur schwarz gemalt." % e,
                      file=sys.stderr)

    def set(self, on):
        try:
            if self.sysfs:
                with open(os.path.join(self.sysfs, "brightness"), "w") as fh:
                    fh.write(str(self.max if on else 0))
            elif self.gpio:
                self.gpio.output(BACKLIGHT_GPIO, self.gpio.HIGH if on else self.gpio.LOW)
        except Exception as e:
            print("Hintergrundbeleuchtung: %s" % e, file=sys.stderr)


# ---------------- Eingabe ----------------
def classify_tap(pos, held):
    """Nur kurzes Tippen (links/Mitte/rechts) und langes Druecken fuer die Statusseite."""
    if held < 0.05:
        return None
    if held >= LONG_PRESS:
        return "long"
    x = pos[0]
    if x < 0.22:
        return "tap_left"
    if x > 0.78:
        return "tap_right"
    return "tap_center"


class Button:
    def __init__(self, pin):
        self.gpio = None
        self.down_at = None
        self.fired = False
        if pin is None:
            return
        try:
            import RPi.GPIO as GPIO
            GPIO.setwarnings(False)
            GPIO.setmode(GPIO.BCM)
            GPIO.setup(pin, GPIO.IN, pull_up_down=GPIO.PUD_UP)
            self.gpio, self.pin = GPIO, pin
        except Exception as e:
            print("Taster nicht verfuegbar (%s) - weiter ohne." % e, file=sys.stderr)

    def poll(self):
        if not self.gpio:
            return None
        pressed = self.gpio.input(self.pin) == 0
        now = time.time()
        if pressed and self.down_at is None:
            self.down_at, self.fired = now, False
        elif pressed and not self.fired and now - self.down_at >= LONG_PRESS:
            self.fired = True
            return "long"
        elif not pressed and self.down_at is not None:
            held, fired, self.down_at = now - self.down_at, self.fired, None
            if not fired and held >= 0.05:
                return "short"
        return None


class TouchButton:
    FMT = "llHHi"

    def __init__(self, debug=False):
        self.fd, self.debug = None, debug
        self.down_at, self.fired, self.start = None, False, None
        self.cx = self.cy = None
        self.last_abs = 0.0
        self.size = struct.calcsize(self.FMT)
        path = self.find()
        if not path:
            print("Kein Touch-Eingabegeraet gefunden - weiter ohne Touch.", file=sys.stderr)
            return
        try:
            self.fd = os.open(path, os.O_RDONLY | os.O_NONBLOCK)
        except OSError as e:
            print("Touch nicht lesbar (%s) - weiter ohne." % e, file=sys.stderr)

    @staticmethod
    def find():
        try:
            with open("/proc/bus/input/devices") as fh:
                blocks = fh.read().split("\n\n")
        except OSError:
            return None
        for b in blocks:
            if re.search(r"ads7846|tsc2046|touchscreen", b, re.I):
                m = re.search(r"event(\d+)", b)
                if m:
                    return "/dev/input/event" + m.group(1)
        return None

    @staticmethod
    def _scale(val, vmin, vmax):
        span = vmax - vmin
        if span <= 0:
            return 0.0
        return min(max((val - vmin) / span, 0.0), 1.0)

    def norm(self):
        x = self._scale(self.cx, TOUCH_X_MIN, TOUCH_X_MAX)
        y = self._scale(self.cy, TOUCH_Y_MIN, TOUCH_Y_MAX)
        if TOUCH_SWAP_XY:
            x, y = y, x
        if TOUCH_INVERT_X:
            x = 1.0 - x
        if TOUCH_INVERT_Y:
            y = 1.0 - y
        return (x, y)

    def poll(self):
        if self.fd is None:
            return None
        ev = None
        while True:
            try:
                data = os.read(self.fd, self.size)
            except OSError:
                break
            if len(data) < self.size:
                break
            sec, usec, etype, code, value = struct.unpack(self.FMT, data)
            t = sec + usec / 1e6 if sec else time.time()
            if etype == 3 and code in (0, 1):
                if code == 0:
                    self.cx = value
                else:
                    self.cy = value
                if self.debug and self.cx is not None and self.cy is not None:
                    print(f"  raw: x={self.cx} y={self.cy} -> norm={tuple(round(v, 3) for v in self.norm())}")
                self.last_abs = t
                if self.down_at is not None and self.start is None and None not in (self.cx, self.cy):
                    self.start = self.norm()
            elif etype == 1 and code == 0x14A:
                if value == 1:
                    self.down_at, self.fired, self.start = t, False, None
                    if None not in (self.cx, self.cy) and abs(t - self.last_abs) < 0.1:
                        self.start = self.norm()
                elif self.down_at is not None:
                    held, fired, start, self.down_at = t - self.down_at, self.fired, self.start, None
                    end = self.norm() if None not in (self.cx, self.cy) else None
                    if not fired:
                        pos = end or start
                        e = classify_tap(pos, held) if pos else ("short" if held >= 0.05 else None)
                        if self.debug:
                            print("losgelassen: Start=%s Ende=%s Dauer=%.2fs -> %s" % (
                                tuple(round(v, 2) for v in start) if start else None,
                                tuple(round(v, 2) for v in end) if end else None, held, e))
                        ev = e or ev
        if self.down_at is not None and not self.fired and time.time() - self.down_at >= LONG_PRESS:
            moved = self.start is not None and None not in (self.cx, self.cy) and \
                max(abs(a - b) for a, b in zip(self.start, self.norm())) >= SWIPE_MIN
            if not moved:
                self.fired = True
                ev = "long"
                if self.debug:
                    print("gehalten -> long")
        return ev


class Fetcher:
    def __init__(self, sync=False):
        self.sync, self.lock, self.busy, self.results = sync, threading.Lock(), set(), []
        self.q = queue.Queue()
        if not sync:
            threading.Thread(target=self._run, daemon=True).start()

    def submit(self, key, fn):
        with self.lock:
            if key in self.busy:
                return
            self.busy.add(key)
        if self.sync:
            self._do(key, fn)
        else:
            self.q.put((key, fn))

    def _do(self, key, fn):
        try:
            res = (key, fn(), None)
        except Exception as e:
            res = (key, None, e)
        with self.lock:
            self.busy.discard(key)
            self.results.append(res)

    def _run(self):
        while True:
            key, fn = self.q.get()
            self._do(key, fn)

    def collect(self):
        with self.lock:
            out, self.results = self.results, []
        return out


# ---------------- Anwendung ----------------
class App:
    def __init__(self, size, demo=False, fixed_time=None, sync=False, fake_dt=None):
        self.size, self.demo, self.fixed_time = size, demo, fixed_time
        self.fake_dt, self.t_ref = fake_dt, time.time()
        self.awake_until, self.was_dark = 0.0, False
        self.fetcher = Fetcher(sync)
        src = DEMO_STATIONS if demo else STATIONS
        self.stations = [dict(s, deps=[], err=None, last=0.0, ok_at=0.0, ticker="", loaded=False)
                         for s in src]
        self.show_weather = SHOW_WEATHER
        self.weather, self.weather_err, self.weather_last = None, None, 0.0
        self.n_screens = len(self.stations) + (1 if self.show_weather else 0)
        self.screen = self.page = 0
        self.page_until = self.screen_until = self.status_until = 0.0
        self.info = {"start": datetime.now(), "last_ok": None, "weather_ok": None, "errors": []}
        self.ticker = Ticker(size[0])
        self.version, self.last_key, self.t0 = 0, None, time.time()
        self.raw_strips = False
        self.keep_page = False

    def _error(self, e):
        self.info["errors"] = (self.info["errors"] + [(datetime.now(), e)])[-50:]

    def interval(self, now, err=None):
        night = self.dark(now)
        return (60 if night else 10) if err else (NIGHT_UPDATE_SECONDS if night else UPDATE_SECONDS)

    def refresh(self, now):
        for key, val, err in self.fetcher.collect():
            self._apply(key, val, err)
        cur = self.screen if self.screen < len(self.stations) else None
        for i in sorted(range(len(self.stations)), key=lambda i: i != cur):
            st = self.stations[i]
            if st["last"] == 0.0 or now - st["last"] >= self.interval(now, st["err"]):
                self.fetcher.submit(("station", i), st["demo"] if st.get("demo") else (lambda st=st: fetch(st)))
        if self.show_weather and (self.weather_last == 0.0 or
                                  now - self.weather_last >= (60 if self.weather_err else WEATHER_INTERVAL)):
            self.fetcher.submit("weather", demo_weather if self.demo else fetch_weather)
        for key, val, err in self.fetcher.collect():
            self._apply(key, val, err)

    def _apply(self, key, val, err):
        now = time.time()
        self.version += 1
        if key == "weather":
            self.weather_last = now
            if err:
                self.weather_err = err
                self._error(err)
            else:
                self.weather, self.weather_err, self.info["weather_ok"] = val, None, datetime.now()
        else:
            st = self.stations[key[1]]
            st["last"], st["loaded"] = now, True
            if err:                              # alte Daten und Laufschrift bleiben stehen
                st["err"] = err
                self._error(err)
            else:
                st["deps"], st["err"], st["ok_at"], self.info["last_ok"] = val, None, now, datetime.now()
                st["ticker"] = ticker_text(st["deps"]) if SHOW_TICKER else ""

    def station(self):
        return self.stations[self.screen] if self.screen < len(self.stations) else None

    def local_dt(self, now):
        if self.fake_dt is not None:
            return self.fake_dt + timedelta(seconds=now - self.t_ref)
        return datetime.fromtimestamp(now)

    def dark(self, now):
        return NIGHT_MODE and now >= self.awake_until and is_night(self.local_dt(now))

    def handle(self, ev, now):
        if not ev:
            return
        if self.dark(now):
            self.awake_until = now + WAKE_SECONDS
            self.screen = self.page = 0
            self.status_until = 0.0
            self.last_key = None
            return
        if NIGHT_MODE and is_night(self.local_dt(now)):
            self.awake_until = now + WAKE_SECONDS
        self.last_key = None
        if ev == "long":
            self.status_until = 0.0 if self.status_until > now else now + STATUS_TIMEOUT
            return
        if self.status_until > now:
            self.status_until = 0.0
            return
        if ev in ("tap_left", "tap_right", "swipe_left", "swipe_right") and self.n_screens > 1:
            step = 1 if ev in ("tap_right", "swipe_left") else -1
            self.screen = (self.screen + step) % self.n_screens
            self.page = 0
            self.screen_until = now + SCREEN_TIMEOUT if self.screen else 0.0
        elif ev in ("tap_center", "swipe_up", "swipe_down", "short") and self.station():
            if ev in ("tap_center", "short"):
                self.page = 0 if self.page else 1
            else:
                self.page = 1 if ev == "swipe_up" else 0
            self.page_until = now + PAGE_TIMEOUT if self.page else 0.0
        if self.screen and SCREEN_TIMEOUT:
            self.screen_until = now + SCREEN_TIMEOUT

    def update_timeouts(self, now):
        if not self.keep_page:
            if self.page and now > self.page_until:
                self.page, self.last_key = 0, None
            if self.screen and SCREEN_TIMEOUT and now > self.screen_until:
                self.screen, self.page, self.last_key = 0, 0, None

    def step(self, now):
        self.refresh(now)
        if self.dark(now):
            if self.was_dark:
                return []
            self.was_dark = True
            return [("full", Image.new("RGB", self.size, BG)), ("backlight", False)]
        frames = self._step(now)
        if self.was_dark:
            self.was_dark, self.last_key = False, None
            frames = self._step(now) + [("backlight", True)]
        return frames

    def _step(self, now):
        self.refresh(now)
        self.update_timeouts(now)
        st = self.station()
        self.ticker.set_text(st["ticker"] if st else "")
        show_status = self.status_until > now
        # Abruffehler: alte Daten weiter zeigen (Uhr orange); Fehlerseite nur ohne Daten oder wenn sie zu alt sind
        err_show = None
        if st and st["err"] and (not st["deps"] or now - st["ok_at"] > STALE_SECONDS):
            err_show = st["err"]
        stale = bool(st and st["err"] and err_show is None)
        use_ticker = self.ticker.active and not show_status and st is not None and err_show is None
        tt = self.fixed_time if self.fixed_time is not None else now - self.t0
        key = (show_status, self.screen, self.page, datetime.now().strftime("%H:%M"), self.version,
               use_ticker, err_show is not None, stale)
        dots = (self.n_screens, self.screen)
        if key != self.last_key:
            self.last_key = key
            if show_status:
                img = render_status(self.size, self.info, [str(s.get("id") or "-") for s in self.stations])
            elif st:
                img = render(st["deps"], self.size, err_show, self.page,
                             self.ticker.frame(tt) if use_ticker else None, st["name"], dots,
                             loading=not st["loaded"], stale=stale)
            else:
                img = render_weather(self.size, self.weather, self.weather_err, dots)
            return [("full", img)]
        if use_ticker and self.ticker.scrolls:
            if self.raw_strips:
                return [("strip_raw", self.ticker.frame_raw(tt), 28)]
            return [("strip", self.ticker.frame(tt), 28)]
        return []

    @property
    def scrolling(self):
        return self.ticker.scrolls and self.status_until <= time.time() and self.station() is not None


def run_window(app, scale=2):
    import tkinter as tk
    from PIL import ImageTk
    w, h = app.size
    root = tk.Tk()
    root.title("Baunach-Display (Maus: links/Mitte/rechts tippen, halten = Status; Pfeiltasten)")
    label = tk.Label(root, bd=0)
    label.pack()
    state = {"base": None, "photo": None, "press": None}

    def show():
        im = state["base"].resize((w * scale, h * scale), Image.NEAREST)
        state["photo"] = ImageTk.PhotoImage(im)
        label.configure(image=state["photo"])

    def pos(e):
        return (min(max(e.x / (w * scale), 0), 1), min(max(e.y / (h * scale), 0), 1))

    def on_press(e):
        state["press"] = {"t": time.time(), "p0": pos(e), "p1": pos(e), "fired": False}

    def on_move(e):
        if state["press"]:
            state["press"]["p1"] = pos(e)

    def on_release(e):
        p = state["press"]
        state["press"] = None
        if p and not p["fired"]:
            app.handle(classify_tap(pos(e), time.time() - p["t"]), time.time())

    keymap = {"Left": "tap_left", "Right": "tap_right", "Up": "tap_center", "Down": "tap_center",
              "space": "tap_center", "s": "long"}
    root.bind("<ButtonPress-1>", on_press)
    root.bind("<B1-Motion>", on_move)
    root.bind("<ButtonRelease-1>", on_release)
    root.bind("<Key>", lambda e: app.handle(keymap.get(e.keysym), time.time()))

    def tick():
        now = time.time()
        p = state["press"]
        if p and not p["fired"] and now - p["t"] >= LONG_PRESS and \
                max(abs(a - b) for a, b in zip(p["p0"], p["p1"])) < SWIPE_MIN:
            p["fired"] = True
            app.handle("long", now)
        changed = False
        for fr in app.step(now):
            if fr[0] == "full":
                state["base"] = fr[1].copy()
            elif fr[0] == "backlight":
                continue
            elif state["base"] is not None:
                state["base"].paste(fr[1], (0, fr[2]))
            changed = True
        if changed and state["base"] is not None:
            show()
        root.after(30, tick)

    tick()
    root.mainloop()


def benchmark():
    daytime = datetime.now().replace(hour=12, minute=0, second=0, microsecond=0)
    app = App((320, 240), demo=True, sync=True, fake_dt=daytime)
    now = time.time()
    app.refresh(now)

    def timeit(label, fn, n=5):
        fn()
        t = time.time()
        for _ in range(n):
            fn()
        print("%-42s %7.1f ms" % (label, (time.time() - t) / n * 1000))

    imgs = {}
    badge_image.cache_clear()
    weather_icon_image.cache_clear()

    def full(i):
        app.screen, app.last_key = i, None
        return next(fr[1] for fr in app.step(now) if fr[0] == "full")

    for i, name in enumerate(("Haltestelle 1", "Haltestelle 2", "Wetter")):
        t = time.time()
        imgs[name] = full(i)
        print("%-42s %7.1f ms" % ("Bild zeichnen (erstes Mal): " + name, (time.time() - t) * 1000))
        timeit("Bild zeichnen (danach):   " + name, lambda: imgs.__setitem__(name, full(i)))
    img = imgs["Haltestelle 1"]
    assert img.size == (320, 240)
    timeit("Umrechnen RGB565, ganzes Bild (neu)", lambda: to_rgb565(img))
    timeit("Umrechnen RGB565, ganzes Bild (alt, Python)", lambda: to_rgb565_slow(img), n=2)
    app.screen, app.last_key = 0, None
    app.step(now)
    timeit("Laufschrift: Streifen (Bild + umrechnen)", lambda: to_rgb565(app.ticker.frame(time.time())), n=20)
    timeit("Laufschrift: Streifen (fertige Bytes)", lambda: app.ticker.frame_raw(time.time()), n=20)
    assert all(app.ticker.frame_raw(t) == to_rgb565(app.ticker.frame(t)) for t in (0, 1.3, 7.7, 100)), "Streifen stimmt nicht!"
    print("Streifen Bytes == Bild: ok")
    assert to_rgb565(img) == to_rgb565_slow(img), "Umrechnung stimmt nicht ueberein!"
    print("Umrechnung neu == alt: ok")


def memtest(rounds=100):
    """Misst den Speicherverbrauch (RSS) nach jedem Programmteil. Wo er pro Runde deutlich waechst, sitzt das Leck.
    Die Netzwerk-Teile brauchen Internet und rufen die erste Haltestelle aus STATIONS ab."""
    def mem():
        gc.collect()
        return rss_mb() or 0.0

    def phase(name, fn, n, every):
        base = mem()
        for i in range(1, n + 1):
            fn(i)
            if i % every == 0 or i == n:
                cur = mem()
                print("%-44s Runde %3d: %6.1f MB  (%+.1f MB seit Start des Teils)" % (name, i, cur, cur - base), flush=True)

    print("Start: %.1f MB (Python %s)" % (mem(), sys.version.split()[0]))
    app = App((320, 240), demo=True, sync=True, fake_dt=datetime.now().replace(hour=12, minute=0))
    app.refresh(time.time())
    n = rounds

    def draw(i):
        app.screen, app.last_key = i % 3, None
        app.step(time.time() + i)
    phase("1 Zeichnen (Haltestellen + Wetter)", draw, n, max(n // 4, 1))

    img = next(fr[1] for fr in app.step(time.time() + 9999) if fr[0] == "full") if app.last_key is None else Image.new("RGB", (320, 240))
    phase("2 Umrechnen aufs Display-Format", lambda i: to_rgb565(img), n * 3, max(n // 2, 1))

    tk = Ticker(320)

    def ticker(i):
        tk.set_text("Meldung %d: %s" % (i, "Stoerung auf der Strecke " * (3 + i % 20)))
        for k in range(20):
            tk.frame_raw(i + k)
    phase("3 Laufschrift (neuer Text + Bilder)", ticker, n, max(n // 4, 1))

    def dep_url():
        return EFA_BASES[_working.get("base", 0)] + departures_query(resolve_stop(dict(STATIONS[0])))

    def net_keepalive(i):
        http_json(dep_url())
        time.sleep(1)

    def net_reconnect(i):
        for c in list(_conns.values()):
            c.close()
        _conns.clear()
        http_json(dep_url())
        time.sleep(1)

    def net_oldstyle(i):                      # altes Verhalten: bei jedem Neuaufbau ein neuer SSL-Kontext
        for c in list(_conns.values()):
            c.close()
        _conns.clear()
        globals()["_ssl_ctx"] = None
        http_json(dep_url())
        time.sleep(1)

    m = min(n, 40)
    try:
        phase("4 Abruf, Verbindung bleibt offen", net_keepalive, m, max(m // 4, 1))
        phase("5 Abruf, neu verbinden (gemeinsamer Kontext)", net_reconnect, m, max(m // 4, 1))
        phase("6 Abruf, neu verbinden + neuer Kontext (alt)", net_oldstyle, m, max(m // 4, 1))
    except Exception as e:
        print("Netzwerk-Teile uebersprungen:", e)
    print("Fertig. Das Programmteil mit dem groessten Zuwachs pro Runde ist der Verdaechtige.")


def touch_test():
    t = TouchButton(debug=True)
    if t.fd is None:
        sys.exit("Kein Touch-Geraet.")
    print("Tippe auf das Display (links / Mitte / rechts; Strg+C beendet).")
    while True:
        e = t.poll()
        if e:
            print("  Ereignis:", e)
        time.sleep(0.02)


def main():
    ap = argparse.ArgumentParser()
    ap.add_argument("--preview", help="PNG statt Framebuffer schreiben und beenden")
    ap.add_argument("--window", action="store_true", help="Fenster am PC (Maus = Touch)")
    ap.add_argument("--demo", nargs="?", const="alles", metavar="X",
                    help="Beispieldaten (2 Haltestellen + Wetter) statt echter Abrufe")
    ap.add_argument("--screen", type=int, default=0, help="mit --preview: Bildschirm (0 = erster)")
    ap.add_argument("--page", type=int, default=0, help="mit --preview: Abfahrten-Seite (0 = erste)")
    ap.add_argument("--gestures", default="", help="mit --preview: z.B. tap_right,tap_center (vor dem Rendern ausgefuehrt)")
    ap.add_argument("--status", action="store_true", help="mit --preview: Statusseite rendern")
    ap.add_argument("--at", metavar="JJJJ-MM-TT HH:MM", help="Uhrzeit vortaeuschen (Nachtmodus testen)")
    ap.add_argument("--ticker-time", type=float, default=0.0, help="mit --preview: Laufschrift-Zeitpunkt in s")
    ap.add_argument("--benchmark", action="store_true", help="Zeichen-/Umrechnungszeiten messen")
    ap.add_argument("--memtest", action="store_true", help="Speicherverbrauch pro Programmteil messen")
    ap.add_argument("--find-stop", metavar="NAME", help="EFA-Server testen, Haltestellen suchen und Kennung anzeigen")
    ap.add_argument("--dump", action="store_true", help="Rohdaten der ersten Abfahrt je Haltestelle ausgeben")
    ap.add_argument("--touch-test", action="store_true", help="Touch-Rohwerte und Gesten ausgeben (am Pi)")
    a = ap.parse_args()
    if a.find_stop:
        return find_stop_cli(a.find_stop)
    if a.dump:
        return dump_cli()
    if a.touch_test:
        return touch_test()
    if a.benchmark:
        return benchmark()
    if a.memtest:
        return memtest()
    desktop = bool(a.preview or a.window)
    size = (320, 240) if desktop else fb_size()
    fake_dt = datetime.strptime(a.at, "%Y-%m-%d %H:%M") if a.at else None
    app = App(size, demo=bool(a.demo), fixed_time=a.ticker_time if a.preview else None, sync=bool(a.preview),
              fake_dt=fake_dt)
    if a.window:
        return run_window(app)
    if a.preview:
        now = time.time()
        app.refresh(now)
        app.screen = a.screen % max(app.n_screens, 1)
        app.page = a.page
        app.keep_page = True
        for g in [x.strip() for x in a.gestures.split(",") if x.strip()]:
            app.handle(g, now)
        if a.status:
            app.handle("long", now)
        for fr in app.step(now):
            if fr[0] == "full":
                fr[1].save(a.preview)
        if app.dark(now):
            print("Nachtmodus: Display ist dunkel (Bild ist schwarz).")
        return
    fbdev = Framebuffer(FRAMEBUFFER, size)
    app.raw_strips = True
    backlight = Backlight()
    backlight.set(True)
    inputs = [Button(BUTTON_GPIO)] + ([TouchButton()] if USE_TOUCH else [])
    try:
        while True:
            now = time.time()
            app.handle(next((e for e in [i.poll() for i in inputs] if e), None), now)
            for fr in app.step(now):
                if fr[0] == "full":
                    fbdev.full(fr[1])
                elif fr[0] == "strip_raw":
                    fbdev.strip_raw(fr[1], fr[2])
                elif fr[0] == "backlight":
                    backlight.set(fr[1])
                else:
                    fbdev.strip(fr[1], fr[2])
            time.sleep(0.03 if app.scrolling else (0.2 if app.was_dark else 0.05))
    finally:
        backlight.set(True)


if __name__ == "__main__":
    main()