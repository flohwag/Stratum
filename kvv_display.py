"""KVV-Abfahrtsdisplay fuer Raspberry Pi + Watterott RPi-Display (320x240, fbtft) & Webserver.

Portierung der Idee von Fluddel94/MVG_Abfahrtsdisplay_E290 (ESP32/E-Ink) nach Python
Angepasst fuer den Karlsruher Verkehrsverbund (KVV / EFA-API) und Open-Meteo (Wetter).

Abhaengigkeit: python3-pil, fonts-dejavu-core   (sudo apt install python3-pil fonts-dejavu-core)

Bildschirme (links/rechts antippen):  Haltestelle 1 -> [Haltestelle 2] -> Wetter -> (von vorn)
Bedienung am Touchscreen (oder Maus im Fenster / Browser / Pfeiltasten):
  links / rechts antippen   -> vorheriger/naechster Bildschirm (nach 2 min zurueck auf den ersten)
  Mitte antippen            -> Abfahrten Seite 2 <-> Seite 1
  2 s halten                -> Statusseite fuer 60 s, erneut halten = zurueck
Optionaler Taster an GPIO22 (BUTTON_GPIO): kurz = Seite wechseln, lang = Status.
Nachtmodus: 22:00-06:00 (Sa/So morgens bis 08:30) ist das Display dunkel; Antippen macht es
  fuer WAKE_SECONDS wieder hell (die Beruehrung zaehlt dabei nur als "aufwecken").
Netzfehler: Bei kurzen Aussetzern bleiben die letzten Abfahrten stehen (Uhr wird orange); eine
  Fehlerseite erscheint erst, wenn die Daten aelter als STALE_SECONDS sind.

Aufruf:
  python3 kvv_display.py                         # Dauerbetrieb, schreibt auf /dev/fb1
  python3 kvv_display.py --demo --window         # Fenster am PC, Maus = Touch (Beispieldaten)
  python3 kvv_display.py --demo --web            # Webserver auf Port 8080 (480x320 Pixel)
  python3 kvv_display.py --web --port 8080       # Live-Daten im Webbrowser
  python3 kvv_display.py --demo --preview a.png  # nur PNG erzeugen
      [--screen N] [--page N] [--gestures tap_right,tap_center,...] [--ticker-time S]
      [--at "2026-12-05 07:00"]   # Uhrzeit vortaeuschen (Nachtmodus testen)
  python3 kvv_display.py --touch-test            # am Pi: Touch-Rohwerte und erkannte Gesten ausgeben
  python3 kvv_display.py --benchmark             # Zeichen-/Umrechnungszeiten messen (am Pi ausfuehren)
  python3 kvv_display.py --memtest               # Speicherverbrauch pro Programmteil messen
"""
import argparse, gc, glob, gzip, http.client, io, json, math, os, queue, re, socket, ssl, struct, sys, threading, time, urllib.parse
from array import array
from datetime import datetime, timedelta
from functools import lru_cache
from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer
from urllib.parse import parse_qs, urljoin, urlparse, urlsplit
from PIL import Image, ImageChops, ImageDraw, ImageFont

# ---------------- Einstellungen ----------------
STATIONS = [   # erste Haltestelle = Startbildschirm
    {"name": "Karl-Weysser-Straße", "id": "7000019"},
    {"name": "Erich-Heckel-Straße", "id": "7004607"},
]
ROWS = 7                                  # Anzahl angezeigter Abfahrten
UPDATE_SECONDS = 60
STALE_SECONDS = 300                       # aelter als das: bei Abruffehlern Fehlerseite statt alter Daten
SHOW_WEATHER = True                       # Wetterseite
WEATHER = {"name": "Karlsruhe", "lat": 49.0069, "lon": 8.4037}
WEATHER_INTERVAL = 900                    # Sekunden zwischen Wetter-Abrufen
SCREEN_TIMEOUT = 120                      # Sekunden, dann zurueck auf Bildschirm 1 (0 = nie)
PAGE_TIMEOUT = 30                         # Sekunden bis zurueck auf Seite 1 der Abfahrten
STATUS_TIMEOUT = 60
LONG_PRESS = 2.0
SWIPE_MIN = 0.20                          # Mindest-Wischweg (Anteil der Bildschirmbreite/-hoehe)
BUTTON_GPIO = 22                          # SW1 auf dem RPi-Display v10 (BCM-Nummer); None = aus
USE_TOUCH = True                          # Touchscreen (ADS7846) als Eingabe nutzen
TOUCH_MAX = 4095                          # Wertebereich des ADS7846 (12 Bit)
TOUCH_X_MIN, TOUCH_X_MAX = 300, 3800      # Rohwerte-Kalibrierung X (mit --touch-test pruefen/anpassen)
TOUCH_Y_MIN, TOUCH_Y_MAX = 300, 3800      # Rohwerte-Kalibrierung Y (mit --touch-test pruefen/anpassen)
TOUCH_SWAP_XY, TOUCH_INVERT_X, TOUCH_INVERT_Y = False, False, False   # falls Touchrichtung nicht stimmt
FRAMEBUFFER = "/dev/fb1"                  # Watterott-Display (fb0 = HDMI)

