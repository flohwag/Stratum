## Abfahrtsmonitor (Raspberry Pi 1 + 2,8" SPI TFT)

Ein ressourcenschonender Echtzeit-Abfahrtsmonitor für den Münchner Nahverkehr (MVG), den Karlsruher Verkehrsverbund (KVV) oder den RVF (Regio Verkehr Freiburg) entwickelt für einen **Raspberry Pi 1** mit einem **320 × 240 SPI-TFT-Touchscreen** (z. B. Watterott RPi-Display mit `fb_ili9341` und `ads7846`).

## Features

- **Echtzeit-Abfahrten & Linien-Badges:** Übersichtliche Darstellung von Linien, Zielen und Abfahrtszeiten inklusive gecachter Linien-Badges.
- **Wetter & Störungsticker:** Anzeige aktueller Wetterdaten sowie ein flüssig laufender Störungsticker unterhalb der Kopfzeile.
- **Touch-Navigation (Zonen & Long-Press):**
  - **Links (`x < 22 %`):** Zurück / vorherige Ansicht
  - **Mitte (`22 % – 78 %`):** Ansicht bzw. Haltestelle wechseln
  - **Rechts (`x > 78 %`):** Weiter / nächste Seite
  - **Langes Drücken:** System- und Statusansicht öffnen
- **Nachtmodus mit Backlight-Steuerung:** Schaltet das Display nachts dunkel, reduziert das Abrufintervall und deaktiviert die Hintergrundbeleuchtung über GPIO 18. Bei Berührung wacht das Display für eine konfigurierbare Zeit wieder auf.
- **Optimiert für den Pi 1:**
  - Lookup-Tabellen für schnelle 16-Bit-RGB565-Konvertierung
  - Differenzielle Vollbild-Updates über `ImageChops.difference()` direkt nach `/dev/fb1`
  - Vorgerenderte RGB565-Streifen (`strip_raw`) für ruckelfreie Ticker-Updates ohne Neuzeichnen des gesamten Bildschirms

## Hardware-Setup

- **SBC:** Raspberry Pi 1 (Model B / B+)
- **Display:** 2,8" SPI TFT (320 × 240 Pixel, `fb_ili9341`)
- **Touchscreen:** Resistiv (`ads7846` über `/dev/input/event*`)
- **Backlight:** Direkte Steuerung über **GPIO 18** (`BACKLIGHT_GPIO = 18`)

## Installation

1. **Repository klonen:**
   ```bash
   git clone git@github.com:<DEIN-USERNAME>/Abfahrtsmonitor.git
   cd Abfahrtsmonitor

2. **Abhängigkeiten installieren:**
  python3 -m venv .venv
  source .venv/bin/activate
  pip install pillow requests RPi.GPIO evdev
  (Je nach Setup können python3-pil, python3-rpi.gpio und python3-evdev auch direkt über apt installiert werden.)

**Konfiguration**
Passe die Konstanten im oberen Bereich von mvg_display_V2_2.py (bzw. deiner Konfigurationssektion) an dein Setup an:

**Haltestellen & Filter:** 
Gewünschte Haltestelle, Verkehrsmittel und Linien eintragen.
**Framebuffer & Touch:**
FB_DEVICE = "/dev/fb1"
TOUCH_SWAP_XY = True, TOUCH_INVERT_Y = True sowie Kalibrierungsgrenzen (300 bis 3800)
**Backlight & Nachtmodus:**
BACKLIGHT_SYSFS = "" (erzwingt direkte GPIO-Steuerung, falls fb_ili9341/brightness die LEDs nicht schaltet)
BACKLIGHT_GPIO = 18
WAKE_SECONDS und NIGHT_UPDATE_SECONDS nach Bedarf anpassen

**Verwendung:**
**Manueller Start im Terminal:**
python3 mvg_display_V2_2.py
**Nachtmodus zu einer bestimmten Uhrzeit testen:**
python3 mvg_display.py --at "2026-12-04 23:00"

**Projektstruktur**
Abfahrtsmonitor/
├── kvv_display.py        # Abfahrtsmonitor für den KVV
├── mvg_display.py        # Abfahrtsmonitor für die MVG (Pi 1 + SPI TFT)
├── vag_display.py        # Abfahrtsmonitor für die VAG
└── README.md             # Projektdokumentation

**Verwendung:**
**Manueller Start im Terminal:**
python3 mvg_display_V2_2.py
**Nachtmodus zu einer bestimmten Uhrzeit testen:**
python3 mvg_display.py --at "2026-12-04 23:00"

**Projektstruktur**
Abfahrtsmonitor/
├── kvv_display.py        # Abfahrtsmonitor für den KVV
├── mvg_display.py        # Abfahrtsmonitor für die MVG (Pi 1 + SPI TFT)
├── vag_display.py        # Abfahrtsmonitor für die VAG
└── README.md             # Projektdokumentation