"""VAG-Freiburg-Abfahrtsdisplay fuer Raspberry Pi + Watterott RPi-Display (320x240, fbtft).

Portierung der Idee von Fluddel94/MVG_Abfahrtsdisplay_E290 (ESP32/E-Ink) nach Python
Angepasst fuer die VAG Freiburg (EFA-API) und Open-Meteo (Wetter).

Abhaengigkeit: python3-pil, fonts-dejavu-core   (sudo apt install python3-pil fonts-dejavu-core)

Bildschirme (nach links/rechts wischen):  Bertoldsbrunnen -> Wetter -> (von vorn)
Bedienung am Touchscreen (oder Maus im Fenster / Pfeiltasten):
  nach links/rechts wischen -> naechster/vorheriger Bildschirm (nach 2 min zurueck auf den ersten)
  nach oben/unten wischen   -> Abfahrten Seite 2 / Seite 1
  kurz antippen             -> Seite 2 <-> Seite 1 (wie Wischen nach oben/unten)
  2 s halten                -> Statusseite fuer 60 s, erneut halten = zurueck
Optionaler Taster an GPIO22 (BUTTON_GPIO): kurz = Seite wechseln, lang = Status.

Aufruf:
  python3 vag_display.py                         # Dauerbetrieb, schreibt auf /dev/fb1
  python3 vag_display.py --demo --window         # Fenster am PC, Maus = Touch (Beispieldaten)
  python3 vag_display.py --window                # Fenster am PC mit Live-Daten
  python3 vag_display.py --demo --preview a.png  # nur PNG erzeugen
"""
import argparse, json, math, os, re, struct, sys, time, urllib.parse, urllib.request
from array import array
from datetime import datetime, timedelta
from functools import lru_cache
from PIL import Image, ImageChops, ImageDraw, ImageFont

# ---------------- Einstellungen ----------------
STATIONS = [   # erste Haltestelle = Startbildschirm; weitere Haltestellen einfach ergaenzen
    {"name": "Bertoldsbrunnen", "id": "Freiburg, Bertoldsbrunnen"},
    {"name": "Laßbergstraße", "id": "6930300:$ZN"},
]
ROWS = 7                                  # Anzahl angezeigter Abfahrten
UPDATE_SECONDS = 60
SHOW_WEATHER = True                       # Wetterseite
WEATHER = {"name": "Freiburg", "lat": 47.9990, "lon": 7.8421}
WEATHER_INTERVAL = 900                    # Sekunden zwischen Wetter-Abrufen
SCREEN_TIMEOUT = 120                      # Sekunden, dann zurueck auf Bildschirm 1 (0 = nie)
PAGE_TIMEOUT = 30                         # Sekunden bis zurueck auf Seite 1 der Abfahrten
STATUS_TIMEOUT = 60
LONG_PRESS = 2.0
SWIPE_MIN = 0.20                          # Mindest-Wischweg (Anteil der Bildschirmbreite/-hoehe)
BUTTON_GPIO = 22                          # SW1 auf dem RPi-Display v10 (BCM-Nummer); None = aus
USE_TOUCH = True                          # Touchscreen (ADS7846) als Eingabe nutzen
TOUCH_MAX = 4095                          # Wertebereich des ADS7846 (12 Bit)
TOUCH_SWAP_XY, TOUCH_INVERT_X, TOUCH_INVERT_Y = False, False, False
FRAMEBUFFER = "/dev/fb1"                  # Watterott-Display (fb0 = HDMI)

SHOW_TICKER = True                        # Stoerungsleiste ein/aus
TICKER_SPEED = 45                         # Laufschrift in Pixel pro Sekunde
TICKER_HEIGHT = 22
TICKER_GAP = 70                           # Luecke zwischen Textende und Wiederholung
TICKER_MAX_CHARS = 700

FONT_REG = ("/usr/share/fonts/truetype/dejavu/DejaVuSans.ttf", "DejaVuSans.ttf",
            "C:/Windows/Fonts/segoeui.ttf", "arial.ttf",
            "/System/Library/Fonts/Supplemental/Arial.ttf", "Helvetica.ttc")
FONT_BOLD = ("/usr/share/fonts/truetype/dejavu/DejaVuSans-Bold.ttf", "DejaVuSans-Bold.ttf",
             "C:/Windows/Fonts/segoeuib.ttf", "arialbd.ttf",
             "/System/Library/Fonts/Supplemental/Arial Bold.ttf", "Helvetica.ttc")