NIGHT_MODE = True                         # Display nachts dunkel (Hintergrundbeleuchtung aus)
NIGHT_START = (22, 0)                     # ab dieser Uhrzeit dunkel
NIGHT_END_WEEKDAY = (6, 0)                # Morgen von Mo-Fr: ab hier wieder hell
NIGHT_END_WEEKEND = (8, 30)               # Morgen von Sa/So: ab hier wieder hell
WAKE_SECONDS = 30                         # Antippen in der Nacht: so lange hell, dann wieder dunkel
NIGHT_UPDATE_SECONDS = 300                # nachts seltener abrufen (spart Strom/Last)
BACKLIGHT_MODE = "gpio"                   # "gpio" (GPIO18) | "sysfs" | "auto" (erst sysfs, dann gpio) | "off" (nur schwarz malen)
BACKLIGHT_SYSFS = "/sys/class/backlight"  # fuer "sysfs"/"auto"
BACKLIGHT_GPIO = 18                       # fuer "gpio"/"auto" (RPi-Display: high = an)

SHOW_TICKER = True                        # Stoerungsleiste ein/aus
TICKER_SPEED = 45                         # Laufschrift in Pixel pro Sekunde
TICKER_HEIGHT = 22
TICKER_GAP = 70                           # Luecke zwischen Textende und Wiederholung
TICKER_MAX_CHARS = 1500

FONT_REG = ("/usr/share/fonts/truetype/dejavu/DejaVuSans.ttf", "DejaVuSans.ttf",
            "C:/Windows/Fonts/segoeui.ttf", "arial.ttf",
            "/System/Library/Fonts/Supplemental/Arial.ttf", "Helvetica.ttc")
FONT_BOLD = ("/usr/share/fonts/truetype/dejavu/DejaVuSans-Bold.ttf", "DejaVuSans-Bold.ttf",
             "C:/Windows/Fonts/segoeuib.ttf", "arialbd.ttf",
             "/System/Library/Fonts/Supplemental/Arial Bold.ttf", "Helvetica.ttc")

# KVV EFA Departure Monitor API
KVV_EFA_API = "https://projekte.kvv-efa.de/sl3-alone/XML_DM_REQUEST"
WEATHER_API = ("https://api.open-meteo.com/v1/forecast?latitude=%s&longitude=%s"
               "&current=temperature_2m,apparent_temperature,is_day,weather_code,wind_speed_10m"
               "&daily=weather_code,temperature_2m_max,temperature_2m_min,precipitation_probability_max"
               "&timezone=auto&forecast_days=4")

# ---- KVV Linienfarben (Hex, angelehnt an den KVV-Liniennetzplan) ----
LINE_COLORS = {
    # Stadtbahnen (AVG / DB)
    "S1": "00A651", "S11": "00A651", "S12": "00A651",
    "S2": "7F3F98",
    "S3": "008FD5", "S31": "0072BC", "S32": "0072BC",
    "S4": "9E1F63", "S41": "9E1F63", "S42": "9E1F63",
    "S5": "F09590", "S51": "F09590", "S52": "F09590",
    "S6": "2E3192",
    "S7": "F7941D", "S71": "F7941D",
    "S8": "F7941D", "S81": "F7941D",
    # Strassenbahnen (VBK)
    "1": "ED1C24",
    "2": "0072BC",
    "3": "8B5E3C",
    "4": "F7941D",
    "5": "00AEEF",
    "6": "00A651",
    "7": "9E1F63",
    "8": "FBB040",
}
TYPE_COLORS = {
    "SBAHN": "00A651",
    "TRAM": "ED1C24",
    "BUS": "9E1F63",
    "REGIONAL_BUS": "9E1F63",
    "BAHN": "6E6E6E",
    "SEV": "E08A00",
}
BG, FG, DIM, RED, ORANGE = (0, 0, 0), (255, 255, 255), (150, 150, 150), (255, 70, 70), (255, 170, 0)
BLACK = (0, 0, 0)


