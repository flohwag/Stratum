# Abfahrtsmonitor (KVV, MVG & VAG)

Ein ressourcenschonender Echtzeit-Abfahrtsmonitor für den öffentlichen Nahverkehr (**KVV**, **MVG** , **VAG Freiburg**, sowie **VGN Nürnberg**), basierend auf der Idee von Fluddel94/MVG_Abfahrtsdisplay_E290 (ESP32/E-Ink), portiert auf Python & entwickelt für den **Raspberry Pi 1** mit einem **320 × 240 SPI-TFT-Touchscreen** (`fb_ili9341` und `ads7846`).

## Features

- **Multi-Verbund-Skripte:** Eigene Skripte für KVV (`kvv_display.py`), MVG (`mvg_display.py`) VAG Freiburg (`vag_display.py`), sowie VGN (Nürnberg).
- **Echtzeit-Abfahrten & Linien-Badges:** Übersichtliche Darstellung von Linien, Zielen und Abfahrtszeiten inklusive gecachter Badges und Wettersymbole.
- **Störungsticker & Teil-Updates:** Vorgerenderte RGB565-Streifen (`strip_raw`) aktualisieren nur den Ticker-Bereich unter der Kopfzeile, während Vollbilder über `ImageChops.difference()` auf den geänderten Bereich begrenzt werden.
- **Touch-Navigation (Zonen & Long-Press):**
  - **Links (`x < 22 %`):** Zurück / vorherige Ansicht
  - **Mitte (`22 % – 78 %`):** Ansicht bzw. Haltestelle wechseln
  - **Rechts (`x > 78 %`):** Weiter / nächste Seite
  - **Langes Drücken:** System- und Statusansicht öffnen
- **Nachtmodus mit Backlight-Steuerung:** Schaltet das Display nachts dunkel, senkt das Abrufintervall und steuert die Hintergrundbeleuchtung über GPIO 18. Bei Berührung wacht das Display für `WAKE_SECONDS` wieder auf.

## Hardware-Setup

- **SBC:** Raspberry Pi 1 (Model B / B+)
- **Display:** SPI TFT (320 × 240 Pixel, `fb_ili9341` auf `/dev/fb1`)
- **Touchscreen:** Resistiv (`ads7846` über `/dev/input/event*`)
- **Backlight:** Direkte Steuerung über **GPIO 18** (`BACKLIGHT_GPIO = 18`, mit `BACKLIGHT_SYSFS = ""`, falls `fb_ili9341/brightness` die LEDs nicht schaltet)

## Installation

1. **Repository klonen:**

   ```bash
   git clone git@github.com:<DEIN-USERNAME>/Abfahrtsmonitor.git
   cd Abfahrtsmonitor
   ```

2. **Abhängigkeiten installieren:**

   ```bash
   python3 -m venv .venv
   source .venv/bin/activate
   pip install pillow requests RPi.GPIO evdev
   ```

   *(Alternativ lassen sich `python3-pil`, `python3-rpi.gpio` und `python3-evdev` je nach System auch direkt über `apt` installieren.)*

## Konfiguration

Passe die Konstanten im oberen Bereich des jeweiligen Skripts (`kvv_display.py`, `mvg_display.py`, `vag_display.py`) an dein Setup an:

Für KVV und VAG:
```bash
curl -s "https://projekte.kvv-efa.de/sl3-alone/XML_STOPFINDER_REQUEST?outputFormat=JSON&type_sf=any&name_sf=*Hier Haltestellenname eintragen*" | grep -o '"id":"[^"]*"' | head -n 5
```
```bash
https://www.mvg.de/api/bgw-pt/v3/locations?query=*Hier Haltestellenname eintragen*
```

- **Haltestellen & Filter:** Gewünschte Haltestellen, Verkehrsmittel und Linien eintragen.
- **Framebuffer & Touch:**
  - `FB_DEVICE = "/dev/fb1"`
  - `TOUCH_SWAP_XY = True`, `TOUCH_INVERT_Y = True` sowie Kalibrierungsgrenzen (`300` bis `3800`)
- **Backlight & Nachtmodus:**
  - `BACKLIGHT_SYSFS = ""`
  - `BACKLIGHT_GPIO = 18`
  - `WAKE_SECONDS` und `NIGHT_UPDATE_SECONDS` nach Bedarf anpassen

## Verwendung

Manueller Start im Terminal (Beispiel MVG):

```bash
python3 mvg_display.py
```

Nachtmodus zu einer bestimmten Uhrzeit testen:

```bash
python3 mvg_display.py --at "2026-12-04 23:00"
```

## Architektur & Performance (Pi 1)

- **Caching:** Schriften (`load_font`), Linien-Badges und Wettersymbole werden gecacht, um auf dem Single-Core-Pi-1 wiederholtes Rendern zu vermeiden.
- **RGB565 & Diff-Vollbilder:** `to_rgb565()` nutzt Lookup-Tabellen, und `Framebuffer.full()` schreibt über `ImageChops.difference()` nur den geänderten vertikalen Zeilenbereich in `/dev/fb1`.
- **Ticker (`strip_raw`):** Laufende Störungsmeldungen nutzen vorgerechnete RGB565-Zeilen (`_prepare_raw`) und aktualisieren nur den 22 Pixel hohen Streifen unterhalb der Kopfzeile.

## Projektstruktur

```text
Abfahrtsmonitor/
├── kvv_display.py        # Abfahrtsmonitor für den KVV
├── mvg_display.py        # Abfahrtsmonitor für die MVG (Pi 1 + SPI TFT)
├── vag_display.py        # Abfahrtsmonitor für die VAG
└── README.md             # Projektdokumentation
```