# VAG Freiburg EFA Departure Monitor API
VAG_EFA_API = "https://projekte.kvv-efa.de/sl3-alone/XML_DM_REQUEST"
WEATHER_API = ("https://api.open-meteo.com/v1/forecast?latitude=%s&longitude=%s"
               "&current=temperature_2m,apparent_temperature,is_day,weather_code,wind_speed_10m"
               "&daily=weather_code,temperature_2m_max,temperature_2m_min,precipitation_probability_max"
               "&timezone=auto&forecast_days=4")

# ---- VAG Freiburg Linienfarben (Hex) ----
LINE_COLORS = {
    "1": "E30613",
    "2": "008D36",
    "3": "0066B3",
    "4": "F39200",
    "5": "8A2BE2",
    "7": "9E1F63",
    "S1": "00A651",
    "S10": "0072BC",
}
TYPE_COLORS = {
    "TRAM": "E30613",
    "SBAHN": "00A651",
    "BUS": "0066B3",
    "REGIONAL_BUS": "0066B3",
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
        c = "E08A00" if sev else TYPE_COLORS.get(ttype, "0066B3")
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


def http_json(url):
    req = urllib.request.Request(url, headers={"User-Agent": "Mozilla/5.0 (private VAG departure display)"})
    with urllib.request.urlopen(req, timeout=15) as r:
        raw = r.read()
        try:
            return json.loads(raw.decode("utf-8"))
        except UnicodeDecodeError:
            return json.loads(raw.decode("latin-1"))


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


def fetch(station):
    """Ruft Abfahrten ueber die VAG EFA-API ab und normalisiert das Format."""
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
    data = http_json(f"{VAG_EFA_API}?{params}")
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
        msgs = []
        for inf in (item.get("lineInfos") or []):
            if isinstance(inf, dict):
                txt = inf.get("infoText") or inf.get("subtitle") or inf.get("title")
                if txt:
                    msgs.append({"type": "INCIDENT", "text": str(txt)})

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
            d.ellipse([P(x - 0.045),P(y - 0.045), P(x + 0.045), P(y + 0.045)], fill=(255, 255, 255, 255))
    elif kind == "thunder":
        cloud(0.0, -0.08, 1.0, DARK)
        d.polygon([(P(0.54), P(0.58)), (P(0.38), P(0.80)), (P(0.50), P(0.80)), (P(0.44), P(0.96)),
                   (P(0.66), P(0.72)), (P(0.54), P(0.72))], fill=YEL)
    ic = ic.resize((s, s), Image.LANCZOS)
    img.paste(ic, (cx - s // 2, cy - s // 2), ic)


def render_weather(size, wx, err, dots):
    w, h = size
    img = Image.new("RGB", size, BG)
    d = ImageDraw.Draw(img)
    f, fb, fs = load_font(FONT_REG, 15), load_font(FONT_BOLD, 15), load_font(FONT_REG, 12)
    header(d, size, "Wetter " + WEATHER["name"], dots=dots)
    if wx is None:
        d.text((6, 44), "Keine Wetterdaten" if not err else "Fehler beim Abruf:", font=fb, fill=RED if err else DIM)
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


# ---------------- Beispieldaten (VAG Freiburg) ----------------
def demo_bertoldsbrunnen():
    """Simulierte Abfahrten am Bertoldsbrunnen in Freiburg."""
    now = int(time.time() * 1000)
    m_tram = [{"type": "INCIDENT", "text": "Linie 3: Gleisarbeiten Zähringen, Ersatzbusse im Einsatz"}]
    mk = lambda m, label, dest, t, d=0, c=False, msgs=(): dict(
        plannedDepartureTime=now + m * 60000, delayInMinutes=d, label=label,
        destination=dest, transportType=t, cancelled=c, messages=list(msgs))
    return [
        mk(1, "2", "Günterstal", "TRAM", 1),
        mk(2, "1", "Littenweiler", "TRAM", 0),
        mk(4, "4", "Messe", "TRAM", 2),
        mk(5, "3", "Vauban", "TRAM", 0, msgs=m_tram),
        mk(7, "5", "Hornusstraße", "TRAM", 0),
        mk(8, "2", "Hornusstraße", "TRAM", 1),
        mk(10, "1", "Landwasser", "TRAM", 0, True),
        mk(11, "4", "Zähringen", "TRAM", 0),
        mk(13, "27", "Wiehre / Kybfelsenstraße", "BUS", 2),
        mk(15, "3", "Haid", "TRAM", 0, msgs=m_tram),
    ]


def demo_weather():
    t = datetime.now().date()
    codes = [(1, 13, 5, 10), (2, 12, 4, 20), (61, 10, 5, 65), (0, 12, 3, 15)]
    return dict(temp=12.4, feels=10.9, code=1, is_day=1, wind=10.0,
                days=[dict(date=(t + timedelta(days=i)).isoformat(), code=c, tmax=mx, tmin=mn, pop=p)
                      for i, (c, mx, mn, p) in enumerate(codes)])


DEMO_STATIONS = [
    {"name": "Bertoldsbrunnen", "id": "Freiburg, Bertoldsbrunnen", "demo": demo_bertoldsbrunnen},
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

    @property
    def active(self):
        return self.wide is not None

    @property
    def scrolls(self):
        return self.active and self.cycle > 0

    def frame(self, t):
        img = Image.new("RGB", (self.w, self.h), ORANGE)
        avail = self.w - self.ICON_W - 4
        off = int(t * TICKER_SPEED) % self.cycle if self.cycle else 0
        img.paste(self.wide.crop((off, 0, off + avail, self.h)), (self.ICON_W, 0))
        d = ImageDraw.Draw(img)
        d.rectangle([0, 0, self.ICON_W - 2, self.h], fill=ORANGE)
        cy = self.h // 2
        d.polygon([(12, cy - 8), (3, cy + 7), (21, cy + 7)], fill=BLACK)
        d.text((12, cy + 2), "!", font=load_font(FONT_BOLD, 10), fill=ORANGE, anchor="mm")
        return img


# ---------------- Zeichnen ----------------
def header(d, size, title, page=0, dots=None):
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
    d.text((w - 6, 4), datetime.now().strftime("%H:%M"), font=fb, fill=FG, anchor="ra")


def draw_badge(img, x, y, w, h, label, ttype, sev, font):
    cols, tcol = line_style(label, ttype, sev)
    k = 3 if len(cols) > 1 else 1
    badge = Image.new("RGB", (w * k, h * k), cols[0])
    if len(cols) > 1:
        ImageDraw.Draw(badge).polygon([(0, h * k), (w * k, 0), (w * k, h * k)], fill=cols[1])
        badge = badge.resize((w, h), Image.LANCZOS)
    mask = Image.new("L", (w * 4, h * 4), 0)
    ImageDraw.Draw(mask).rounded_rectangle([0, 0, w * 4 - 1, h * 4 - 1], radius=20, fill=255)
    img.paste(badge, (x, y), mask.resize((w, h), Image.LANCZOS))
    ImageDraw.Draw(img).text((x + w // 2, y + h // 2), str(label), font=font, fill=tcol, anchor="mm")


def render(deps, size, error=None, page=0, ticker_strip=None, title="", dots=None):
    w, h = size
    img = Image.new("RGB", size, BG)
    d = ImageDraw.Draw(img)
    f = load_font(FONT_REG, 15)
    fb = load_font(FONT_BOLD, 15)
    header(d, size, title, page, dots)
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
        d.text((6, y0 + 20), "Keine (weiteren) Abfahrten", font=f, fill=DIM)
    return img


def render_status(size, info, station_ids):
    w, h = size
    img = Image.new("RGB", size, BG)
    d = ImageDraw.Draw(img)
    f = load_font(FONT_REG, 15)
    fb = load_font(FONT_BOLD, 15)
    header(d, size, "Status (VAG)")
    fmt = lambda t: t.strftime("%d.%m. %H:%M:%S") if t else "-"
    cutoff = datetime.now() - timedelta(hours=24)
    errs = [t for t, _ in info["errors"] if t > cutoff]
    lines = [("Start", fmt(info["start"])),
             ("Letzter Abruf", fmt(info["last_ok"])),
             ("Letztes Wetter", fmt(info["weather_ok"])),
             ("Fehler (24 h)", str(len(errs))),
             ("Stationen", ", ".join(station_ids))]
    for i, (k, v) in enumerate(lines):
        d.text((6, 36 + i * 24), k, font=f, fill=DIM)
        d.text((w - 6, 36 + i * 24), fit(d, v, fb, w - 130), font=fb,
               fill=RED if (k.startswith("Fehler") and errs) else FG, anchor="ra")
    if info["errors"]:
        d.text((6, 166), "Letzter Fehler:", font=f, fill=DIM)
        d.text((6, 188), fit(d, str(info["errors"][-1][1]), f, w - 12), font=f, fill=ORANGE)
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
        self.f, self.w = open(path, "r+b", buffering=0), size[0]

    def full(self, img):
        self.f.seek(0)
        self.f.write(to_rgb565(img))

    def strip(self, img, y):
        self.f.seek(y * self.w * 2)
        self.f.write(to_rgb565(img))


# ---------------- Eingabe ----------------
def classify(start, end, held):
    dx, dy = end[0] - start[0], end[1] - start[1]
    if max(abs(dx), abs(dy)) >= SWIPE_MIN:
        if abs(dx) >= abs(dy):
            return "swipe_left" if dx < 0 else "swipe_right"
        return "swipe_up" if dy < 0 else "swipe_down"
    if held >= LONG_PRESS:
        return "long"
    return "short" if held >= 0.05 else None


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

    def norm(self):
        x, y = self.cx / TOUCH_MAX, self.cy / TOUCH_MAX
        if TOUCH_SWAP_XY:
            x, y = y, x
        if TOUCH_INVERT_X:
            x = 1 - x
        if TOUCH_INVERT_Y:
            y = 1 - y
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
                        e = classify(start, end, held) if (start and end) else ("short" if held >= 0.05 else None)
                        ev = e or ev
        if self.down_at is not None and not self.fired and time.time() - self.down_at >= LONG_PRESS:
            moved = self.start is not None and None not in (self.cx, self.cy) and \
                max(abs(a - b) for a, b in zip(self.start, self.norm())) >= SWIPE_MIN
            if not moved:
                self.fired = True
                ev = "long"
        return ev


# ---------------- Anwendung ----------------
class App:
    def __init__(self, size, demo=False, fixed_time=None):
        self.size, self.demo, self.fixed_time = size, demo, fixed_time
        src = DEMO_STATIONS if demo else STATIONS
        self.stations = [dict(s, deps=[], err=None, last=0.0, ticker="") for s in src if s.get("id")]
        self.show_weather = SHOW_WEATHER
        self.weather, self.weather_err, self.weather_last = None, None, 0.0
        self.n_screens = len(self.stations) + (1 if self.show_weather else 0)
        self.screen = self.page = 0
        self.page_until = self.screen_until = self.status_until = 0.0
        self.info = {"start": datetime.now(), "last_ok": None, "weather_ok": None, "errors": []}
        self.ticker = Ticker(size[0])
        self.version, self.last_key, self.t0 = 0, None, time.time()
        self.keep_page = False

    def _error(self, e):
        self.info["errors"] = (self.info["errors"] + [(datetime.now(), e)])[-50:]

    def refresh(self, now):
        cur = self.screen if self.screen < len(self.stations) else None
        order = sorted(range(len(self.stations)), key=lambda i: i != cur)
        for i in order:
            st = self.stations[i]
            if now - st["last"] >= (10 if st["err"] else UPDATE_SECONDS) or st["last"] == 0.0:
                try:
                    st["deps"], st["err"] = (st["demo"]() if st.get("demo") else fetch(st)), None
                    self.info["last_ok"] = datetime.now()
                except Exception as e:
                    st["err"] = e
                    self._error(e)
                st["last"] = now
                st["ticker"] = ticker_text(st["deps"]) if (SHOW_TICKER and not st["err"]) else ""
                self.version += 1
        if self.show_weather and now - self.weather_last >= (60 if self.weather_err else WEATHER_INTERVAL):
            self.weather_last = now
            try:
                self.weather, self.weather_err = (demo_weather() if self.demo else fetch_weather()), None
                self.info["weather_ok"] = datetime.now()
            except Exception as e:
                self.weather_err = e
                self._error(e)
            self.version += 1

    def station(self):
        return self.stations[self.screen] if self.screen < len(self.stations) else None

    def handle(self, ev, now):
        if not ev:
            return
        self.last_key = None
        if ev == "long":
            self.status_until = 0.0 if self.status_until > now else now + STATUS_TIMEOUT
            return
        if self.status_until > now:
            self.status_until = 0.0
            return
        if ev in ("swipe_left", "swipe_right") and self.n_screens > 1:
            self.screen = (self.screen + (1 if ev == "swipe_left" else -1)) % self.n_screens
            self.page = 0
            self.screen_until = now + SCREEN_TIMEOUT if self.screen else 0.0
        elif ev in ("swipe_up", "swipe_down", "short") and self.station():
            self.page = 1 if (ev == "swipe_up" or (ev == "short" and not self.page)) else 0
            self.page_until = now + PAGE_TIMEOUT if self.page else 0.0
        if self.screen and SCREEN_TIMEOUT:
            self.screen_until = now + SCREEN_TIMEOUT

    def step(self, now):
        self.refresh(now)
        if not self.keep_page:
            if self.page and now > self.page_until:
                self.page, self.last_key = 0, None
            if self.screen and SCREEN_TIMEOUT and now > self.screen_until:
                self.screen, self.page, self.last_key = 0, 0, None
        st = self.station()
        self.ticker.set_text(st["ticker"] if st else "")
        show_status = self.status_until > now
        use_ticker = self.ticker.active and not show_status and st is not None and not st["err"]
        tt = self.fixed_time if self.fixed_time is not None else now - self.t0
        key = (show_status, self.screen, self.page, datetime.now().strftime("%H:%M"), self.version, use_ticker)
        dots = (self.n_screens, self.screen)
        if key != self.last_key:
            self.last_key = key
            if show_status:
                img = render_status(self.size, self.info, [s["id"] for s in self.stations])
            elif st:
                img = render(st["deps"], self.size, st["err"], self.page,
                             self.ticker.frame(tt) if use_ticker else None, st["name"], dots)
            else:
                img = render_weather(self.size, self.weather, self.weather_err, dots)
            return [("full", img)]
        if use_ticker and self.ticker.scrolls:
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
    root.title("VAG-Display (Maus: ziehen = wischen, halten = Status; Pfeiltasten)")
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
            app.handle(classify(p["p0"], pos(e), time.time() - p["t"]), time.time())

    keymap = {"Right": "swipe_left", "Left": "swipe_right", "Up": "swipe_up", "Down": "swipe_down",
              "space": "short", "s": "long"}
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
            elif state["base"] is not None:
                state["base"].paste(fr[1], (0, fr[2]))
            changed = True
        if changed and state["base"] is not None:
            show()
        root.after(30, tick)

    tick()
    root.mainloop()


def main():
    ap = argparse.ArgumentParser()
    ap.add_argument("--preview", help="PNG statt Framebuffer schreiben und beenden")
    ap.add_argument("--window", action="store_true", help="Fenster am PC (Maus = Touch)")
    ap.add_argument("--demo", nargs="?", const="alles", metavar="X",
                    help="Beispieldaten statt echter VAG-Abrufe")
    ap.add_argument("--screen", type=int, default=0, help="mit --preview: Bildschirm (0 = erster)")
    ap.add_argument("--page", type=int, default=0, help="mit --preview: Abfahrten-Seite (0 = erste)")
    ap.add_argument("--gestures", default="", help="mit --preview: z.B. swipe_left,swipe_up")
    ap.add_argument("--status", action="store_true", help="mit --preview: Statusseite rendern")
    ap.add_argument("--ticker-time", type=float, default=0.0, help="mit --preview: Laufschrift-Zeitpunkt in s")
    a = ap.parse_args()
    desktop = bool(a.preview or a.window)
    size = (320, 240) if desktop else fb_size()
    app = App(size, demo=bool(a.demo), fixed_time=a.ticker_time if a.preview else None)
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
        return
    fbdev = Framebuffer(FRAMEBUFFER, size)
    inputs = [Button(BUTTON_GPIO)] + ([TouchButton()] if USE_TOUCH else [])
    while True:
        now = time.time()
        app.handle(next((e for e in [i.poll() for i in inputs] if e), None), now)
        for fr in app.step(now):
            fbdev.full(fr[1]) if fr[0] == "full" else fbdev.strip(fr[1], fr[2])
        time.sleep(0.03 if app.scrolling else 0.05)


if __name__ == "__main__":
    main()