def hex2rgb(h):
    return tuple(int(h[i:i + 2], 16) for i in (0, 2, 4))


def line_style(label, ttype, sev=False):
    """-> (liste_von_1_oder_2_farben, textfarbe)"""
    key = str(label).upper().replace(" ", "")
    c = LINE_COLORS.get(key)
    if c is None:
        c = "E08A00" if sev else TYPE_COLORS.get(ttype, "9E1F63")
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
    hdr = {"User-Agent": "Mozilla/5.0 (private KVV departure display)", "Accept": "application/json",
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
    try:
        return json.loads(body.decode("utf-8"))
    except UnicodeDecodeError:                   # KVV liefert teils Latin-1
        return json.loads(body.decode("latin-1"))


def _efa_dt_to_ms(dt_obj):
    if not isinstance(dt_obj, dict):
        return None
    try:
        y = int(dt_obj["year"])
        m = int(dt_obj["month"])
        d = int(dt_obj["day"])
        hr = int(dt_obj.get("hour", 0))
        mn = int(dt_obj.get("minute", 0))
        return int(datetime(y, m, d, hr, mn).timestamp() * 1000)
    except (KeyError, ValueError, TypeError):
        return None


def _map_efa_mot(mot_code, number):
    code = str(mot_code or "")
    num = str(number or "").upper()
    if num.startswith("SEV"):
        return "SEV"
    if code in ("1", "2") or num.startswith("S"):
        return "SBAHN"
    if code in ("3", "4"):
        return "TRAM"
    if code in ("5", "6", "7", "10"):
        return "BUS"
    if code == "0":
        return "BAHN"
    return "BUS"


def _iter_kvv_infos(container):
    if isinstance(container, dict):
        for v in container.values():
            if isinstance(v, dict):
                yield v
            elif isinstance(v, list):
                for item in v:
                    if isinstance(item, dict):
                        yield item
    elif isinstance(container, list):
        for item in container:
            if isinstance(item, dict):
                yield from _iter_kvv_infos(item)


def _extract_kvv_messages(item):
    msgs = []
    seen = set()
    for key in ("lineInfos", "stopInfos"):
        for info in _iter_kvv_infos(item.get(key)):
            it = info.get("infoText") if isinstance(info.get("infoText"), dict) else {}
            raw = (
                it.get("wmlText")
                or it.get("htmlText")
                or it.get("subtitle")
                or info.get("infoLinkText")
            )
            txt = clean(raw) if raw else ""
            if txt and txt not in seen:
                seen.add(txt)
                msgs.append({"type": "INCIDENT", "text": txt})
    return msgs


def fetch(station):
    """Ruft Abfahrten ueber die KVV EFA-API ab und normalisiert das Format."""
    params = urllib.parse.urlencode({
        "outputFormat": "JSON",
        "language": "de",
        "stateless": "1",
        "type_dm": "any",
        "name_dm": station["id"],
        "mode": "direct",
        "useRealtime": "1",
        "limit": str(ROWS * 3),
        "depType": "stopEvents",
        "includeCompleteStopSeq": "0",
    })
    data = http_json(f"{KVV_EFA_API}?{params}")
    raw_deps = data.get("departureList") or []
    if isinstance(raw_deps, dict):
        raw_deps = [raw_deps]

    result = []
    for item in raw_deps:
        sl = item.get("servingLine") or {}
        label = str(sl.get("number") or sl.get("symbol") or "?").strip()
        dest = str(sl.get("direction") or "").strip()
        ttype = _map_efa_mot(sl.get("motType"), label)

        planned_ms = _efa_dt_to_ms(item.get("dateTime"))
        if planned_ms is None:
            continue

        real_ms = _efa_dt_to_ms(item.get("realDateTime"))
        delay = 0
        if sl.get("delay") is not None:
            try:
                delay = int(sl["delay"])
            except ValueError:
                delay = 0
        elif real_ms is not None:
            delay = round((real_ms - planned_ms) / 60000)

        cancelled = str(item.get("realtimeStatus", "")).upper() in ("CANCELLED", "TRIP_CANCELLED")
        msgs = _extract_kvv_messages(item)

        result.append({
            "plannedDepartureTime": planned_ms,
            "delayInMinutes": delay,
            "label": label,
            "destination": dest,
            "transportType": ttype,
            "cancelled": cancelled,
            "sev": ttype == "SEV",
            "messages": msgs,
        })
    return result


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


# ---------------- Beispieldaten (KVV) ----------------
def demo_kronenplatz():
    """Simulierte Abfahrten am Kronenplatz (U) in Karlsruhe."""
    now = int(time.time() * 1000)
    m_s = [{"type": "INCIDENT", "text": "Bauarbeiten zwischen Marktplatz und Europaplatz: Linien umgeleitet"}]
    mk = lambda m, label, dest, t, d=0, c=False, msgs=(): dict(
        plannedDepartureTime=now + m * 60000, delayInMinutes=d, label=label,
        destination=dest, transportType=t, cancelled=c, messages=list(msgs))
    return [
        mk(1, "S4", "Bretten - Heilbronn", "SBAHN", 2, msgs=m_s),
        mk(2, "2", "Wolfartsweier", "TRAM", 0),
        mk(3, "S1", "Hochstetten", "SBAHN", 1),
        mk(4, "4", "Waldstadt", "TRAM", 0),
        mk(5, "S5", "Wörth Badepark", "SBAHN", 3, msgs=m_s),
        mk(6, "3", "Heide", "TRAM", 0, True),
        mk(8, "S7", "Baden-Baden - Achern", "SBAHN", 0),
        mk(9, "1", "Durlach Turmberg", "TRAM", 1),
        mk(11, "S11", "Ittersbach Rathaus", "SBAHN", 0),
        mk(12, "S2", "Spöck Richard-Hecht-Schule", "SBAHN", 2),
        mk(14, "5", "Rheinhafen", "TRAM", 0),
    ]


def demo_berghausen():
    """Simulierte Abfahrten an der Haltestelle Berghausen Pfinzbrücke."""
    now = int(time.time() * 1000)
    mk = lambda m, label, dest, t, d=0, c=False, msgs=(): dict(
        plannedDepartureTime=now + m * 60000, delayInMinutes=d, label=label,
        destination=dest, transportType=t, cancelled=c, messages=list(msgs))
    return [
        mk(2, "S5", "Karlsruhe Marktplatz - Wörth", "SBAHN", 1),
        mk(5, "S4", "Albtalbahnhof", "SBAHN", 0),
        mk(8, "S5", "Pforzheim Hbf", "SBAHN", 3),
        mk(11, "21", "Durlach Turmberg", "BUS", 0),
        mk(14, "S4", "Bretten - Heilbronn", "SBAHN", 0),
        mk(17, "S51", "Germersheim", "SBAHN", 2),
        mk(20, "23", "Wöschbach", "BUS", 0),
        mk(22, "S5", "Karlsruhe Entenfang", "SBAHN", 0),
    ]


def demo_weather():
    t = datetime.now().date()
    codes = [(1, 12, 4, 10), (2, 11, 3, 20), (61, 9, 5, 75), (3, 10, 3, 30)]
    return dict(temp=11.6, feels=9.8, code=1, is_day=1, wind=12.0,
                days=[dict(date=(t + timedelta(days=i)).isoformat(), code=c, tmax=mx, tmin=mn, pop=p)
                      for i, (c, mx, mn, p) in enumerate(codes)])


DEMO_STATIONS = [
    {"name": "Kronenplatz (U)", "id": "de:08212:90", "demo": demo_kronenplatz},
    {"name": "Berghausen Pfinzbrücke", "id": "de:08215:301", "demo": demo_berghausen},
]


def fit(draw, text, font, width):
    while text and draw.textlength(text, font=font) > width:
        text = text[:-1]
    return text


# ---------------- Stoerungsleiste ----------------
def msg_text(m):
    if isinstance(m, str):
        return m
    if isinstance(m, dict):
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
    w = size[0]
    fb, fs = load_font(FONT_BOLD, 15), load_font(FONT_REG, 11)
    d.rectangle([0, 0, w, 27], fill=(30, 30, 30))
    d.text((6, 4), fit(d, title, fb, (w - 135 if dots else w - 110) - 6), font=fb, fill=FG)
    if dots and dots[0] > 1:
        n, cur = dots
        for i in range(n):
            x = w - 72 - (n - 1 - i) * 12
            d.ellipse([x - 3, 11, x + 3, 17], fill=FG if i == cur else (90, 90, 90))
    if page:
        d.text((w - 102 if (dots and dots[0] > 1) else w - 62, 8), "S.%d" % (page + 1), font=fs, fill=DIM, anchor="ra")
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
    header(d, size, "Status (KVV)")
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
                         for s in src if s.get("id")]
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
                img = render_status(self.size, self.info, [s["id"] for s in self.stations])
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
    root.title("KVV-Display (Maus: links/Mitte/rechts tippen, halten = Status; Pfeiltasten)")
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


# ---------------- Webserver ----------------
def run_web(app, port=8080, scale=1):
    lock = threading.Lock()
    state = {"base": None, "version": -1}

    def bg_loop():
        while True:
            now = time.time()
            with lock:
                changed = False
                for fr in app.step(now):
                    if fr[0] == "full":
                        state["base"] = fr[1].copy()
                        changed = True
                    elif fr[0] == "backlight":
                        continue
                    elif state["base"] is not None:
                        state["base"].paste(fr[1], (0, fr[2]))
                        changed = True
                if changed:
                    state["version"] += 1
                sleeping = app.scrolling
            time.sleep(0.03 if sleeping else 0.05)

    threading.Thread(target=bg_loop, daemon=True).start()

    html_page = f"""<!doctype html>
<html lang="de">
<head>
  <meta charset="utf-8">
  <meta name="viewport" content="width=device-width, initial-scale=1">
  <title>KVV-Display</title>
  <style>
    body {{
      margin: 0; background: #141414; color: #eee;
      font-family: system-ui, -apple-system, sans-serif;
      display: flex; flex-direction: column; align-items: center; justify-content: center;
      min-height: 100vh; gap: 14px;
    }}
    canvas, img.screen {{
      image-rendering: pixelated;
      border: 2px solid #333; border-radius: 6px;
      background: #000; touch-action: none; user-select: none; cursor: pointer;
    }}
    .controls {{ display: flex; flex-wrap: wrap; gap: 8px; justify-content: center; }}
    button {{
      background: #262626; color: #fff; border: 1px solid #444;
      padding: 7px 12px; border-radius: 5px; cursor: pointer; font-size: 13px;
    }}
    button:hover {{ background: #333; }}
  </style>
</head>
<body>
  <img id="disp" class="screen" src="/frame.png?t=0" alt="KVV Display">
  <div class="controls">
    <button onclick="sendEv('swipe_right')">← Zurück</button>
    <button onclick="sendEv('swipe_left')">Weiter →</button>
    <button onclick="sendEv('short')">Seite 1/2</button>
    <button onclick="sendEv('long')">Status</button>
  </div>
  <script>
    const img = document.getElementById('disp');
    let p0 = null, t0 = 0, longTimer = null, firedLong = false;

    function sendEv(ev) {{
      if (!ev) return;
      fetch('/ev?type=' + encodeURIComponent(ev), {{ method: 'POST' }}).then(refreshNow);
    }}
    function refreshNow() {{
      img.src = '/frame.png?t=' + Date.now();
    }}
    setInterval(refreshNow, 80);

    function pt(e) {{
      const r = img.getBoundingClientRect();
      return [(e.clientX - r.left) / r.width, (e.clientY - r.top) / r.height];
    }}
    img.addEventListener('pointerdown', e => {{
      e.preventDefault();
      p0 = pt(e); t0 = performance.now(); firedLong = false;
      clearTimeout(longTimer);
      longTimer = setTimeout(() => {{ firedLong = true; sendEv('long'); }}, 2000);
    }});
    img.addEventListener('pointerup', e => {{
      clearTimeout(longTimer);
      if (!p0 || firedLong) {{ p0 = null; return; }}
      const p1 = pt(e), dt = (performance.now() - t0) / 1000;
      const dx = p1[0] - p0[0], dy = p1[1] - p0[1];
      p0 = null;
      if (Math.max(Math.abs(dx), Math.abs(dy)) >= 0.20) {{
        sendEv(Math.abs(dx) >= Math.abs(dy) ? (dx < 0 ? 'swipe_left' : 'swipe_right') : (dy < 0 ? 'swipe_up' : 'swipe_down'));
      }} else if (dt >= 0.05) {{
        sendEv('short');
      }}
    }});
    window.addEventListener('keydown', e => {{
      const map = {{ ArrowRight: 'swipe_left', ArrowLeft: 'swipe_right', ArrowUp: 'swipe_up', ArrowDown: 'swipe_down', ' ': 'short', s: 'long' }};
      if (map[e.key]) {{ e.preventDefault(); sendEv(map[e.key]); }}
    }});
  </script>
</body>
</html>
""".encode("utf-8")

    class Handler(BaseHTTPRequestHandler):
        def log_message(self, fmt, *args):
            pass

        def do_GET(self):
            parsed = urlparse(self.path)
            if parsed.path == "/frame.png":
                with lock:
                    base = state["base"].copy() if state["base"] is not None else None
                if base is None:
                    base = Image.new("RGB", app.size, BG)
                w, h = base.size
                scaled = base.resize((w * scale, h * scale), Image.NEAREST)
                buf = io.BytesIO()
                scaled.save(buf, format="PNG")
                raw = buf.getvalue()
                self.send_response(200)
                self.send_header("Content-Type", "image/png")
                self.send_header("Cache-Control", "no-store")
                self.send_header("Content-Length", str(len(raw)))
                self.end_headers()
                self.wfile.write(raw)
            else:
                self.send_response(200)
                self.send_header("Content-Type", "text/html; charset=utf-8")
                self.send_header("Content-Length", str(len(html_page)))
                self.end_headers()
                self.wfile.write(html_page)

        def do_POST(self):
            parsed = urlparse(self.path)
            if parsed.path == "/ev":
                ev = (parse_qs(parsed.query).get("type") or [None])[0]
                with lock:
                    app.handle(ev, time.time())
                    state["version"] += 1
                self.send_response(204)
                self.end_headers()
            else:
                self.send_response(404)
                self.end_headers()

    srv = ThreadingHTTPServer(("0.0.0.0", port), Handler)
    print(f"Webserver laeuft auf http://0.0.0.0:{port} ({app.size[0]*scale}x{app.size[1]*scale} px)")
    try:
        srv.serve_forever()
    except KeyboardInterrupt:
        pass
    finally:
        srv.server_close()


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
        return KVV_EFA_API + "?" + urllib.parse.urlencode({
            "outputFormat": "JSON", "language": "de", "stateless": "1", "type_dm": "any",
            "name_dm": STATIONS[0]["id"], "mode": "direct", "useRealtime": "1", "limit": str(ROWS * 3),
            "depType": "stopEvents", "includeCompleteStopSeq": "0"})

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
                    help="Beispieldaten statt echter KVV-Abrufe")
    ap.add_argument("--screen", type=int, default=0, help="mit --preview: Bildschirm (0 = erster)")
    ap.add_argument("--page", type=int, default=0, help="mit --preview: Abfahrten-Seite (0 = erste)")
    ap.add_argument("--gestures", default="", help="mit --preview: z.B. tap_right,tap_center")
    ap.add_argument("--status", action="store_true", help="mit --preview: Statusseite rendern")
    ap.add_argument("--at", metavar="JJJJ-MM-TT HH:MM", help="Uhrzeit vortaeuschen (Nachtmodus testen)")
    ap.add_argument("--ticker-time", type=float, default=0.0, help="mit --preview: Laufschrift-Zeitpunkt in s")
    ap.add_argument("--web", action="store_true", help="Webserver starten (480x320 Pixel)")
    ap.add_argument("--port", type=int, default=8080, help="Port fuer --web (Standard: 8080)")
    ap.add_argument("--benchmark", action="store_true", help="Zeichen-/Umrechnungszeiten messen")
    ap.add_argument("--memtest", action="store_true", help="Speicherverbrauch pro Programmteil messen")
    ap.add_argument("--touch-test", action="store_true", help="Touch-Rohwerte und Gesten ausgeben (am Pi)")
    a = ap.parse_args()
    if a.touch_test:
        return touch_test()
    if a.benchmark:
        return benchmark()
    if a.memtest:
        return memtest()
    desktop = bool(a.preview or a.window or a.web)
    if a.web:
        size = (480, 320)
        globals()["NIGHT_MODE"] = False          # im Browser gibt es keine Hintergrundbeleuchtung zu schalten
    else:
        size = (320, 240) if desktop else fb_size()
    fake_dt = datetime.strptime(a.at, "%Y-%m-%d %H:%M") if a.at else None
    app = App(size, demo=bool(a.demo), fixed_time=a.ticker_time if a.preview else None, sync=bool(a.preview),
              fake_dt=fake_dt)
    if a.web:
        return run_web(app, port=a.port, scale=1)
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
