#!/usr/bin/env python3
# -*- coding: utf-8 -*-
"""
dnt IPdio mini Hybrid Frontpanel & S/PDIF Bridge (DAB+ / Webradio / Standby RTL-TCP)
- Kein Software-Lautstärkeregler: Audioausgabe via S/PDIF immer bit-perfekt 100%
- 2x16 LCD (HD44780 4-Bit): Kontrast (Pin 3 V0) fest über R2 an GND;
  Backlight-Helligkeit (Pin 15 A) über Q19 (S8050 NPN) -> Q18 (S8550 PNP) an GPIO 12 (PWM0)
- Dreh-Drück-Rad: Drehen = Senderliste durchblättern (DAB+ oder persönliche Webradio-Liste), Druck = Auswählen
- Favoriten-Tasten I, II, III (|<<, >||, >>|):
    * Getrennt pro Quelle (DAB+ und Webradio)
    * Kurzer Druck: Gespeicherten Favoriten abrufen (in WLAN-Key-Eingabe: Zeichen-Sprung)
    * Langer Druck (>= 1.2s): Aktuell gehörten Sender auf Taste speichern
- Reply-Taste:
    * Kurzer Druck: Display-Menü (1. Quelle DAB+/Webradio, Senderinfo, Suchlauf, Helligkeit, WLAN)
    * Langer Druck (>= 1.2s): Schneller Quellenwechsel DAB+ <-> Webradio
- Power-Taste / Web-UI Standby:
    * Standby stoppt Audio, schaltet Backlight auf 0% aus und startet rtl-tcp-standby.service (Port 1234)
    * Bei verbundenem SDR-Client zeigt das LCD (ohne Backlight!) dezent 'RTL-TCP AKTIV' + Client-IP
    * Aufwecken stellt den zuletzt aktiven Modus & Sender wieder her
- Lokaler Control-API-Server auf 127.0.0.1:8089 für ipdio_gateway.py (Port 80 Reverse Proxy)
"""

import os
import re
import time
import json
import uuid
import shutil
import socket
import logging
import statistics
import subprocess
import threading
import unicodedata
import urllib.request
import urllib.error
from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer
import RPi.GPIO as GPIO

# ==========================================
# GPIO PIN BELEGUNG (BCM NUMMERIERUNG)
# ==========================================
# LCD HD44780 (4-Bit Modus)
LCD_RS = 25  # Pin 22
LCD_E  = 24  # Pin 18
LCD_D4 = 23  # Pin 16
LCD_D5 = 27  # Pin 13
LCD_D6 = 22  # Pin 15
LCD_D7 = 10  # Pin 19

# Display Backlight Treiberstufe Q19 (S8050) -> Q18 (S8550) via Hardware PWM0
# PCB Pin 11 geht an R4 (15kOhm an +5V ausloeten! 2.2k-3.3k Vorwiderstand + 47k Pull-Down)
PWM_PIN_BRIGHTNESS = 12  # Pin 32 -> PCB Pin 11 -> Basis Q19 (Hardware PWM0)

# IR TSOP (dtoverlay=gpio-ir,gpio_pin=17):
# PCB Pin 17 (TSOP OUT) -> RPi Pin 11 (GPIO 17); PCB Pin 18 (TSOP VCC) -> RPi Pin 1 (+3.3V)
# Hinweis: 15kOhm Widerstand zwischen PCB Pin 17 & 18 (neben 10Ohm TSOP-Versorgung) entfernen!

# Dreh-Drück-Rad (Encoder Phasen mit 10nF "103" gegen GND auf PCB entprellt)
ENC_A   = 5   # Pin 29 <- PCB Pin 15
ENC_B   = 6   # Pin 31 <- PCB Pin 16

# 3x3 Tastenmatrix vom 20-Pin PCB-Stecker (ohne Leiterbahnen aufzutrennen!)
# Zeilen (Rows): werden beim Scan reihum kurz auf LOW gezogen (sonst Hi-Z)
ROW_P4  = 26  # Pin 37 <- PCB Pin 4  (Zeile 1: Power, Back, Fav I)
ROW_P3  = 8   # Pin 24 <- PCB Pin 3  (Zeile 2: Drehrad-Taster, Fav II)
ROW_P2  = 15  # Pin 10 <- PCB Pin 2  (Zeile 3: Reply, Fav III)
MATRIX_ROWS = [ROW_P4, ROW_P3, ROW_P2]

# Spalten (Cols): Eingänge mit internem Pull-Up
COL_P14 = 14  # Pin 8  <- PCB Pin 14 (Spalte 1: Power)
COL_P13 = 4   # Pin 7  <- PCB Pin 13 (Spalte 2: Back, Drehrad-Taster, Reply)
COL_P12 = 7   # Pin 26 <- PCB Pin 12 (Spalte 3: Fav I, Fav II, Fav III)
MATRIX_COLS = [COL_P14, COL_P13, COL_P12]

# Verifizierte Zuordnung (Row-GPIO, Col-GPIO) -> Taste
MATRIX_KEYMAP = {
    (ROW_P4, COL_P14): "POWER",    # PCB Pin 4 <-> Pin 14
    (ROW_P4, COL_P13): "BACK",     # PCB Pin 4 <-> Pin 13
    (ROW_P4, COL_P12): "FAV1",     # PCB Pin 4 <-> Pin 12
    (ROW_P3, COL_P13): "ENC_BTN",  # PCB Pin 3 <-> Pin 13
    (ROW_P3, COL_P12): "FAV2",     # PCB Pin 3 <-> Pin 12
    (ROW_P2, COL_P13): "REPLY",    # PCB Pin 2 <-> Pin 13
    (ROW_P2, COL_P12): "FAV3",     # PCB Pin 2 <-> Pin 12
}

ALL_LOGICAL_KEYS = ["POWER", "BACK", "REPLY", "FAV1", "FAV2", "FAV3", "ENC_BTN"]

ABRACADABRA_API_URL = "http://127.0.0.1:8080/api"
ABRACADABRA_SERVICE = "abracadabra.service"
RASPDIF_SERVICE = "raspdif.service"
RTL_TCP_SERVICE = "rtl-tcp-standby.service"
RTL_TCP_PORT = 1234
ISM_FREQ = "433.92M"
ISM_GAIN_DB = os.environ.get("IPDIO_ISM_GAIN", "29.7")
ISM_SCAN_DURATION_SEC = 180
ISM_PAUSE_INTERVAL_SEC = 1200
ISM_INITIAL_DELAY_SEC = 12
ISM_TEMP_MIN_C = -30.0
ISM_TEMP_MAX_C = 50.0
ISM_HUM_MIN = 10.0
ISM_HUM_MAX = 100.0
STATE_FILE = "/opt/dab-radio/radio_state.json"
WEBRADIO_FILE = "/opt/dab-radio/webradio_stations.json"
MPV_IPC_SOCKET = "/run/ipdio-mpv.sock"
CONTROL_HTTP_HOST = "127.0.0.1"
CONTROL_HTTP_PORT = 8089
LONG_PRESS_SEC = 1.2
WIFI_IFACE = "wlan0"
ENC_STEPS_PER_DETENT = 4  # 4 Quadratur-Flanken = 1 Raste (Standard dnt IPdio mini Frontpanel)
ENC_IDLE_RESET_SEC = 0.5  # Teil-Schritte nach Drehpause zuruecksetzen

DEFAULT_WEBRADIO_STATIONS = [
    {
        "id": "dlf",
        "name": "Deutschlandfunk",
        "url": "https://st01.sslstream.dlf.de/dlf/01/high/aac/stream.aac",
        "favicon": "https://www.deutschlandfunk.de/static/img/dlf/icons/apple-touch-icon-180x180.png",
        "country": "DE",
        "tags": "News, Kultur",
        "codec": "AAC",
        "bitrate": 128,
    },
    {
        "id": "rp-flac",
        "name": "Radio Paradise FLAC",
        "url": "https://stream.radioparadise.com/flac",
        "favicon": "https://radioparadise.com/apple-touch-icon.png",
        "country": "US",
        "tags": "Eclectic, Rock, HiFi",
        "codec": "FLAC",
        "bitrate": 900,
    },
    {
        "id": "bytefm",
        "name": "ByteFM",
        "url": "https://bytefm.cast.addradio.de/bytefm/main/mid/stream",
        "favicon": "https://www.byte.fm/apple-touch-icon.png",
        "country": "DE",
        "tags": "Indie, Alternative",
        "codec": "MP3",
        "bitrate": 128,
    },
    {
        "id": "fip",
        "name": "FIP Radio",
        "url": "https://icecast.radiofrance.fr/fip-hifi.aac",
        "favicon": "https://www.radiofrance.fr/s3/cruiser-production/2021/05/6e9b4f8c-46cc-4f87-9f88-c5878d1c2e2c/200x200_fip.png",
        "country": "FR",
        "tags": "Jazz, Soul, Eclectic",
        "codec": "AAC",
        "bitrate": 192,
    },
    {
        "id": "fluxfm",
        "name": "FluxFM Berlin",
        "url": "https://streams.fluxfm.de/live/mp3-320/audio/",
        "favicon": "https://www.fluxfm.de/favicon.ico",
        "country": "DE",
        "tags": "Indie, Electronic",
        "codec": "MP3",
        "bitrate": 320,
    },
]

WIFI_KEY_TOKENS = (
    ["[OK]", "[<-]", "[CL]"]
    + list("abcdefghijklmnopqrstuvwxyz")
    + list("ABCDEFGHIJKLMNOPQRSTUVWXYZ")
    + list("0123456789")
    + [" "]
    + list("!@#$%&*+-_.,:;?/=()")
)

logging.basicConfig(level=logging.INFO, format="%(asctime)s [%(levelname)s] %(message)s")


# ==========================================
# HARDWARE / SOFTWARE PWM TREIBER (Q19 -> Q18)
# ==========================================
class DisplayBacklightPWM:
    """
    Nutzt primär das Linux Hardware-PWM-Interface (/sys/class/pwm/pwmchip0)
    für absolut flimmerfreies 20-kHz-Signal an der Basis von Q19 (S8050),
    welcher über R5 den High-Side-PNP Q18 (S8550) für LCD Pin 15 (A) schaltet.
    Fällt automatisch auf RPi.GPIO PWM zurück, falls sysfs nicht aktiviert ist.
    """
    PWM_CHIP = "/sys/class/pwm/pwmchip0"
    PERIOD_NS = 50000  # 20 kHz

    def __init__(self, bcm_pin, hw_channel=0):
        self.bcm_pin = bcm_pin
        self.hw_channel = hw_channel
        self.use_sysfs = False
        self.sw_pwm = None
        self.duty_percent = 80

        hw_path = f"{self.PWM_CHIP}/pwm{self.hw_channel}"
        try:
            if os.path.isdir(self.PWM_CHIP):
                if not os.path.isdir(hw_path):
                    with open(f"{self.PWM_CHIP}/export", "w") as f:
                        f.write(str(self.hw_channel))
                    time.sleep(0.05)
                with open(f"{hw_path}/period", "w") as f:
                    f.write(str(self.PERIOD_NS))
                with open(f"{hw_path}/enable", "w") as f:
                    f.write("1")
                self.use_sysfs = True
                logging.info(f"Hardware PWM{hw_channel} (GPIO {bcm_pin}) aktiv (20 kHz)")
        except Exception as e:
            logging.debug(f"Sysfs PWM{hw_channel} nicht verfügbar ({e}), nutze Software-PWM")

        if not self.use_sysfs:
            GPIO.setup(self.bcm_pin, GPIO.OUT)
            self.sw_pwm = GPIO.PWM(self.bcm_pin, 2000)
            self.sw_pwm.start(self.duty_percent)

    def set_percent(self, percent):
        self.duty_percent = max(0, min(100, int(percent)))
        if self.use_sysfs:
            duty_ns = int((self.duty_percent / 100.0) * self.PERIOD_NS)
            try:
                with open(f"{self.PWM_CHIP}/pwm{self.hw_channel}/duty_cycle", "w") as f:
                    f.write(str(duty_ns))
            except Exception as e:
                logging.warning(f"PWM write error: {e}")
        elif self.sw_pwm:
            self.sw_pwm.ChangeDutyCycle(self.duty_percent)

    def stop(self):
        if self.use_sysfs:
            try:
                with open(f"{self.PWM_CHIP}/pwm{self.hw_channel}/enable", "w") as f:
                    f.write("0")
            except Exception:
                pass
        elif self.sw_pwm:
            self.sw_pwm.stop()


# ==========================================
# HD44780 LCD TREIBER (4-BIT)
# ==========================================
class HD44780LCD:
    def __init__(self, rs, e, d4, d5, d6, d7):
        self.rs = rs
        self.e = e
        self.d4 = d4
        self.d5 = d5
        self.d6 = d6
        self.d7 = d7
        self._lock = threading.RLock()
        self._row_cache = ["", ""]
        self._signal_level = None

        GPIO.setup([self.rs, self.e, self.d4, self.d5, self.d6, self.d7], GPIO.OUT)
        self.reinit()

    def _pulse_enable(self):
        GPIO.output(self.e, False)
        time.sleep(0.000001)
        GPIO.output(self.e, True)
        time.sleep(0.000001)
        GPIO.output(self.e, False)
        time.sleep(0.00005)

    def _write_4bits(self, value):
        GPIO.output(self.d4, bool(value & 0x01))
        GPIO.output(self.d5, bool(value & 0x02))
        GPIO.output(self.d6, bool(value & 0x04))
        GPIO.output(self.d7, bool(value & 0x08))
        self._pulse_enable()

    def send_byte(self, value, is_data=False):
        with self._lock:
            GPIO.output(self.rs, is_data)
            self._write_4bits(value >> 4)
            self._write_4bits(value & 0x0F)

    def _init_lcd(self):
        with self._lock:
            time.sleep(0.05)
            GPIO.output(self.rs, False)
            self._write_4bits(0x03)
            time.sleep(0.005)
            self._write_4bits(0x03)
            time.sleep(0.005)
            self._write_4bits(0x03)
            time.sleep(0.001)
            self._write_4bits(0x02)

            self.send_byte(0x28)  # 2 Zeilen, 5x8 Font
            self.send_byte(0x0C)  # Display Ein, Cursor Aus
            self.send_byte(0x06)  # Auto-Increment
            self.clear()

    def reinit(self):
        """Synchronisiert das 4-Bit HD44780 LCD sauber neu (verhindert Zeichensalat nach Standby/EMI)."""
        with self._lock:
            self._row_cache = ["", ""]
            self._signal_level = None
            self._init_lcd()
            self._load_custom_characters()

    SIGNAL_GLYPHS = {
        1: [0x00, 0x00, 0x00, 0x00, 0x00, 0x10, 0x10, 0x00],  # Stufe 1 (1 Balken links)
        2: [0x00, 0x00, 0x00, 0x00, 0x08, 0x18, 0x18, 0x00],  # Stufe 2 (2 Balken)
        3: [0x00, 0x00, 0x00, 0x04, 0x0C, 0x1C, 0x1C, 0x00],  # Stufe 3 (3 Balken)
        4: [0x00, 0x00, 0x02, 0x06, 0x0E, 0x1E, 0x1E, 0x00],  # Stufe 4 (4 Balken)
        5: [0x01, 0x01, 0x03, 0x07, 0x0F, 0x1F, 0x1F, 0x00],  # Stufe 5 (5 Balken voll rechts hoch)
    }

    WIFI_GLYPHS = {
        0: [0x00, 0x00, 0x11, 0x0A, 0x04, 0x0A, 0x11, 0x00],  # Offline (x)
        1: [0x00, 0x00, 0x00, 0x00, 0x00, 0x00, 0x04, 0x00],  # Schwach (<35%: Punkt)
        2: [0x00, 0x00, 0x00, 0x04, 0x0A, 0x00, 0x04, 0x00],  # Mittel (35-69%: 1 Welle + Punkt)
        3: [0x0E, 0x11, 0x00, 0x04, 0x0A, 0x00, 0x04, 0x00],  # Stark (>=70%: voller WLAN-Faecher)
    }

    def _load_custom_characters(self):
        with self._lock:
            custom_chars = [
                [0x0A, 0x00, 0x0E, 0x01, 0x0F, 0x11, 0x0F, 0x00],  # 0: ä
                self.SIGNAL_GLYPHS[5],                             # 1: Signal (DAB Balken oder WLAN Faecher)
                [0x0A, 0x0E, 0x11, 0x11, 0x1F, 0x11, 0x11, 0x00],  # 2: Ä
                [0x0A, 0x0E, 0x11, 0x11, 0x11, 0x11, 0x0E, 0x00],  # 3: Ö
                [0x0A, 0x11, 0x11, 0x11, 0x11, 0x11, 0x0E, 0x00],  # 4: Ü
                [0x0A, 0x00, 0x0E, 0x11, 0x11, 0x11, 0x0E, 0x00],  # 5: ö
                [0x0A, 0x00, 0x11, 0x11, 0x11, 0x13, 0x0D, 0x00],  # 6: ü
                [0x0E, 0x11, 0x11, 0x16, 0x11, 0x11, 0x16, 0x10],  # 7: ß
            ]
            self.send_byte(0x40)
            for char in custom_chars:
                for byte in char:
                    self.send_byte(byte, is_data=True)
            self._signal_level = ("dab", 5)
            self.set_cursor(0, 0)

    def set_signal_level(self, level):
        with self._lock:
            lvl = max(1, min(5, int(level)))
            key = ("dab", lvl)
            if key == self._signal_level:
                return
            self.send_byte(0x48)  # CGRAM Slot 1 (0x40 + 1*8)
            for byte in self.SIGNAL_GLYPHS[lvl]:
                self.send_byte(byte, is_data=True)
            self._signal_level = key
            self.set_cursor(0, 0)

    def set_wifi_level(self, level):
        with self._lock:
            lvl = max(0, min(3, int(level)))
            key = ("wifi", lvl)
            if key == self._signal_level:
                return
            self.send_byte(0x48)  # CGRAM Slot 1 (0x40 + 1*8)
            for byte in self.WIFI_GLYPHS[lvl]:
                self.send_byte(byte, is_data=True)
            self._signal_level = key
            self.set_cursor(0, 0)

    def clear(self):
        with self._lock:
            self._row_cache = ["", ""]
            self.send_byte(0x01)
            time.sleep(0.002)

    def set_cursor(self, row, col):
        with self._lock:
            offsets = [0x00, 0x40]
            self.send_byte(0x80 | (offsets[row] + col))

    def _to_hd44780_char(self, ch):
        rom_map = {
            "ä": 0x00,
            "Ä": 0x02,
            "Ö": 0x03,
            "Ü": 0x04,
            "ö": 0x05,
            "ü": 0x06,
            "ß": 0x07,
            "·": ord("-"),
            "•": ord("-"),
            "–": ord("-"),
            "—": ord("-"),
            "−": ord("-"),
            "„": ord('"'),
            "“": ord('"'),
            "”": ord('"'),
            "«": ord('"'),
            "»": ord('"'),
            "‚": ord("'"),
            "‘": ord("'"),
            "’": ord("'"),
            "‹": ord("'"),
            "›": ord("'"),
            "´": ord("'"),
            "…": ord("."),
            "€": ord("E"),
            "£": ord("L"),
            "§": ord("S"),
            "×": ord("x"),
            "÷": ord("/"),
            "ø": ord("o"),
            "Ø": ord("O"),
            "ł": ord("l"),
            "Ł": ord("L"),
            "đ": ord("d"),
            "Đ": ord("D"),
            "°": ord("*"),
            " ": ord(" "),
        }
        if ch in rom_map:
            return rom_map[ch]
        code = ord(ch)
        if code < 128:
            return code
        for norm_ch in unicodedata.normalize("NFKD", ch):
            if unicodedata.category(norm_ch) != "Mn" and 32 <= ord(norm_ch) < 128:
                return ord(norm_ch)
        return ord("?")

    def write_line(self, text, row=0):
        with self._lock:
            norm = unicodedata.normalize("NFC", text).replace("…", "...")
            clean = (norm[:16]).ljust(16)
            if clean == self._row_cache[row]:
                return
            self._row_cache[row] = clean
            self.set_cursor(row, 0)
            for char in clean:
                self.send_byte(self._to_hd44780_char(char) if isinstance(char, str) else char, is_data=True)


# ==========================================
# MPV WEBRADIO ENGINE (S/PDIF Auto-Rate + Station-Offset)
# ==========================================
VOL_OFFSET_DB = {0: 0, 1: -3, 2: -5, 3: -6, 4: -9, 5: -12}


def _clamp_vol_offset(val):
    try:
        lvl = int(val)
    except Exception:
        lvl = 0
    return max(0, min(5, lvl))


class MpvRadioPlayer:
    """Steuert mpv ueber Unix-IPC fuer verlustfreie Auto-Rate S/PDIF-Ausgabe mit optionalem Stations-Pegel-Offset."""

    def __init__(self, ipc_path=MPV_IPC_SOCKET):
        self.ipc_path = ipc_path
        self._proc = None
        self._lock = threading.RLock()
        self._req_seq = 1
        self.current_url = ""
        self.current_gain_db = 0.0
        self._last_status = {
            "playing": False,
            "buffering": False,
            "icy_title": "",
            "codec": "",
            "bitrate": 0,
            "sample_rate": "",
            "out_sample_rate": 0,
            "out_rate_label": "",
            "out_bit_depth": 0,
        }

    def _is_running(self):
        return self._proc is not None and self._proc.poll() is None

    def _stop_locked(self):
        self.current_url = ""
        self.current_gain_db = 0.0
        if self._proc is not None:
            try:
                self._proc.terminate()
                self._proc.wait(timeout=2.0)
            except Exception:
                try:
                    self._proc.kill()
                    self._proc.wait(timeout=1.0)
                except Exception:
                    pass
            self._proc = None
        try:
            if os.path.exists(self.ipc_path):
                os.unlink(self.ipc_path)
        except Exception:
            pass
        self._last_status = {
            "playing": False,
            "buffering": False,
            "icy_title": "",
            "codec": "",
            "bitrate": 0,
            "sample_rate": "",
            "out_sample_rate": 0,
            "out_rate_label": "",
            "out_bit_depth": 0,
        }

    def _start_if_needed_locked(self):
        if self._is_running() and os.path.exists(self.ipc_path):
            return True
        self._stop_locked()
        cmd = [
            "mpv",
            "--no-video",
            "--no-terminal",
            "--idle=yes",
            "--keep-open=no",
            "--ao=alsa",
            "--audio-device=alsa/default",
            "--audio-channels=stereo",
            "--gapless-audio=no",
            "--volume=100",
            "--cache=yes",
            "--demuxer-max-bytes=2MiB",
            f"--input-ipc-server={self.ipc_path}",
        ]
        try:
            self._proc = subprocess.Popen(
                cmd,
                stdin=subprocess.DEVNULL,
                stdout=subprocess.DEVNULL,
                stderr=subprocess.DEVNULL,
            )
            for _ in range(30):
                if os.path.exists(self.ipc_path):
                    return True
                if not self._is_running():
                    return False
                time.sleep(0.1)
            return os.path.exists(self.ipc_path)
        except Exception as e:
            logging.error(f"mpv konnte nicht gestartet werden: {e}")
            self._proc = None
            return False

    def _ipc_batch(self, commands, timeout=0.8):
        """Sendet ein oder mehrere IPC-Kommandos ueber eine Socket-Verbindung mit request_id-Matching."""
        if not os.path.exists(self.ipc_path):
            return {}
        req_map = {}
        payload_lines = []
        for key, cmd in commands:
            self._req_seq = (self._req_seq % 100000) + 1
            rid = self._req_seq
            req_map[rid] = key
            payload_lines.append(json.dumps({"command": cmd, "request_id": rid}))
        raw_out = ("\n".join(payload_lines) + "\n").encode("utf-8")

        results = {}
        deadline = time.monotonic() + timeout
        try:
            with socket.socket(socket.AF_UNIX, socket.SOCK_STREAM) as s:
                s.settimeout(timeout)
                s.connect(self.ipc_path)
                s.sendall(raw_out)
                buf = b""
                while len(results) < len(req_map):
                    rem = deadline - time.monotonic()
                    if rem <= 0:
                        break
                    s.settimeout(rem)
                    try:
                        chunk = s.recv(4096)
                    except socket.timeout:
                        break
                    if not chunk:
                        break
                    buf += chunk
                    while b"\n" in buf:
                        line, buf = buf.split(b"\n", 1)
                        try:
                            obj = json.loads(line.decode("utf-8", errors="ignore"))
                        except Exception:
                            continue
                        rid = obj.get("request_id")
                        if rid in req_map:
                            results[req_map[rid]] = obj
        except Exception as e:
            logging.debug(f"mpv IPC Fehler: {e}")
        return results

    def set_gain_db(self, db):
        """Setzt die Pegelabsenkung in dB live waehrend der Wiedergabe (ohne Unterbrechung)."""
        with self._lock:
            try:
                gain = max(-24.0, min(0.0, float(db)))
            except Exception:
                gain = 0.0
            self.current_gain_db = gain
            if not self._is_running():
                return True
            # mpv >= 0.36 unterstuetzt natives volume-gain in exakten dB bei volume=100
            res = self._ipc_batch([("gain", ["set_property", "volume-gain", gain])], timeout=0.8).get("gain")
            if res and res.get("error") == "success":
                return True
            # Fallback fuer aeltere mpv-Versionen (kubische Lautstaerke-Skala: vol = 100 * 10^(dB/60))
            vol = round(100.0 * (10.0 ** (gain / 60.0)), 2)
            res2 = self._ipc_batch([("vol", ["set_property", "volume", vol])], timeout=0.8).get("vol")
            return bool(res2 and res2.get("error") == "success")

    def play(self, url, gain_db=0.0):
        with self._lock:
            self.current_url = url or ""
            if not url:
                return False
            if not self._start_if_needed_locked():
                return False
            self.set_gain_db(gain_db)
            res = self._ipc_batch([("load", ["loadfile", url, "replace"])], timeout=1.8).get("load")
            ok = bool(res and res.get("error") == "success")
            if ok:
                self._last_status["buffering"] = True
                self._last_status["playing"] = False
                self._last_status["icy_title"] = ""
            return ok

    def stop(self):
        with self._lock:
            self._stop_locked()

    def get_status(self):
        # Nie blockieren, falls gerade play()/stop() im Hintergrund laeuft
        if not self._lock.acquire(blocking=False):
            return dict(self._last_status)
        try:
            if not self._is_running():
                return dict(self._last_status)
            props = [
                ("idle", ["get_property", "idle-active"]),
                ("core_idle", ["get_property", "core-idle"]),
                ("meta", ["get_property", "metadata"]),
                ("title", ["get_property", "media-title"]),
                ("codec", ["get_property", "audio-codec-name"]),
                ("bitrate", ["get_property", "audio-bitrate"]),
                ("aparams", ["get_property", "audio-params"]),
                ("aout_params", ["get_property", "audio-out-params"]),
            ]
            res = self._ipc_batch(props, timeout=0.6)
            if not res:
                return dict(self._last_status)

            def val(k):
                item = res.get(k)
                return item.get("data") if isinstance(item, dict) and item.get("error") == "success" else None

            idle = bool(val("idle"))
            core_idle = bool(val("core_idle"))
            meta = val("meta")
            media_title = val("title") or ""
            codec_raw = val("codec") or ""
            bitrate_raw = val("bitrate")
            aparams = val("aparams")
            aout_params = val("aout_params")

            icy_title = ""
            if isinstance(meta, dict):
                icy_title = (
                    meta.get("icy-title")
                    or meta.get("title")
                    or ""
                ).strip()
                artist = (meta.get("artist") or "").strip()
                if artist and icy_title and artist.lower() not in icy_title.lower():
                    icy_title = f"{artist} - {icy_title}"
            if not icy_title and media_title and not str(media_title).startswith(("http://", "https://")):
                icy_title = str(media_title).strip()

            codec_map = {
                "aac": "AAC",
                "mp3": "MP3",
                "mp3float": "MP3",
                "flac": "FLAC",
                "opus": "OPUS",
                "vorbis": "OGG Vorbis",
                "mp2": "MP2",
                "pcm_s16le": "PCM",
            }
            codec = codec_map.get(str(codec_raw).lower(), str(codec_raw).upper()) if codec_raw else ""

            bitrate = 0
            try:
                if bitrate_raw:
                    bitrate = int(round(float(bitrate_raw) / 1000.0))
                elif isinstance(meta, dict) and meta.get("icy-br"):
                    bitrate = int(str(meta["icy-br"]).strip())
            except Exception:
                bitrate = 0

            sr_str = ""
            if isinstance(aparams, dict) and aparams.get("samplerate"):
                sr = int(aparams["samplerate"])
                ch = int(aparams.get("channel-count") or 2)
                ch_lbl = "Stereo" if ch >= 2 else "Mono"
                sr_khz = f"{sr / 1000.0:.1f}".rstrip("0").rstrip(".")
                sr_str = f"{sr_khz}kHz {ch_lbl}"

            out_rate = 0
            out_rate_lbl = ""
            out_bits = 0
            if (not idle) and (not core_idle):
                out_rate, out_bits = self._read_aloop_hw_params()
            if out_rate <= 0:
                out_p = aout_params if (isinstance(aout_params, dict) and aout_params.get("samplerate")) else (aparams if isinstance(aparams, dict) else {})
                if isinstance(out_p, dict) and out_p.get("samplerate"):
                    out_rate = int(out_p["samplerate"])
                    out_fmt = str(out_p.get("format") or "").lower()
                    if out_fmt in ("s24", "s32", "s32p", "float", "floatp", "double", "doublep"):
                        out_bits = 24
                    elif out_fmt:
                        out_bits = 16
            if out_rate > 0:
                out_khz = f"{out_rate / 1000.0:.1f}".rstrip("0").rstrip(".")
                out_rate_lbl = f"{out_khz} kHz"

            self._last_status = {
                "playing": (not idle) and (not core_idle),
                "buffering": (not idle) and core_idle,
                "icy_title": icy_title,
                "codec": codec,
                "bitrate": bitrate,
                "sample_rate": sr_str,
                "out_sample_rate": out_rate,
                "out_rate_label": out_rate_lbl,
                "out_bit_depth": out_bits,
            }
            return dict(self._last_status)
        finally:
            self._lock.release()

    @staticmethod
    def _read_aloop_hw_params():
        """Liest echte Live-Hardware-Rate & Bittiefe direkt aus snd-aloop (procfs, 0 Disk-I/O)."""
        for path in (
            "/proc/asound/Loopback/pcm1c/sub0/hw_params",
            "/proc/asound/Loopback/pcm0p/sub0/hw_params",
            "/proc/asound/card0/pcm1c/sub0/hw_params",
        ):
            try:
                with open(path, "r", encoding="utf-8") as f:
                    txt = f.read().strip()
                if not txt or txt == "closed":
                    continue
                rate = 0
                bits = 0
                for line in txt.splitlines():
                    line = line.strip()
                    if line.startswith("rate:"):
                        tok = line.split(":", 1)[1].strip().split()[0]
                        rate = int(tok)
                    elif line.startswith("format:"):
                        fmt = line.split(":", 1)[1].strip().upper()
                        if fmt in ("S24_LE", "S24_3LE", "S32_LE", "FLOAT_LE"):
                            bits = 24
                        elif fmt:
                            bits = 16
                if rate > 0:
                    return rate, bits
            except Exception:
                continue
        return 0, 0


# ==========================================
# ISM 433.92 MHz WETTER-SCANNER (WEBRADIO)
# ==========================================
class Ism433WeatherScanner:
    """Nutzt den im Webradio-Modus freien RTL-SDR fuer 3-Minuten ISM-433-MHz-Scans (alle 20 Min.).

    - Dekodiert gaengige 433.92-MHz-Aussentemperatursensoren direkt ueber rtl_433 (-C si -F json).
    - Filtert unplausible Werte (-30..+50 C, 10..100 % rF), TPMS-Sensoren sowie statistische Ausreisser
      (z. B. Innenraum-Sensoren) ueber Median/MAD heraus und bildet einen sauberen Mittelwert.
    - Gibt den RTL-SDR bei Moduswechsel auf DAB+ oder Standby per stop_immediately() sofort frei.
    """

    def __init__(self):
        self._lock = threading.Lock()
        self._proc_lock = threading.Lock()
        self._wake_event = threading.Event()
        self._shutdown = False
        self._enabled = False
        self._abort_scan = False
        self._scan_active = False
        self._proc = None

        self.available = bool(shutil.which("rtl_433"))
        self._scan_started_mono = 0.0
        self._last_completed_mono = 0.0
        self._next_scan_mono = 0.0
        self._has_completed = False
        self._summary = self._empty_summary()

        self._thread = threading.Thread(target=self._worker_loop, daemon=True)
        self._thread.start()

    def _empty_summary(self):
        return {
            "available": self.available,
            "scanning": False,
            "scanElapsedSec": 0,
            "scanDurationSec": ISM_SCAN_DURATION_SEC,
            "nextScanInSec": 0,
            "updatedAt": 0,
            "tempC": None,
            "humidity": None,
            "usedTempCount": 0,
            "usedHumCount": 0,
            "totalSensors": 0,
            "excludedCount": 0,
            "sensors": [],
        }

    @staticmethod
    def _is_number(val):
        return isinstance(val, (int, float)) and not isinstance(val, bool)

    @staticmethod
    def compute_summary(raw_sensors, updated_at=0):
        """Deduplizierte Sensoren plausibilisieren, Ausreisser filtern & Mittelwert berechnen."""
        entries = []
        for item in raw_sensors.values():
            temp = item.get("tempC")
            hum = item.get("humidity")
            e = {
                "label": item.get("label", "Sensor"),
                "tempC": round(float(temp), 1) if Ism433WeatherScanner._is_number(temp) else None,
                "humidity": int(round(float(hum))) if Ism433WeatherScanner._is_number(hum) else None,
                "packets": int(item.get("packets", 1)),
                "tempStatus": "none",
                "humStatus": "none",
                "reason": "",
            }
            if e["tempC"] is not None:
                if ISM_TEMP_MIN_C <= e["tempC"] <= ISM_TEMP_MAX_C:
                    e["tempStatus"] = "ok"
                else:
                    e["tempStatus"] = "range"
                    e["reason"] = "Unplausible Temp."
            if e["humidity"] is not None:
                if ISM_HUM_MIN <= e["humidity"] <= ISM_HUM_MAX:
                    e["humStatus"] = "ok"
                else:
                    e["humStatus"] = "range"
                    if not e["reason"]:
                        e["reason"] = "Unplausible Feuchte"
            entries.append(e)

        # 1) Temperatur-Ausreisser per Median/MAD ausschliessen (ab 3 plausiblen Sensoren)
        plausible_temps = [e["tempC"] for e in entries if e["tempStatus"] == "ok"]
        if len(plausible_temps) >= 3:
            med_t = statistics.median(plausible_temps)
            mad_t = statistics.median([abs(t - med_t) for t in plausible_temps])
            limit_t = min(8.0, max(4.5, 2.5 * mad_t))
            for e in entries:
                if e["tempStatus"] == "ok" and abs(e["tempC"] - med_t) > limit_t:
                    e["tempStatus"] = "outlier"
                    e["reason"] = f"Ausreisser (>{limit_t:.1f} C vom Median)"

        # Falls ein Sensor wegen Temperatur ausgeschlossen wurde (z. B. Innensensor/Defekt),
        # seine Luftfeuchte ebenfalls nicht in den Aussen-Mittelwert einbeziehen.
        for e in entries:
            if e["tempStatus"] in ("range", "outlier") and e["humStatus"] == "ok":
                e["humStatus"] = "outlier"

        # 2) Luftfeuchte-Ausreisser per Median/MAD ausschliessen (ab 3 plausiblen Sensoren)
        plausible_hums = [e["humidity"] for e in entries if e["humStatus"] == "ok"]
        if len(plausible_hums) >= 3:
            med_h = statistics.median(plausible_hums)
            mad_h = statistics.median([abs(h - med_h) for h in plausible_hums])
            limit_h = min(30.0, max(20.0, 2.5 * mad_h))
            for e in entries:
                if e["humStatus"] == "ok" and abs(e["humidity"] - med_h) > limit_h:
                    e["humStatus"] = "outlier"
                    if not e["reason"]:
                        e["reason"] = f"Feuchte-Abw. >{limit_h:.0f}%"

        used_temps = [e["tempC"] for e in entries if e["tempStatus"] == "ok"]
        used_hums = [e["humidity"] for e in entries if e["humStatus"] == "ok"]

        sensors_out = []
        excluded_count = 0
        for e in entries:
            used = (e["tempStatus"] == "ok")
            if not used:
                excluded_count += 1
            sensors_out.append({
                "label": e["label"],
                "tempC": e["tempC"],
                "humidity": e["humidity"],
                "used": used,
                "humUsed": (e["humStatus"] == "ok"),
                "reason": e["reason"],
                "packets": e["packets"],
            })

        # Zuerst einbezogene Sensoren (alphabetisch), dann ausgefilterte
        sensors_out.sort(key=lambda s: (0 if s["used"] else 1, s["label"].lower()))

        return {
            "tempC": round(sum(used_temps) / len(used_temps), 1) if used_temps else None,
            "humidity": int(round(sum(used_hums) / len(used_hums))) if used_hums else None,
            "usedTempCount": len(used_temps),
            "usedHumCount": len(used_hums),
            "totalSensors": len(sensors_out),
            "excludedCount": excluded_count,
            "updatedAt": int(updated_at) if updated_at else 0,
            "sensors": sensors_out[:24],
        }

    def set_enabled(self, enabled):
        if enabled:
            self.available = bool(shutil.which("rtl_433"))
            if not self.available:
                return
            with self._lock:
                if self._enabled:
                    return
                self._enabled = True
                self._abort_scan = False
            self._wake_event.set()
        else:
            self.stop_immediately()

    def stop_immediately(self):
        """Bricht einen laufenden rtl_433-Scan sofort ab und gibt den RTL-SDR frei."""
        with self._lock:
            self._enabled = False
            self._abort_scan = True
            self._next_scan_mono = 0.0
        self._wake_event.set()

        with self._proc_lock:
            proc = self._proc
        if proc is not None and proc.poll() is None:
            try:
                logging.info("ISM 433 MHz: Beende laufenden rtl_433-Scan fuer sofortige SDR-Freigabe...")
                proc.terminate()
                try:
                    proc.wait(timeout=0.6)
                except subprocess.TimeoutExpired:
                    proc.kill()
                    proc.wait(timeout=0.5)
            except Exception as e:
                logging.debug(f"ISM 433 MHz terminate Fehler: {e}")

        deadline = time.monotonic() + 1.5
        while time.monotonic() < deadline:
            with self._lock:
                if not self._scan_active:
                    break
            time.sleep(0.03)

    def shutdown(self):
        with self._lock:
            self._shutdown = True
        self.stop_immediately()

    def get_status(self):
        now_m = time.monotonic()
        with self._lock:
            st = dict(self._summary)
            st["available"] = self.available
            st["scanning"] = self._scan_active
            st["scanDurationSec"] = ISM_SCAN_DURATION_SEC
            if self._scan_active and self._scan_started_mono > 0:
                st["scanElapsedSec"] = min(ISM_SCAN_DURATION_SEC, max(0, int(now_m - self._scan_started_mono)))
                st["nextScanInSec"] = 0
            else:
                st["scanElapsedSec"] = 0
                if self._enabled and self._next_scan_mono > now_m:
                    st["nextScanInSec"] = int(self._next_scan_mono - now_m)
                else:
                    st["nextScanInSec"] = 0
            st["sensors"] = list(self._summary.get("sensors", []))
            return st

    def _interruptible_sleep(self, seconds):
        deadline = time.monotonic() + max(0.0, seconds)
        while True:
            with self._lock:
                if self._shutdown or not self._enabled:
                    return False
            rem = deadline - time.monotonic()
            if rem <= 0:
                return True
            self._wake_event.clear()
            self._wake_event.wait(min(rem, 1.0))

    def _run_single_scan(self):
        cmd = [
            "rtl_433",
            "-f", ISM_FREQ,
            "-g", str(ISM_GAIN_DB),
            "-Y", "autolevel",
            "-Y", "minsnr=4",
            "-C", "si",
            "-F", "json",
            "-T", str(ISM_SCAN_DURATION_SEC),
        ]
        raw_sensors = {}
        proc = None
        completed_cleanly = False

        with self._proc_lock:
            with self._lock:
                if self._shutdown or not self._enabled or self._abort_scan:
                    return
                self._scan_active = True
                self._scan_started_mono = time.monotonic()
            try:
                proc = subprocess.Popen(
                    cmd,
                    stdout=subprocess.PIPE,
                    stderr=subprocess.DEVNULL,
                    text=True,
                    bufsize=1,
                    start_new_session=True,
                )
                self._proc = proc
                logging.info(f"ISM 433 MHz: Starte {ISM_SCAN_DURATION_SEC}s Hintergrund-Scan via rtl_433...")
            except Exception as e:
                logging.warning(f"ISM 433 MHz: rtl_433 Start fehlgeschlagen: {e}")
                with self._lock:
                    self._scan_active = False
                    self._scan_started_mono = 0.0
                return

        try:
            if proc.stdout is not None:
                for line in proc.stdout:
                    with self._lock:
                        if self._shutdown or not self._enabled or self._abort_scan:
                            break
                    line = line.strip()
                    if not line or not line.startswith("{"):
                        continue
                    try:
                        data = json.loads(line)
                    except Exception:
                        continue
                    if not isinstance(data, dict):
                        continue
                    if str(data.get("type", "")).upper() == "TPMS":
                        continue
                    temp = data.get("temperature_C")
                    if not self._is_number(temp):
                        continue
                    hum = data.get("humidity")
                    if not self._is_number(hum):
                        hum = None

                    model = str(data.get("model") or "Sensor").strip()[:28]
                    sid = data.get("id")
                    ch = data.get("channel")
                    key = f"{model}|{sid}|{ch}"
                    label = model
                    if sid is not None:
                        label += f" #{sid}"
                    if ch is not None and str(ch) != "":
                        label += f" K{ch}"

                    prev = raw_sensors.get(key)
                    packets = (prev["packets"] + 1) if prev else 1
                    raw_sensors[key] = {
                        "label": label,
                        "tempC": float(temp),
                        "humidity": float(hum) if hum is not None else None,
                        "packets": packets,
                    }

                    # Beim allerersten Scan Ergebnisse sofort live anzeigen
                    with self._lock:
                        if not self._has_completed and not self._abort_scan:
                            computed = self.compute_summary(raw_sensors, updated_at=int(time.time()))
                            self._summary.update(computed)

            try:
                proc.wait(timeout=1.5)
            except subprocess.TimeoutExpired:
                proc.kill()
                proc.wait(timeout=0.5)

            with self._lock:
                completed_cleanly = (not self._shutdown and self._enabled and not self._abort_scan)
        except Exception as e:
            logging.debug(f"ISM 433 MHz Scan-Fehler: {e}")
        finally:
            if proc is not None and proc.stdout is not None:
                try:
                    proc.stdout.close()
                except Exception:
                    pass
            with self._proc_lock:
                if self._proc is proc:
                    self._proc = None
            with self._lock:
                if completed_cleanly:
                    self._last_completed_mono = time.monotonic()
                    if raw_sensors:
                        computed = self.compute_summary(raw_sensors, updated_at=int(time.time()))
                        self._summary.update(computed)
                        self._has_completed = True
                        logging.info(
                            f"ISM 433 MHz Scan fertig: {computed['tempC']} C, {computed['humidity']}% "
                            f"({computed['usedTempCount']}/{computed['totalSensors']} Sensoren genutzt)"
                        )
                    else:
                        logging.info("ISM 433 MHz Scan fertig: keine Wettersensoren empfangen")
                self._scan_active = False
                self._scan_started_mono = 0.0

    def _worker_loop(self):
        while True:
            with self._lock:
                if self._shutdown:
                    return
                enabled = self._enabled
                last_done = self._last_completed_mono
            if not enabled:
                self._wake_event.clear()
                self._wake_event.wait(1.0)
                continue

            now_m = time.monotonic()
            if last_done > 0:
                rem = (last_done + ISM_PAUSE_INTERVAL_SEC) - now_m
                wait_sec = max(ISM_INITIAL_DELAY_SEC, rem)
            else:
                wait_sec = ISM_INITIAL_DELAY_SEC

            with self._lock:
                self._next_scan_mono = time.monotonic() + wait_sec

            if not self._interruptible_sleep(wait_sec):
                continue

            with self._lock:
                self._next_scan_mono = 0.0
                if self._shutdown or not self._enabled:
                    continue

            self._run_single_scan()


# ==========================================
# DNT IPDIO MINI CONTROLLER DAEMON
# ==========================================
class IpdioMiniController:
    def __init__(self):
        GPIO.setmode(GPIO.BCM)
        GPIO.setwarnings(False)

        self.lcd = HD44780LCD(LCD_RS, LCD_E, LCD_D4, LCD_D5, LCD_D6, LCD_D7)
        self.pwm_brightness = DisplayBacklightPWM(PWM_PIN_BRIGHTNESS, hw_channel=0)  # Q19 -> Q18

        # Encoder Pins (PCB hat 10nF "103" Hardware-Entprellung nach GND)
        GPIO.setup([ENC_A, ENC_B], GPIO.IN, pull_up_down=GPIO.PUD_UP)

        # 3x3 Tastenmatrix Initialisierung (Rows im Ruhezustand Hi-Z / Input!)
        for r_pin in MATRIX_ROWS:
            GPIO.setup(r_pin, GPIO.IN, pull_up_down=GPIO.PUD_UP)
        for c_pin in MATRIX_COLS:
            GPIO.setup(c_pin, GPIO.IN, pull_up_down=GPIO.PUD_UP)

        # Persistenter Zustand laden
        self.state = self._load_state()
        self._state_mtime = os.path.getmtime(STATE_FILE) if os.path.exists(STATE_FILE) else 0.0
        self.brightness = self.state.get("brightness", 45)
        self.source_mode = self.state.get("mode", "dab")
        if self.source_mode not in ("dab", "webradio"):
            self.source_mode = "dab"

        raw_dab_favs = self.state.get("favorites_dab") or self.state.get("favorites") or {}
        self.favorites_dab = {k: raw_dab_favs.get(k) for k in ("1", "2", "3")}
        raw_web_favs = self.state.get("favorites_web") or {}
        self.favorites_web = {k: raw_web_favs.get(k) for k in ("1", "2", "3")}

        self.power_on = bool(self.state.get("power_on", True))
        self._power_transition = False
        self.pwm_brightness.set_percent(self.brightness if self.power_on else 0)
        if not self.power_on:
            self.lcd.clear()

        # Laufzeit-Zustand (DAB+ Senderliste aus state oder Fallback)
        self.has_scanned_stations = bool(self.state.get("stations_scanned", False))
        if isinstance(self.state.get("stations"), list):
            self.stations = self.state.get("stations")
        else:
            self.stations = [
                {"id": "0xd210", "sid": "0xd210", "scids": 0, "name": "Deutschlandfunk", "channel": "5C"},
                {"id": "0xd220", "sid": "0xd220", "scids": 0, "name": "Dlf Kultur", "channel": "5C"},
                {"id": "0xd319", "sid": "0xd319", "scids": 0, "name": "sunshine live", "channel": "5C"},
                {"id": "0xd418", "sid": "0xd418", "scids": 0, "name": "RADIO BOB!", "channel": "5C"},
            ]
        self.current_station_idx = 0
        self.live_station_name = ""
        self._tuning_hold_until = 0.0
        self._dab_restore_pending = False
        self._tune_seq = 0
        self._ens_stable_sig = None
        self._ens_stable_since = 0.0
        self.browse_idx = 0
        self.current_dls = "dnt IPdio mini - S/PDIF 100% Bit-Perfekt"
        self.show_dab_time = False
        self.dab_time_str = ""
        self.standby_station = self.state.get("standby_station")

        # Webradio-Zustand (persoenliche Frontpanel-Liste + mpv Engine)
        self.web_stations = self._load_web_stations()
        self.current_web_idx = 0
        self.current_web_station = None
        saved_web_id = self.state.get("webradio_current_id")
        if saved_web_id and self.web_stations:
            for idx, wst in enumerate(self.web_stations):
                if wst.get("id") == saved_web_id:
                    self.current_web_idx = idx
                    self.current_web_station = dict(wst)
                    break
        if self.current_web_station is None and self.web_stations:
            self.current_web_station = dict(self.web_stations[0])
        self.web_status = {
            "playing": False,
            "buffering": False,
            "icy_title": "",
            "codec": "",
            "bitrate": 0,
            "sample_rate": "",
            "out_sample_rate": 0,
            "out_rate_label": "",
            "out_bit_depth": 0,
        }
        self.mpv = MpvRadioPlayer()

        # Standby RTL-TCP Status & ISM 433 MHz Hintergrund-Wetterscanner (nur im Webradio)
        self.rtl_tcp_active = False
        self.rtl_tcp_client_ip = ""
        self.ism_weather = Ism433WeatherScanner()

        self._audio_lock = threading.Lock()
        self.snr_db = 18.4
        self.station_info = {
            "snr": 18.4,
            "rf_level": -63.2,
            "fic_quality": 99.8,
            "tii_code": "--",
            "transmitter": "Kein TII",
            "ensemble": "DR Deutschland",
            "eid": "10BC",
            "channel": "5C",
            "freq_mhz": 178.352,
            "bitrate": 104,
            "codec": "DAB+ (AAC-LC)",
            "sample_rate": "48kHz Stereo",
            "sid": "D210",
            "scid": 1,
            "protection": "EEP-3A",
            "genre": "Information",
        }

        # UI Modus: 'normal' | 'browse' | 'menu' | 'station_info' | 'edit_brightness' | 'scan_confirm' | 'scanning'
        #           | 'wifi_menu' | 'wifi_status' | 'wifi_scanning' | 'wifi_list' | 'wifi_key' | 'wifi_connecting'
        self.ui_mode = "normal"
        self.wifi_menu_items = ["WLAN Status", "Netzwerk suchen", "WLAN trennen"]
        self.menu_idx = 0
        self.info_page_idx = 0
        self.browse_timeout = 0
        self.toast_until = 0
        self.toast_line1 = ""
        self.toast_line2 = ""
        self.scan_progress = 0

        # WLAN Status & Setup Zustand
        self.wifi_menu_idx = 0
        self.wifi_status_page_idx = 0
        self.wifi_list_idx = 0
        self.wifi_networks = []
        self.wifi_target_net = {"ssid": "", "signal": 0, "secured": True}
        self.wifi_passphrase = ""
        self.wifi_char_idx = WIFI_KEY_TOKENS.index("a")
        self.wifi_status = {
            "connected": False,
            "ssid": "Nicht verbunden",
            "signal": 0,
            "ip": "--",
            "gateway": "--",
        }
        self._refresh_wifi_status()

        self.dls_scroll_pos = 0
        self.last_scroll_time = time.time()
        self._ticker_ctx = None
        self._ticker_active = ""
        self._ticker_next = None
        self._ticker_queue = []
        self._ticker_pos = 0
        self._ticker_pending_since = 0.0
        self.last_encoded = (GPIO.input(ENC_A) << 1) | GPIO.input(ENC_B)
        self.enc_lock = threading.Lock()
        self.enc_accum = 0
        self.last_enc_time = time.monotonic()

        # Tasten-Zustände für Kurz-/Lang-Druck Entprellung
        self.btn_press_start = {}
        self.btn_long_handled = {}

        # Encoder Interrupts (mit automatischem 1-kHz-Polling-Fallback für Bookworm/Trixie, Kernel 6.6+)
        self._stop_event = threading.Event()
        try:
            GPIO.add_event_detect(ENC_A, GPIO.BOTH, callback=self._handle_encoder)
            GPIO.add_event_detect(ENC_B, GPIO.BOTH, callback=self._handle_encoder)
            logging.info("Drehregler nutzt GPIO Hardware-Interrupts.")
        except RuntimeError as e:
            logging.info(f"GPIO Edge-Detect nicht verfuegbar ({e}) - nutze 1-kHz-Drehregler-Polling.")
            for pin in (ENC_A, ENC_B):
                try:
                    GPIO.remove_event_detect(pin)
                except Exception:
                    pass
            threading.Thread(target=self._encoder_poll_loop, daemon=True).start()

        logging.info("dnt IPdio mini Hardware-Bridge gestartet (S/PDIF 100% Bit-Perfekt).")

    def _load_state(self):
        try:
            if os.path.exists(STATE_FILE):
                with open(STATE_FILE, "r") as f:
                    return json.load(f)
        except Exception as e:
            logging.warning(f"Statusdatei konnte nicht geladen werden: {e}")
        return {}

    def _sync_state_from_disk(self):
        if self.ui_mode in ("scanning", "scan_confirm"):
            return
        try:
            if not os.path.exists(STATE_FILE):
                return
            mtime = os.path.getmtime(STATE_FILE)
            if mtime == self._state_mtime:
                return
            self._state_mtime = mtime
            with open(STATE_FILE, "r") as f:
                data = json.load(f)
            if isinstance(data, dict) and isinstance(data.get("stations"), list):
                self.stations = data["stations"]
                self.has_scanned_stations = bool(data.get("stations_scanned", self.has_scanned_stations))
                if not self.stations:
                    self.current_station_idx = 0
                    self.browse_idx = 0
                elif self.current_station_idx >= len(self.stations):
                    self.current_station_idx = 0
                logging.info(f"Senderliste aus {STATE_FILE} aktualisiert ({len(self.stations)} Sender).")
        except Exception as e:
            logging.debug(f"Sync von {STATE_FILE}: {e}")

    def _load_web_stations(self):
        try:
            if os.path.exists(WEBRADIO_FILE):
                with open(WEBRADIO_FILE, "r", encoding="utf-8") as f:
                    data = json.load(f)
                if isinstance(data, list):
                    for item in data:
                        if isinstance(item, dict):
                            item["volOffset"] = _clamp_vol_offset(item.get("volOffset", 0))
                    return data
        except Exception as e:
            logging.warning(f"Webradio-Liste konnte nicht geladen werden: {e}")
        defaults = [dict(x, volOffset=_clamp_vol_offset(x.get("volOffset", 0))) for x in DEFAULT_WEBRADIO_STATIONS]
        self._save_web_stations(defaults)
        return defaults

    def _resolve_web_station_offset(self, station):
        if isinstance(station, dict):
            sid = station.get("id")
            url = station.get("url")
            for wst in self.web_stations:
                if (sid and wst.get("id") == sid) or (url and wst.get("url") == url):
                    return _clamp_vol_offset(wst.get("volOffset", 0))
            return _clamp_vol_offset(station.get("volOffset", 0))
        return 0

    def _save_web_stations(self, stations=None):
        lst = self.web_stations if stations is None else stations
        try:
            os.makedirs(os.path.dirname(WEBRADIO_FILE), exist_ok=True)
            tmp_path = WEBRADIO_FILE + ".tmp"
            with open(tmp_path, "w", encoding="utf-8") as f:
                json.dump(lst, f, indent=2, ensure_ascii=False)
            os.replace(tmp_path, WEBRADIO_FILE)
        except Exception as e:
            logging.warning(f"Fehler beim Speichern von {WEBRADIO_FILE}: {e}")

    def _get_menu_items(self):
        if self.source_mode == "webradio":
            return ["Quelle: DAB+", "Senderinfo", "Helligkeit", "WLAN / WiFi"]
        return ["Quelle: Webradio", "Senderinfo", "Sendersuchlauf", "Helligkeit", "WLAN / WiFi"]

    def _active_station_list(self):
        return self.web_stations if self.source_mode == "webradio" else self.stations

    def _save_state(self):
        try:
            os.makedirs(os.path.dirname(STATE_FILE), exist_ok=True)
            data = {
                "power_on": bool(self.power_on),
                "brightness": self.brightness,
                "mode": self.source_mode,
                "favorites": self.favorites_dab,
                "favorites_dab": self.favorites_dab,
                "favorites_web": self.favorites_web,
                "stations": self.stations,
                "stations_scanned": self.has_scanned_stations,
                "standby_station": self.standby_station,
                "webradio_current_id": self.current_web_station.get("id") if isinstance(self.current_web_station, dict) else None,
            }
            tmp_path = STATE_FILE + ".tmp"
            with open(tmp_path, "w") as f:
                json.dump(data, f, indent=2)
            os.replace(tmp_path, STATE_FILE)
            self._state_mtime = os.path.getmtime(STATE_FILE)
        except Exception as e:
            logging.warning(f"Fehler beim Speichern von {STATE_FILE}: {e}")

    @staticmethod
    def _norm_sid(val):
        s = str(val or "").strip().lower()
        if s.isdigit():
            try:
                return hex(int(s)).lower()
            except Exception:
                return s
        return s

    @classmethod
    def _svc_key(cls, ch, sid, scids=0):
        return f"{str(ch or '').strip().upper()}:{cls._norm_sid(sid)}:{int(scids or 0)}"

    def _show_toast(self, line1, line2, duration=1.8):
        self.toast_line1 = line1
        self.toast_line2 = line2
        self.toast_until = time.time() + duration

    # ------------------------------------------
    # DREH-DRÜCK-RAD (SENDERAUSWAHL & MENÜ)
    # ------------------------------------------
    def _encoder_poll_loop(self):
        while not self._stop_event.is_set():
            self._handle_encoder(ENC_A)
            time.sleep(0.001)

    def _handle_encoder(self, channel):
        msb = GPIO.input(ENC_A)
        lsb = GPIO.input(ENC_B)
        encoded = (msb << 1) | lsb
        if encoded == self.last_encoded:
            return

        emit_dirs = []
        with self.enc_lock:
            sum_val = (self.last_encoded << 2) | encoded
            self.last_encoded = encoded

            step = 0
            if sum_val in (0b1101, 0b0100, 0b0010, 0b1011):
                step = 1
            elif sum_val in (0b1110, 0b0111, 0b0001, 0b1000):
                step = -1

            if step != 0:
                now = time.monotonic()
                if (now - self.last_enc_time) > ENC_IDLE_RESET_SEC:
                    self.enc_accum = 0
                self.last_enc_time = now
                self.enc_accum += step

                while self.enc_accum >= ENC_STEPS_PER_DETENT:
                    self.enc_accum -= ENC_STEPS_PER_DETENT
                    emit_dirs.append(1)
                while self.enc_accum <= -ENC_STEPS_PER_DETENT:
                    self.enc_accum += ENC_STEPS_PER_DETENT
                    emit_dirs.append(-1)

        for d in emit_dirs:
            self._on_rotate(d)

    def _on_rotate(self, direction):
        if not self.power_on:
            return

        if self.ui_mode in ("normal", "browse"):
            active_list = self._active_station_list()
            if self.ui_mode == "normal":
                self.browse_idx = self.current_web_idx if self.source_mode == "webradio" else self.current_station_idx
                if active_list and self.browse_idx >= len(active_list):
                    self.browse_idx = 0
                self.ui_mode = "browse"
            if active_list:
                self.browse_idx = (self.browse_idx + direction) % len(active_list)
            self.browse_timeout = time.time() + 4.5

        elif self.ui_mode == "menu":
            items = self._get_menu_items()
            self.menu_idx = (self.menu_idx + direction) % len(items)

        elif self.ui_mode == "station_info":
            pages_len = len(self._get_info_pages())
            self.info_page_idx = (self.info_page_idx + direction) % max(1, pages_len)
            self.dls_scroll_pos = 0

        elif self.ui_mode == "edit_brightness":
            self.brightness = max(5, min(100, self.brightness + direction * 5))
            self.pwm_brightness.set_percent(self.brightness)

        elif self.ui_mode == "wifi_menu":
            self.wifi_menu_idx = (self.wifi_menu_idx + direction) % len(self.wifi_menu_items)

        elif self.ui_mode == "wifi_status":
            self.wifi_status_page_idx = (self.wifi_status_page_idx + direction) % 3
            self.dls_scroll_pos = 0

        elif self.ui_mode == "wifi_list" and self.wifi_networks:
            self.wifi_list_idx = (self.wifi_list_idx + direction) % len(self.wifi_networks)
            self.dls_scroll_pos = 0

        elif self.ui_mode == "wifi_key":
            self.wifi_char_idx = (self.wifi_char_idx + direction) % len(WIFI_KEY_TOKENS)

    def _on_encoder_push(self):
        if not self.power_on:
            self._set_power(True)
            return

        if self.ui_mode == "normal":
            self.show_dab_time = not self.show_dab_time
            if self.show_dab_time and self.source_mode == "dab":
                threading.Thread(target=self._fetch_status, daemon=True).start()
            return

        if self.ui_mode == "browse":
            if self.source_mode == "webradio":
                if self.web_stations and 0 <= self.browse_idx < len(self.web_stations):
                    self.current_web_idx = self.browse_idx
                    self._tune_web_station(self.web_stations[self.current_web_idx])
            else:
                if self.stations and 0 <= self.browse_idx < len(self.stations):
                    self.current_station_idx = self.browse_idx
                    self._tune_station(self.stations[self.current_station_idx])
            self.ui_mode = "normal"

        elif self.ui_mode == "menu":
            items = self._get_menu_items()
            sel = items[self.menu_idx % len(items)]
            if sel.startswith("Quelle:"):
                target = "webradio" if self.source_mode == "dab" else "dab"
                self._switch_source_mode(target)
                self.ui_mode = "normal"
            elif sel == "Senderinfo":
                self.info_page_idx = 0
                self.dls_scroll_pos = 0
                self.ui_mode = "station_info"
            elif sel == "Sendersuchlauf":
                self.dls_scroll_pos = 0
                self.ui_mode = "scan_confirm"
            elif sel == "Helligkeit":
                self.ui_mode = "edit_brightness"
            elif sel == "WLAN / WiFi":
                self._refresh_wifi_status()
                self.wifi_menu_idx = 0
                self.ui_mode = "wifi_menu"

        elif self.ui_mode == "scan_confirm":
            self.stations = []
            self.has_scanned_stations = False
            self.current_station_idx = 0
            self.browse_idx = 0
            self.live_station_name = ""
            self._ens_stable_sig = None
            self._ens_stable_since = 0.0
            self._save_state()
            self._start_dab_scan()

        elif self.ui_mode == "station_info":
            self.ui_mode = "menu"

        elif self.ui_mode == "edit_brightness":
            self._save_state()
            self._show_toast("GESPEICHERT", "Wert uebernommen", 1.0)
            self.ui_mode = "menu"

        elif self.ui_mode == "wifi_menu":
            if self.wifi_menu_idx == 0:
                self._refresh_wifi_status()
                self.wifi_status_page_idx = 0
                self.dls_scroll_pos = 0
                self.ui_mode = "wifi_status"
            elif self.wifi_menu_idx == 1:
                self._start_wifi_scan_async()
            elif self.wifi_menu_idx == 2:
                self._disconnect_wifi()

        elif self.ui_mode == "wifi_status":
            self.ui_mode = "wifi_menu"

        elif self.ui_mode == "wifi_list" and self.wifi_networks:
            net = self.wifi_networks[self.wifi_list_idx % len(self.wifi_networks)]
            self.wifi_target_net = net
            self.wifi_passphrase = ""
            if not net["secured"]:
                self._connect_wifi_async(net["ssid"], "", False)
            else:
                self.wifi_char_idx = WIFI_KEY_TOKENS.index("a")
                self.ui_mode = "wifi_key"

        elif self.ui_mode == "wifi_key":
            tok = WIFI_KEY_TOKENS[self.wifi_char_idx]
            if tok == "[OK]":
                self._connect_wifi_async(
                    self.wifi_target_net["ssid"],
                    self.wifi_passphrase,
                    self.wifi_target_net.get("secured", True),
                )
            elif tok == "[<-]":
                self.wifi_passphrase = self.wifi_passphrase[:-1]
            elif tok == "[CL]":
                self.wifi_passphrase = ""
            else:
                self.wifi_passphrase += tok

    # ------------------------------------------
    # 3x3 MATRIX SCAN & TASTEN POLLING
    # ------------------------------------------
    def _scan_matrix(self):
        pressed_keys = set()
        for r_pin in MATRIX_ROWS:
            # Nur aktive Zeile kurz als Output LOW treiben (verhindert Kurzschluss!)
            GPIO.setup(r_pin, GPIO.OUT)
            GPIO.output(r_pin, GPIO.LOW)
            time.sleep(0.0001)
            for c_pin in MATRIX_COLS:
                if GPIO.input(c_pin) == GPIO.LOW:
                    key_name = MATRIX_KEYMAP.get((r_pin, c_pin))
                    if key_name:
                        pressed_keys.add(key_name)
            # Zeile sofort wieder hochohmig (Hi-Z Input) schalten
            GPIO.setup(r_pin, GPIO.IN, pull_up_down=GPIO.PUD_UP)

        return pressed_keys

    def _poll_buttons(self):
        now = time.time()
        active_keys = self._scan_matrix()

        for name in ALL_LOGICAL_KEYS:
            pressed = (name in active_keys)
            if pressed:
                if name not in self.btn_press_start:
                    self.btn_press_start[name] = now
                    self.btn_long_handled[name] = False
                else:
                    # Prüfe Langdruck für Favorit I, II, III (>= 1.2s) - außer bei WLAN-Key-Eingabe
                    if (
                        self.power_on
                        and self.ui_mode != "wifi_key"
                        and name in ("FAV1", "FAV2", "FAV3")
                        and not self.btn_long_handled[name]
                    ):
                        if (now - self.btn_press_start[name]) >= LONG_PRESS_SEC:
                            self.btn_long_handled[name] = True
                            slot = name[-1]
                            self._save_favorite(slot)
                    # Prüfe Langdruck auf REPLY (>= 1.2s) -> Direkter Quellenwechsel DAB+ <-> Webradio
                    elif (
                        self.power_on
                        and name == "REPLY"
                        and self.ui_mode not in ("wifi_key", "scanning", "wifi_scanning", "wifi_connecting")
                        and not self.btn_long_handled[name]
                    ):
                        if (now - self.btn_press_start[name]) >= LONG_PRESS_SEC:
                            self.btn_long_handled[name] = True
                            target = "webradio" if self.source_mode == "dab" else "dab"
                            self._switch_source_mode(target)
                            self.ui_mode = "normal"
            else:
                if name in self.btn_press_start:
                    # Taste wurde losgelassen
                    if not self.btn_long_handled.get(name, False):
                        if (now - self.btn_press_start[name]) >= 0.04:
                            self._on_short_press(name)
                    del self.btn_press_start[name]

    def _on_short_press(self, name):
        if name == "POWER":
            self._set_power(not self.power_on)
            return
        if not self.power_on:
            return

        if name == "ENC_BTN":
            self._on_encoder_push()
        elif name == "REPLY":
            if self.ui_mode in (
                "menu",
                "station_info",
                "edit_brightness",
                "scan_confirm",
                "wifi_menu",
                "wifi_status",
                "wifi_scanning",
                "wifi_list",
                "wifi_key",
                "wifi_connecting",
            ):
                self.ui_mode = "normal"
            else:
                self.ui_mode = "menu"
                self.menu_idx = 0
        elif name == "BACK":
            if self.ui_mode == "edit_brightness":
                self._save_state()
                self.ui_mode = "menu"
            elif self.ui_mode in ("station_info", "wifi_menu", "scan_confirm"):
                self.ui_mode = "menu"
            elif self.ui_mode in ("wifi_status", "wifi_list", "wifi_scanning"):
                self.ui_mode = "wifi_menu"
            elif self.ui_mode == "wifi_key":
                if len(self.wifi_passphrase) > 0:
                    self.wifi_passphrase = self.wifi_passphrase[:-1]
                else:
                    self.ui_mode = "wifi_list"
            else:
                self.show_dab_time = False
                self.ui_mode = "normal"
        elif name in ("FAV1", "FAV2", "FAV3"):
            if self.ui_mode == "wifi_key":
                idx_a = WIFI_KEY_TOKENS.index("a")
                idx_upper = WIFI_KEY_TOKENS.index("A")
                idx_0 = WIFI_KEY_TOKENS.index("0")
                idx_sym = WIFI_KEY_TOKENS.index("!")
                if name == "FAV1":
                    self.wifi_char_idx = idx_upper if idx_a <= self.wifi_char_idx < idx_upper else idx_a
                elif name == "FAV2":
                    self.wifi_char_idx = idx_sym if idx_0 <= self.wifi_char_idx < idx_sym else idx_0
                elif name == "FAV3":
                    self.wifi_char_idx = 0  # [OK] Verbinden
            else:
                self._load_favorite(name[-1])

    def _ensure_independent_bridge_unit(self):
        """Stellt sicher, dass ipdio-bridge.service beim Stoppen von AbracaDABra im Standby weiterlaeuft."""
        unit_path = "/etc/systemd/system/ipdio-bridge.service"
        try:
            if os.path.exists(unit_path):
                with open(unit_path, "r", encoding="utf-8") as f:
                    content = f.read()
                if "Requires=abracadabra.service" in content:
                    updated = content.replace("Requires=abracadabra.service", "Wants=abracadabra.service")
                    with open(unit_path, "w", encoding="utf-8") as f:
                        f.write(updated)
                    self._run_cmd(["systemctl", "daemon-reload"], timeout=5)
                    logging.info("ipdio-bridge.service auf Wants=abracadabra.service umgestellt (Standby-Schutz).")
        except Exception as e:
            logging.warning(f"Konnte ipdio-bridge.service nicht pruefen: {e}")

    def _wait_for_network(self, timeout_sec=15.0):
        """Wartet beim Coldboot kurz auf eine fertige Default-Route (WLAN/LAN), bevor mpv streamt."""
        deadline = time.monotonic() + timeout_sec
        while time.monotonic() < deadline:
            if not self.power_on or self.source_mode != "webradio":
                return False
            rc, out, _ = self._run_cmd(["ip", "route", "show", "default"], timeout=2)
            if rc == 0 and out.strip():
                return True
            time.sleep(0.5)
        return False

    def _apply_runtime_mode(self):
        """Synchronisiert Systemd-Dienste (raspdif, abracadabra, rtl-tcp-standby) & mpv zum aktuellen Modus."""
        if self.power_on and self.source_mode == "dab":
            self._dab_restore_pending = True

        def worker():
            with self._audio_lock:
                self._ensure_independent_bridge_unit()
                if not self.power_on:
                    self._dab_restore_pending = False
                    logging.info("Standby: Stoppe Audio (mpv, AbracaDABra, ISM-433 & raspdif) und starte rtl-tcp-standby.service")
                    self.ism_weather.stop_immediately()
                    self.mpv.stop()
                    self._run_cmd(["systemctl", "stop", ABRACADABRA_SERVICE], timeout=10)
                    for legacy in ("dabstream.service", "abracadabra-spdif.service"):
                        _, out, _ = self._run_cmd(["systemctl", "is-active", legacy], timeout=2)
                        if out.strip() in ("active", "activating"):
                            self._run_cmd(["systemctl", "stop", legacy], timeout=8)
                    self._run_cmd(["systemctl", "stop", RASPDIF_SERVICE], timeout=8)
                    self._run_cmd(["systemctl", "start", RTL_TCP_SERVICE], timeout=8)
                    self._poll_rtl_tcp_status()
                    return

                # Aktiv (DAB+ oder Webradio): RTL-TCP stoppen & bei DAB+ ISM-433 sofort abbrechen!
                if self.source_mode != "webradio":
                    self.ism_weather.stop_immediately()
                self._run_cmd(["systemctl", "stop", RTL_TCP_SERVICE], timeout=8)
                self.rtl_tcp_active = False
                self.rtl_tcp_client_ip = ""

                _, r_out, _ = self._run_cmd(["systemctl", "is-active", RASPDIF_SERVICE], timeout=2)
                if r_out.strip() != "active":
                    logging.info("Starte raspdif.service vor Audioausgabe (S/PDIF Auto-Rate)...")
                    self._run_cmd(["systemctl", "start", RASPDIF_SERVICE], timeout=8)
                    time.sleep(0.35)

                if self.source_mode == "webradio":
                    self._dab_restore_pending = False
                    logging.info("Modus WEBRADIO: Stoppe AbracaDABra, starte mpv (S/PDIF Auto-Rate)")
                    self._run_cmd(["systemctl", "stop", ABRACADABRA_SERVICE], timeout=10)
                    time.sleep(0.25)
                    # RTL-SDR ist jetzt frei -> periodischen 433-MHz-Wetterscan (3 Min / 20 Min Pause) freigeben
                    self.ism_weather.set_enabled(True)
                    if self.current_web_station is None and self.web_stations:
                        self.current_web_idx = 0
                        self.current_web_station = dict(self.web_stations[0])
                    if isinstance(self.current_web_station, dict) and self.current_web_station.get("url"):
                        target_url = self.current_web_station["url"]
                        self.web_status["buffering"] = True
                        self.web_status["playing"] = False
                        self._wait_for_network(timeout_sec=15.0)
                        if not self.power_on or self.source_mode != "webradio":
                            return
                        self._refresh_wifi_status()
                        offset_lvl = self._resolve_web_station_offset(self.current_web_station)
                        self.current_web_station["volOffset"] = offset_lvl
                        self.mpv.play(target_url, gain_db=VOL_OFFSET_DB[offset_lvl])

                        def retry_if_idle(u=target_url):
                            for attempt in range(2):
                                for _ in range(16):
                                    time.sleep(0.25)
                                    if not self.power_on or self.source_mode != "webradio":
                                        return
                                    if not isinstance(self.current_web_station, dict) or self.current_web_station.get("url") != u:
                                        return
                                st_mpv = self.mpv.get_status()
                                if st_mpv.get("playing") or st_mpv.get("buffering"):
                                    return
                                with self._audio_lock:
                                    if not self.power_on or self.source_mode != "webradio":
                                        return
                                    if not isinstance(self.current_web_station, dict) or self.current_web_station.get("url") != u:
                                        return
                                    lvl = self._resolve_web_station_offset(self.current_web_station)
                                    logging.info(
                                        f"Webradio Coldboot-Retry ({attempt + 2}/3) fuer {self.current_web_station.get('name', u)}"
                                    )
                                    self.mpv.play(u, gain_db=VOL_OFFSET_DB[lvl])

                        threading.Thread(target=retry_if_idle, daemon=True).start()
                    return

                # Modus DAB+
                self.ism_weather.stop_immediately()
                try:
                    logging.info("Modus DAB+: Stoppe mpv, starte abracadabra.service (S/PDIF 100%)")
                    self.mpv.stop()
                    saved = dict(self.standby_station) if isinstance(self.standby_station, dict) else None
                    saved_ch = str(saved.get("channel") or "").strip().upper() if saved else ""
                    saved_sid = self._norm_sid(saved.get("sid") or saved.get("id")) if saved else ""
                    saved_name = str(saved.get("name") or "").strip() if saved else ""
                    if saved_name:
                        self.live_station_name = saved_name
                        self._tuning_hold_until = time.time() + 14.0

                    self._run_cmd(["systemctl", "start", ABRACADABRA_SERVICE], timeout=10)
                    ready_status = None
                    for _ in range(30):
                        if not self.power_on or self.source_mode != "dab":
                            return
                        st = self._send_api("status", method="GET", timeout=1.0)
                        if isinstance(st, dict) and st.get("deviceReady"):
                            ready_status = st
                            cur_ch = str(st.get("channel") or "").strip().upper()
                            # Wenn ein anderer Zielkanal gespeichert ist, nicht erst auf Services des Startkanals warten
                            if saved_ch and cur_ch != saved_ch:
                                break
                            if st.get("services"):
                                break
                        time.sleep(0.5)

                    if not self.power_on or self.source_mode != "dab":
                        return

                    if saved and (saved_sid or saved_name) and isinstance(ready_status, dict):
                        cur = ready_status.get("current") or {}
                        cur_sid = self._norm_sid(cur.get("sid"))
                        cur_label = (cur.get("label") or "").strip().lower()
                        cur_ch = str(ready_status.get("channel") or "").strip().upper()
                        needs_tune = (
                            (saved_ch and cur_ch != saved_ch)
                            or (saved_sid and (not cur_sid or cur_sid != saved_sid))
                            or (saved_name and cur_label and cur_label != saved_name.lower())
                        )
                        if needs_tune:
                            logging.info(
                                f"Stelle letzten DAB+ Sender wieder her: {saved_name or saved_sid} (Kanal {saved_ch or '--'})"
                            )
                            self._tune_seq += 1
                            self._tune_station_sync(saved, tune_seq=self._tune_seq, verify_after_boot=True)
                    self._fetch_status()
                finally:
                    self._dab_restore_pending = False

        threading.Thread(target=worker, daemon=True).start()

    def _snapshot_dab_station(self):
        # Zuerst direkt den echten Live-Zustand von AbracaDABra abfragen (deckt auch WebUI-Wechsel ab)
        live = self._send_api("status", method="GET", timeout=0.8)
        if isinstance(live, dict):
            cur = live.get("current") or {}
            cur_sid = cur.get("sid")
            cur_ch = str(live.get("channel") or "").strip().upper()
            cur_label = str(cur.get("label") or cur.get("name") or "").strip()
            if cur_sid and cur_ch:
                self.standby_station = {
                    "id": cur_sid,
                    "sid": cur_sid,
                    "scids": int(cur.get("scids") or 0),
                    "name": cur_label or self.live_station_name or str(cur_sid),
                    "channel": cur_ch,
                }
                return
        if isinstance(self.standby_station, dict) and self.standby_station.get("sid") and self.standby_station.get("channel"):
            return
        if self.stations and 0 <= self.current_station_idx < len(self.stations):
            self.standby_station = dict(self.stations[self.current_station_idx])
        elif self.live_station_name:
            self.standby_station = {
                "name": self.live_station_name,
                "channel": self.station_info.get("channel"),
                "sid": self.station_info.get("sid"),
                "scids": 0,
            }

    def _set_power(self, on, force_mode=None):
        on = bool(on)
        self._power_transition = True
        try:
            if on:
                if force_mode in ("dab", "webradio"):
                    self.source_mode = force_mode
                self.power_on = True
                self.pwm_brightness.set_percent(self.brightness)
                self.lcd.reinit()
                self.ui_mode = "normal"
                self.show_dab_time = False
                self.dls_scroll_pos = 0
                self._save_state()
                self._apply_runtime_mode()
                lbl = "WEBRADIO AKTIV" if self.source_mode == "webradio" else "DAB+ S/PDIF 100%"
                self._show_toast("dnt IPdio mini", lbl, 1.8)
            else:
                if self.source_mode == "dab":
                    self._snapshot_dab_station()
                self.power_on = False
                self._save_state()
                self.show_dab_time = False
                self.dab_time_str = ""
                self.ui_mode = "normal"
                self.lcd.write_line("   STANDBY...   ", 0)
                self.lcd.write_line("                ", 1)
                time.sleep(0.45)
                self.pwm_brightness.set_percent(0)
                self.lcd.clear()
                self._apply_runtime_mode()
        finally:
            self._power_transition = False

    def _switch_source_mode(self, target_mode):
        if target_mode not in ("dab", "webradio"):
            return
        if not self.power_on:
            self._set_power(True, force_mode=target_mode)
            return
        if self.source_mode == target_mode:
            return
        if self.source_mode == "dab":
            self._snapshot_dab_station()
        self.source_mode = target_mode
        self.ui_mode = "normal"
        self.show_dab_time = False
        self.dls_scroll_pos = 0
        self._save_state()
        self._apply_runtime_mode()
        self._show_toast(
            "QUELLE GEWECHSELT",
            "Webradio" if target_mode == "webradio" else "DAB+ Radio",
            1.6,
        )

    def _tune_web_station(self, station):
        if not isinstance(station, dict) or not station.get("url"):
            return
        offset_lvl = self._resolve_web_station_offset(station)
        gain_db = VOL_OFFSET_DB[offset_lvl]
        logging.info(f"Wechsle Webradio-Sender: {station.get('name', station['url'])} (Offset {offset_lvl} / {gain_db} dB)")
        self.current_web_station = dict(station)
        self.current_web_station["volOffset"] = offset_lvl
        for idx, wst in enumerate(self.web_stations):
            if wst.get("id") == station.get("id") or wst.get("url") == station.get("url"):
                self.current_web_idx = idx
                break
        self.web_status["icy_title"] = ""
        self.web_status["buffering"] = True
        self.web_status["playing"] = False
        self.dls_scroll_pos = 0
        self._save_state()

        if not self.power_on or self.source_mode != "webradio":
            self._set_power(True, force_mode="webradio")
            return

        def worker():
            with self._audio_lock:
                if self.power_on and self.source_mode == "webradio":
                    self.mpv.play(station["url"], gain_db=gain_db)

        threading.Thread(target=worker, daemon=True).start()

    def _poll_rtl_tcp_status(self):
        _, act_out, _ = self._run_cmd(["systemctl", "is-active", RTL_TCP_SERVICE], timeout=2)
        self.rtl_tcp_active = (act_out.strip() == "active")
        client_ip = ""
        if self.rtl_tcp_active:
            rc, out, _ = self._run_cmd(
                ["ss", "-Htn", "state", "established", "sport", "=", f":{RTL_TCP_PORT}"],
                timeout=2,
            )
            if rc == 0 and out:
                port_suffix = f":{RTL_TCP_PORT}"
                for line in out.splitlines():
                    parts = line.split()
                    peer = ""
                    # Bei 'ss -Htn state established' fehlt die State-Spalte (4 statt 5 Spalten)!
                    # Deshalb robust die Spalte hinter Local:1234 als Peer nehmen.
                    for i, tok in enumerate(parts):
                        if tok.endswith(port_suffix) and i + 1 < len(parts):
                            peer = parts[i + 1]
                            break
                    if not peer and len(parts) >= 4:
                        peer = parts[3]
                    if peer:
                        # IPv6-mapped IPv4 ([::ffff:192.168.x.x]:port) oder IPv4:port bereinigen
                        host = peer.rsplit(":", 1)[0].strip("[]")
                        if host.startswith("::ffff:"):
                            host = host[7:]
                        if host:
                            client_ip = host
                            break
        self.rtl_tcp_client_ip = client_ip

    def _save_favorite(self, slot):
        if not self.power_on:
            return
        roman = {"1": "I", "2": "II", "3": "III"}[slot]
        if self.source_mode == "webradio":
            st = self.current_web_station
            if not st and self.web_stations and 0 <= self.current_web_idx < len(self.web_stations):
                st = self.web_stations[self.current_web_idx]
            if not st:
                return
            self.favorites_web[slot] = dict(st)
            self._save_state()
            logging.info(f"Webradio Favorit {roman} gespeichert: {st['name']}")
            self._show_toast(f"WEB FAV {roman} GESP.", st["name"], 2.0)
            return

        if not self.stations:
            return
        st = self.stations[self.current_station_idx]
        self.favorites_dab[slot] = st
        self._save_state()
        logging.info(f"DAB+ Favorit {roman} gespeichert: {st['name']}")
        self._show_toast(f"FAV {roman} GESPEICHERT", st["name"], 2.0)

    def _load_favorite(self, slot):
        roman = {"1": "I", "2": "II", "3": "III"}[slot]
        if self.source_mode == "webradio":
            fav = self.favorites_web.get(slot)
            if not fav:
                self._show_toast(f"WEB FAV {roman} LEER", "Lang druecken=Sp.", 1.8)
                return
            self._tune_web_station(fav)
            self.ui_mode = "normal"
            self._show_toast(f"WEB FAVORIT {roman}", fav["name"], 1.4)
            return

        fav = self.favorites_dab.get(slot)
        if not fav:
            self._show_toast(f"FAVORIT {roman} LEER", "Lang druecken=Sp.", 1.8)
            return
        for idx, st in enumerate(self.stations):
            if st["id"] == fav.get("id") or st["name"] == fav.get("name"):
                self.current_station_idx = idx
                break
        self._tune_station(fav)
        self.ui_mode = "normal"
        self._show_toast(f"FAVORIT {roman}", fav["name"], 1.4)

    # ------------------------------------------
    # LOKALER CONTROL-SERVER FUER PORT-80 GATEWAY
    # ------------------------------------------
    def _build_gateway_status(self):
        last_name = ""
        if self.source_mode == "webradio":
            if isinstance(self.current_web_station, dict):
                last_name = self.current_web_station.get("name") or ""
        else:
            if self.live_station_name:
                last_name = self.live_station_name
            elif isinstance(self.standby_station, dict) and self.standby_station.get("name"):
                last_name = self.standby_station["name"]
            elif self.stations and 0 <= self.current_station_idx < len(self.stations):
                last_name = self.stations[self.current_station_idx].get("name") or ""

        return {
            "powerOn": self.power_on,
            "mode": self.source_mode,
            "lastMode": self.source_mode,
            "lastStationName": last_name,
            "brightness": self.brightness,
            "ip": self.wifi_status.get("ip", "--"),
            "rtlTcp": {
                "active": self.rtl_tcp_active,
                "port": RTL_TCP_PORT,
                "clientIp": self.rtl_tcp_client_ip,
            },
            "webradio": {
                "playing": self.web_status.get("playing", False),
                "buffering": self.web_status.get("buffering", False),
                "icyTitle": self.web_status.get("icy_title", ""),
                "codec": self.web_status.get("codec", ""),
                "bitrate": self.web_status.get("bitrate", 0),
                "sampleRate": self.web_status.get("sample_rate", ""),
                "outSampleRate": self.web_status.get("out_sample_rate", 0),
                "outRateLabel": self.web_status.get("out_rate_label", ""),
                "outBitDepth": self.web_status.get("out_bit_depth", 0),
                "gainDb": VOL_OFFSET_DB[self._resolve_web_station_offset(self.current_web_station)],
                "current": self.current_web_station,
                "stations": self.web_stations,
                "favorites": self.favorites_web,
            },
            "ismWeather": self.ism_weather.get_status(),
        }

    def _handle_web_stations_cmd(self, payload):
        action = payload.get("action")
        if action == "add":
            st = payload.get("station") or {}
            name = str(st.get("name") or "").strip()[:64]
            url = str(st.get("url") or "").strip()
            if not name or not url.startswith(("http://", "https://")):
                return {"ok": False, "error": "invalid_station"}
            for existing in self.web_stations:
                if existing.get("url") == url:
                    return {"ok": True, "station": existing}
            new_item = {
                "id": str(st.get("id") or uuid.uuid4().hex[:12]),
                "name": name,
                "url": url,
                "favicon": str(st.get("favicon") or "").strip(),
                "country": str(st.get("country") or "").strip().upper()[:8],
                "tags": str(st.get("tags") or "").strip()[:64],
                "codec": str(st.get("codec") or "").strip().upper()[:16],
                "bitrate": int(st.get("bitrate") or 0),
                "volOffset": _clamp_vol_offset(st.get("volOffset", 0)),
            }
            self.web_stations.append(new_item)
            self._save_web_stations()
            return {"ok": True, "station": new_item}

        if action == "set_offset":
            sid = payload.get("id")
            lvl = _clamp_vol_offset(payload.get("volOffset", 0))
            updated = None
            for s in self.web_stations:
                if s.get("id") == sid:
                    s["volOffset"] = lvl
                    updated = s
                    break
            if updated is None:
                return {"ok": False, "error": "station_not_found"}
            fav_changed = False
            for slot in ("1", "2", "3"):
                fav = self.favorites_web.get(slot)
                if isinstance(fav, dict) and (fav.get("id") == sid or fav.get("url") == updated.get("url")):
                    fav["volOffset"] = lvl
                    fav_changed = True
            self._save_web_stations()
            live_applied = False
            cur = self.current_web_station
            is_current = isinstance(cur, dict) and (cur.get("id") == sid or cur.get("url") == updated.get("url"))
            if is_current:
                cur["volOffset"] = lvl
                if self.power_on and self.source_mode == "webradio":
                    db_val = VOL_OFFSET_DB[lvl]
                    threading.Thread(target=self.mpv.set_gain_db, args=(db_val,), daemon=True).start()
                    live_applied = True
            if fav_changed or is_current:
                self._save_state()
            logging.info(
                f"Volume-Offset fuer '{updated.get('name')}' -> Stufe {lvl} ({VOL_OFFSET_DB[lvl]} dB, live={live_applied})"
            )
            return {
                "ok": True,
                "station": updated,
                "volOffset": lvl,
                "gainDb": VOL_OFFSET_DB[lvl],
                "liveApplied": live_applied,
            }

        if action == "delete":
            sid = payload.get("id")
            self.web_stations = [s for s in self.web_stations if s.get("id") != sid]
            for slot in ("1", "2", "3"):
                if self.favorites_web.get(slot) and self.favorites_web[slot].get("id") == sid:
                    self.favorites_web[slot] = None
            if self.current_web_idx >= len(self.web_stations):
                self.current_web_idx = max(0, len(self.web_stations) - 1)
            self._save_web_stations()
            self._save_state()
            return {"ok": True}

        if action == "edit":
            sid = payload.get("id")
            target = next((s for s in self.web_stations if s.get("id") == sid), None)
            if target is None:
                return {"ok": False, "error": "station_not_found"}
            raw_name = payload.get("name")
            name = str(raw_name if raw_name is not None else target.get("name") or "").strip()[:64]
            url = str(payload.get("url") if payload.get("url") is not None else target.get("url") or "").strip()
            raw_fav = payload.get("favicon")
            favicon = str(raw_fav if raw_fav is not None else target.get("favicon") or "").strip()
            if not name or not url.startswith(("http://", "https://")):
                return {"ok": False, "error": "invalid_station"}
            if favicon and not favicon.startswith(("http://", "https://")):
                return {"ok": False, "error": "invalid_favicon"}

            old_url = target.get("url") or ""
            url_changed = (url != old_url)
            target["name"] = name
            target["url"] = url
            target["favicon"] = favicon

            fav_changed = False
            for slot in ("1", "2", "3"):
                fav = self.favorites_web.get(slot)
                if isinstance(fav, dict) and (fav.get("id") == sid or (old_url and fav.get("url") == old_url)):
                    fav["name"] = name
                    fav["url"] = url
                    fav["favicon"] = favicon
                    fav_changed = True

            self._save_web_stations()
            cur = self.current_web_station
            is_current = isinstance(cur, dict) and (cur.get("id") == sid or (old_url and cur.get("url") == old_url))
            retuned = False
            if is_current:
                cur["name"] = name
                cur["url"] = url
                cur["favicon"] = favicon
                self._save_state()
                if url_changed and self.power_on and self.source_mode == "webradio":
                    gain_db = VOL_OFFSET_DB[self._resolve_web_station_offset(cur)]
                    self.web_status["buffering"] = True
                    self.web_status["playing"] = False
                    self.web_status["icy_title"] = ""

                    def _retune(new_u=url, g=gain_db):
                        with self._audio_lock:
                            if self.power_on and self.source_mode == "webradio":
                                self.mpv.play(new_u, gain_db=g)

                    threading.Thread(target=_retune, daemon=True).start()
                    retuned = True
            elif fav_changed:
                self._save_state()

            logging.info(f"Webradio-Sender bearbeitet: '{name}' (url_changed={url_changed}, retuned={retuned})")
            return {"ok": True, "station": target, "retuned": retuned}

        if action == "reorder":
            sid = payload.get("id")
            if sid is not None and payload.get("toIndex") is not None:
                idx = next((i for i, s in enumerate(self.web_stations) if s.get("id") == sid), None)
                if idx is None:
                    return {"ok": False, "error": "station_not_found"}
                new_idx = max(0, min(len(self.web_stations) - 1, int(payload.get("toIndex"))))
                if new_idx != idx:
                    item = self.web_stations.pop(idx)
                    self.web_stations.insert(new_idx, item)
            elif isinstance(payload.get("ids"), list):
                by_id = {s.get("id"): s for s in self.web_stations}
                ordered = [by_id[i] for i in payload["ids"] if i in by_id]
                seen = {s.get("id") for s in ordered}
                ordered.extend([s for s in self.web_stations if s.get("id") not in seen])
                self.web_stations = ordered
            else:
                return {"ok": False, "error": "invalid_reorder"}

            cur = self.current_web_station
            if isinstance(cur, dict):
                for i, s in enumerate(self.web_stations):
                    if (cur.get("id") and s.get("id") == cur.get("id")) or (cur.get("url") and s.get("url") == cur.get("url")):
                        self.current_web_idx = i
                        break
            self._save_web_stations()
            return {"ok": True, "stations": self.web_stations}

        if action == "move":
            sid = payload.get("id")
            delta = int(payload.get("delta") or 0)
            idx = next((i for i, s in enumerate(self.web_stations) if s.get("id") == sid), None)
            if idx is not None:
                new_idx = max(0, min(len(self.web_stations) - 1, idx + delta))
                if new_idx != idx:
                    item = self.web_stations.pop(idx)
                    self.web_stations.insert(new_idx, item)
                    cur = self.current_web_station
                    if isinstance(cur, dict):
                        for i, s in enumerate(self.web_stations):
                            if (cur.get("id") and s.get("id") == cur.get("id")) or (cur.get("url") and s.get("url") == cur.get("url")):
                                self.current_web_idx = i
                                break
                    self._save_web_stations()
            return {"ok": True}

        return {"ok": False, "error": "unknown_action"}

    def _start_control_server(self):
        ctrl = self

        class ControlHandler(BaseHTTPRequestHandler):
            def log_message(self, fmt, *args):
                pass

            def _send_json(self, obj, status=200):
                raw = json.dumps(obj, ensure_ascii=False).encode("utf-8")
                self.send_response(status)
                self.send_header("Content-Type", "application/json; charset=utf-8")
                self.send_header("Content-Length", str(len(raw)))
                self.end_headers()
                self.wfile.write(raw)

            def _read_json(self):
                length = int(self.headers.get("Content-Length") or 0)
                if length <= 0:
                    return {}
                try:
                    return json.loads(self.rfile.read(length).decode("utf-8"))
                except Exception:
                    return {}

            def do_GET(self):
                if self.path == "/status":
                    self._send_json(ctrl._build_gateway_status())
                else:
                    self._send_json({"ok": False, "error": "not_found"}, 404)

            def do_POST(self):
                body = self._read_json()
                if self.path == "/power":
                    if "powerOn" in body:
                        ctrl._set_power(bool(body["powerOn"]))
                    else:
                        ctrl._set_power(not ctrl.power_on)
                    self._send_json({"ok": True, "powerOn": ctrl.power_on, "mode": ctrl.source_mode})
                elif self.path == "/mode":
                    mode = str(body.get("mode") or "").lower()
                    if mode == "standby":
                        ctrl._set_power(False)
                    elif mode in ("dab", "webradio"):
                        ctrl._switch_source_mode(mode)
                    else:
                        self._send_json({"ok": False, "error": "invalid_mode"}, 400)
                        return
                    self._send_json({"ok": True, "powerOn": ctrl.power_on, "mode": ctrl.source_mode})
                elif self.path == "/webradio/tune":
                    sid = body.get("id")
                    st = next((s for s in ctrl.web_stations if s.get("id") == sid), None) if sid else None
                    if not st and body.get("url"):
                        st = {
                            "id": sid or f"tmp_{uuid.uuid4().hex[:8]}",
                            "name": str(body.get("name") or "Webradio")[:64],
                            "url": str(body.get("url")),
                            "favicon": str(body.get("favicon") or ""),
                            "country": str(body.get("country") or ""),
                            "codec": str(body.get("codec") or ""),
                            "bitrate": int(body.get("bitrate") or 0),
                            "volOffset": _clamp_vol_offset(body.get("volOffset", 0)),
                        }
                    if not st:
                        self._send_json({"ok": False, "error": "station_not_found"}, 404)
                        return
                    ctrl._tune_web_station(st)
                    self._send_json({"ok": True, "current": ctrl.current_web_station})
                elif self.path == "/webradio/stations":
                    self._send_json(ctrl._handle_web_stations_cmd(body))
                elif self.path == "/webradio/favorite":
                    slot = str(body.get("slot") or "")
                    if slot not in ("1", "2", "3"):
                        self._send_json({"ok": False, "error": "invalid_slot"}, 400)
                        return
                    sid = body.get("id")
                    if sid is None:
                        ctrl.favorites_web[slot] = None
                    else:
                        st = next((s for s in ctrl.web_stations if s.get("id") == sid), None)
                        if not st:
                            self._send_json({"ok": False, "error": "station_not_found"}, 404)
                            return
                        ctrl.favorites_web[slot] = dict(st)
                    ctrl._save_state()
                    self._send_json({"ok": True, "favorites": ctrl.favorites_web})
                else:
                    self._send_json({"ok": False, "error": "not_found"}, 404)

        try:
            srv = ThreadingHTTPServer((CONTROL_HTTP_HOST, CONTROL_HTTP_PORT), ControlHandler)
            threading.Thread(target=srv.serve_forever, daemon=True).start()
            logging.info(f"Control-API aktiv auf http://{CONTROL_HTTP_HOST}:{CONTROL_HTTP_PORT}")
        except Exception as e:
            logging.error(f"Control-API konnte nicht gestartet werden: {e}")

    # ------------------------------------------
    # ABRACADABRA WEBIF REST API (KejPi CLI)
    # ------------------------------------------
    def _send_api(self, endpoint, payload=None, method="POST", timeout=2.0):
        try:
            data = json.dumps(payload or {}).encode("utf-8") if method == "POST" else None
            headers = {"Content-Type": "application/json"} if method == "POST" else {}
            req = urllib.request.Request(
                f"{ABRACADABRA_API_URL}/{endpoint}",
                data=data,
                headers=headers,
                method=method,
            )
            with urllib.request.urlopen(req, timeout=timeout) as resp:
                return json.loads(resp.read().decode())
        except Exception as e:
            logging.debug(f"AbracaDABra API ({endpoint}): {e}")
            return None

    def _tune_station_sync(self, station, tune_seq=None, verify_after_boot=False):
        """Synchrones, verifiziertes DAB+ Tuning (live Kanalcheck -> /api/tune -> warten auf FIC/services -> /api/service -> pruefen)."""
        if not isinstance(station, dict):
            return False
        target_ch = str(station.get("channel") or "").strip().upper()
        raw_sid = station.get("sid") or station.get("id")
        target_sid_norm = self._norm_sid(raw_sid)
        target_scids = int(station.get("scids") or 0)
        target_name = str(station.get("name") or "").strip()
        if not target_sid_norm and not target_name:
            return False

        def aborted():
            if not self.power_on or self.source_mode != "dab":
                return True
            if tune_seq is not None and tune_seq != self._tune_seq:
                return True
            return False

        def find_matching_svc(st_obj):
            if not isinstance(st_obj, dict):
                return None
            svcs = st_obj.get("services")
            if not isinstance(svcs, list):
                return None
            for svc in svcs:
                s_sid = self._norm_sid(svc.get("sid") or svc.get("id"))
                s_scids = int(svc.get("scids") or 0)
                if target_sid_norm and s_sid == target_sid_norm and s_scids == target_scids:
                    return svc
            if target_name:
                t_low = target_name.lower()
                for svc in svcs:
                    lbl = str(svc.get("label") or svc.get("name") or "").strip().lower()
                    if lbl == t_low:
                        return svc
            return None

        self._tuning_hold_until = time.time() + 14.0
        live_st = self._send_api("status", method="GET", timeout=1.5)
        if aborted():
            return False
        live_ch = str(live_st.get("channel") or "").strip().upper() if isinstance(live_st, dict) else ""

        # 1. Kanal explizit tunen, falls AbracaDABra live auf anderem Kanal steht (nie auf lokalen Cache verlassen!)
        if target_ch and live_ch != target_ch:
            logging.info(f"DAB+ Kanalwechsel: '{live_ch or '--'}' -> '{target_ch}' fuer {target_name or target_sid_norm}")
            self.dab_time_str = ""
            tune_ok = False
            for _ in range(3):
                if aborted():
                    return False
                res = self._send_api("tune", {"channel": target_ch}, timeout=3.0)
                if res and res.get("ok"):
                    tune_ok = True
                    break
                time.sleep(0.5)
            if not tune_ok:
                logging.warning(f"DAB+ /api/tune fuer Kanal {target_ch} fehlgeschlagen")
            time.sleep(0.6)

        # 2. Aktiv auf FIC / Service-Liste des Zielkanals warten (bis max. ~11s)
        matched_svc = None
        deadline = time.monotonic() + 11.0
        while time.monotonic() < deadline:
            if aborted():
                return False
            st_obj = self._send_api("status", method="GET", timeout=1.5)
            if isinstance(st_obj, dict):
                st_ch = str(st_obj.get("channel") or "").strip().upper()
                if not target_ch or not st_ch or st_ch == target_ch:
                    svc = find_matching_svc(st_obj)
                    if svc is not None:
                        matched_svc = svc
                        break
            time.sleep(0.4)

        if aborted():
            return False

        req_sid = matched_svc.get("sid") if matched_svc else raw_sid
        req_scids = int(matched_svc.get("scids", target_scids)) if matched_svc else target_scids
        req_sid_norm = self._norm_sid(req_sid)

        # 3. Service explizit auswaehlen (erst sobald er im Ensemble bekannt ist)
        selected = False
        for _ in range(5):
            if aborted():
                return False
            res = self._send_api("service", {"sid": req_sid, "scids": req_scids}, timeout=2.0)
            if res and res.get("ok"):
                selected = True
                break
            time.sleep(0.6)

        # 4. Nach Boot/Moduswechsel verifizieren (faengt CLI-Startsender-Race ab)
        if verify_after_boot and not aborted():
            for _ in range(5):
                time.sleep(0.6)
                if aborted():
                    return False
                st_chk = self._send_api("status", method="GET", timeout=1.5)
                if not isinstance(st_chk, dict):
                    continue
                st_ch = str(st_chk.get("channel") or "").strip().upper()
                cur = st_chk.get("current") or {}
                cur_sid = self._norm_sid(cur.get("sid"))
                if target_ch and st_ch and st_ch != target_ch:
                    self._send_api("tune", {"channel": target_ch}, timeout=3.0)
                    time.sleep(1.2)
                    continue
                if cur_sid == req_sid_norm:
                    if st_chk.get("isPlaying") or cur.get("label"):
                        selected = True
                        break
                elif find_matching_svc(st_chk) is not None:
                    logging.info(f"DAB+ Re-Select nach Start-Race: {target_name or req_sid}")
                    self._send_api("service", {"sid": req_sid, "scids": req_scids}, timeout=2.0)

        self._tuning_hold_until = time.time() + 1.5
        return selected

    def _tune_station(self, station):
        logging.info(f"Wechsle Sender: {station['name']}")
        self.live_station_name = station["name"]
        self.standby_station = dict(station)
        self._save_state()
        self._tuning_hold_until = time.time() + 14.0
        self.current_dls = f"{station['name']} - Lade Radiotext..."
        self.dls_scroll_pos = 0
        self._tune_seq += 1
        seq = self._tune_seq

        threading.Thread(
            target=self._tune_station_sync,
            args=(dict(station), seq, False),
            daemon=True,
        ).start()

    def _start_dab_scan(self):
        logging.info("Starte DAB+ Sendersuchlauf ueber Band III...")
        self.ui_mode = "scanning"
        self.scan_progress = 0

        def worker():
            ch_data = self._send_api("channels", method="GET", timeout=2.0)
            channels = []
            if ch_data and isinstance(ch_data.get("channels"), list):
                for item in ch_data["channels"]:
                    if isinstance(item, dict) and item.get("channel"):
                        channels.append(item["channel"])
                    elif isinstance(item, str):
                        channels.append(item)
            if not channels:
                channels = ["5A", "5B", "5C", "5D", "6A", "6B", "6C", "6D", "7A", "7B", "7C", "7D", "8A", "8B", "8C", "8D", "9A", "9B", "9C", "9D", "10A", "10B", "10C", "10D", "11A", "11B", "11C", "11D", "12A", "12B", "12C", "12D"]

            found = {}
            total = max(1, len(channels))
            for idx, ch in enumerate(channels):
                if self.ui_mode != "scanning":
                    return
                self.scan_progress = int(((idx + 1) / total) * 100)
                self._send_api("tune", {"channel": ch}, timeout=2.0)
                time.sleep(1.3)
                status = self._send_api("status", method="GET", timeout=1.5)
                if status and int(status.get("syncLevel", 0)) > 0:
                    time.sleep(1.2)
                    status = self._send_api("status", method="GET", timeout=1.5) or status
                    for svc in status.get("services", []):
                        sid = svc.get("sid")
                        scids = int(svc.get("scids", 0))
                        label = (svc.get("label") or "").strip()
                        if sid and label:
                            key = f"{ch}:{sid}:{scids}"
                            found[key] = {
                                "id": sid,
                                "sid": sid,
                                "scids": scids,
                                "name": label,
                                "channel": ch,
                            }

            if found:
                self.stations = sorted(found.values(), key=lambda x: x["name"].lower())
                self.has_scanned_stations = True
                self.current_station_idx = 0
                self._save_state()
                self._tune_station(self.stations[0])
                self._show_toast("SUCHLAUF FERTIG", f"{len(self.stations)} Sender", 2.2)
            else:
                self.stations = []
                self.has_scanned_stations = False
                self.current_station_idx = 0
                self._save_state()
                self._show_toast("SUCHLAUF LEER", "0 Sender gef.", 2.2)
            self.scan_progress = 100
            self.ui_mode = "normal"

        threading.Thread(target=worker, daemon=True).start()

    def _fetch_status(self):
        self._sync_state_from_disk()
        try:
            with urllib.request.urlopen(f"{ABRACADABRA_API_URL}/status", timeout=0.8) as resp:
                data = json.loads(resp.read().decode())

                if "snr" in data and data["snr"] is not None:
                    self.snr_db = round(float(data["snr"]), 1)
                    self.station_info["snr"] = self.snr_db
                if data.get("channel"):
                    self.station_info["channel"] = data["channel"]
                if data.get("frequencyKHz"):
                    self.station_info["freq_mhz"] = round(float(data["frequencyKHz"]) / 1000.0, 3)

                dab_t = data.get("dabTime")
                if isinstance(dab_t, str) and dab_t.strip():
                    self.dab_time_str = dab_t.strip()[:16]
                elif isinstance(data.get("dabTimeIso"), str) and data["dabTimeIso"].strip():
                    iso = data["dabTimeIso"].strip()
                    if len(iso) >= 16 and iso[4] == "-" and iso[7] == "-" and iso[10] in ("T", " "):
                        self.dab_time_str = f"{iso[8:10]}.{iso[5:7]}.{iso[0:4]} {iso[11:16]}"
                    else:
                        self.dab_time_str = ""
                else:
                    self.dab_time_str = ""

                # KejPi AbracaDABra nested format
                ens = data.get("ensemble")
                if isinstance(ens, dict):
                    if ens.get("label"):
                        self.station_info["ensemble"] = ens["label"]
                    if ens.get("eid"):
                        self.station_info["eid"] = ens["eid"]
                elif isinstance(ens, str) and ens:
                    self.station_info["ensemble"] = ens

                cur = data.get("current")
                if isinstance(cur, dict):
                    if cur.get("dls"):
                        self.current_dls = cur["dls"]
                    elif cur.get("dlPlusTitle"):
                        artist = cur.get("dlPlusArtist", "")
                        self.current_dls = f"{artist} - {cur['dlPlusTitle']}" if artist else cur["dlPlusTitle"]
                    elif cur.get("playing") and time.time() >= self._tuning_hold_until:
                        self.current_dls = cur.get("label") or "DAB+ Radio"
                    if cur.get("sid"):
                        self.station_info["sid"] = str(cur["sid"]).replace("0x", "").upper()
                    audio = cur.get("audio")
                    if isinstance(audio, dict):
                        sr = audio.get("sampleRate")
                        st_lbl = "Stereo" if audio.get("stereo", True) else "Mono"
                        if sr:
                            self.station_info["sample_rate"] = f"{int(sr)//1000}kHz {st_lbl}"
                        if audio.get("sbr") and audio.get("parametricStereo"):
                            self.station_info["codec"] = "HE-AAC v2"
                        elif audio.get("sbr"):
                            self.station_info["codec"] = "HE-AAC v1"
                        elif audio.get("coding") == 1:
                            self.station_info["codec"] = "DAB+ (AAC-LC)"

                adv = data.get("advanced")
                tii_db_info = data.get("tiiDb") if isinstance(data.get("tiiDb"), dict) else {}
                if isinstance(adv, dict):
                    if adv.get("rfLevel") is not None:
                        self.station_info["rf_level"] = round(float(adv["rfLevel"]), 1)
                    if adv.get("subChId") is not None:
                        self.station_info["scid"] = adv["subChId"]
                    if adv.get("bitRate") is not None:
                        self.station_info["bitrate"] = adv["bitRate"]
                    if adv.get("protection"):
                        self.station_info["protection"] = str(adv["protection"])
                    if adv.get("tii"):
                        self.station_info["tii_code"] = str(adv["tii"])
                        if adv.get("transmitter"):
                            self.station_info["transmitter"] = str(adv["transmitter"])
                        elif tii_db_info.get("loaded"):
                            self.station_info["transmitter"] = "Ort unbekannt"
                        else:
                            self.station_info["transmitter"] = "TII DB laden"
                    else:
                        self.station_info["tii_code"] = "--"
                        self.station_info["transmitter"] = "Kein TII"
                    stats = adv.get("decodingStats")
                    if isinstance(stats, dict) and stats.get("fibCntr", 0) > 0:
                        ok_pct = 100.0 * (1.0 - (stats.get("fibErrorCntr", 0) / float(stats["fibCntr"])))
                        self.station_info["fic_quality"] = round(max(0.0, min(100.0, ok_pct)), 1)

                # Services aus aktuellem Ensemble synchronisieren (wenn nicht im Suchlauf)
                svcs = data.get("services")
                ch = str(data.get("channel") or self.station_info.get("channel", "5C")).strip()
                sync_level = int(data.get("syncLevel") or 0)
                ens_valid = isinstance(ens, dict) and bool(ens.get("valid", False))
                if isinstance(svcs, list) and len(svcs) > 0 and self.ui_mode not in ("scanning", "scan_confirm"):
                    live_services = []
                    for svc in svcs:
                        sid = svc.get("sid") or svc.get("id")
                        label = (svc.get("label") or svc.get("name") or "").strip()
                        if sid and label:
                            live_services.append({
                                "id": sid,
                                "sid": sid,
                                "scids": int(svc.get("scids", 0)),
                                "name": label,
                                "channel": ch,
                            })
                    if live_services:
                        if not self.has_scanned_stations:
                            if not os.path.exists(STATE_FILE):
                                self.stations = live_services
                        else:
                            cur_sid_before = None
                            if 0 <= self.current_station_idx < len(self.stations):
                                cur_st = self.stations[self.current_station_idx]
                                cur_sid_before = self._svc_key(cur_st.get("channel"), cur_st.get("sid") or cur_st.get("id"), cur_st.get("scids", 0))

                            by_key = {}
                            for idx_s, existing in enumerate(self.stations):
                                k = self._svc_key(existing.get("channel"), existing.get("sid") or existing.get("id"), existing.get("scids", 0))
                                by_key[k] = idx_s

                            changed = False
                            live_keys = set()
                            for item in live_services:
                                k = self._svc_key(item["channel"], item["sid"], item["scids"])
                                live_keys.add(k)
                                if k not in by_key:
                                    self.stations.append(item)
                                    changed = True
                                else:
                                    ex = self.stations[by_key[k]]
                                    if (ex.get("name") or "").strip() != item["name"]:
                                        ex["name"] = item["name"]
                                        changed = True

                            # Veraltete Sender im aktuell getunten Kanal erst nach stabilem Full Sync (>= 6 s) entfernen
                            if sync_level >= 2 and ens_valid:
                                live_sig = (ch.upper(), tuple(sorted(live_keys)))
                                if live_sig == self._ens_stable_sig:
                                    if (time.time() - self._ens_stable_since) >= 6.0:
                                        kept = []
                                        for st_item in self.stations:
                                            st_ch = str(st_item.get("channel") or "").strip().upper()
                                            st_k = self._svc_key(st_item.get("channel"), st_item.get("sid") or st_item.get("id"), st_item.get("scids", 0))
                                            if st_ch == ch.upper() and st_k not in live_keys:
                                                changed = True
                                                continue
                                            kept.append(st_item)
                                        if changed:
                                            self.stations = kept
                                else:
                                    self._ens_stable_sig = live_sig
                                    self._ens_stable_since = time.time()
                            else:
                                self._ens_stable_sig = None

                            if changed:
                                self.stations.sort(key=lambda x: str(x.get("name") or "").lower())
                                if cur_sid_before:
                                    for idx_s, st_item in enumerate(self.stations):
                                        if self._svc_key(st_item.get("channel"), st_item.get("sid") or st_item.get("id"), st_item.get("scids", 0)) == cur_sid_before:
                                            self.current_station_idx = idx_s
                                            break
                                if self.current_station_idx >= len(self.stations):
                                    self.current_station_idx = 0
                                self._save_state()
                elif sync_level < 2:
                    self._ens_stable_sig = None

                # Aktuell laufenden Sendernamen (z.B. nach Reboot mit Dlf Nova) auf Zeile 1 synchronisieren
                if isinstance(cur, dict) and time.time() >= self._tuning_hold_until:
                    cur_label = (cur.get("label") or cur.get("name") or "").strip()
                    cur_sid = str(cur.get("sid") or "").lower().strip()
                    cur_scids = int(cur.get("scids", 0))
                    if cur_label:
                        self.live_station_name = cur_label
                    if cur_sid or cur_label:
                        matched_idx = None
                        for i, st in enumerate(self.stations):
                            st_sid = str(st.get("sid") or st.get("id") or "").lower().strip()
                            st_name = (st.get("name") or "").strip()
                            if (cur_sid and st_sid == cur_sid and int(st.get("scids", 0)) == cur_scids) or (
                                cur_label and st_name.lower() == cur_label.lower()
                            ):
                                matched_idx = i
                                break
                        if matched_idx is not None:
                            self.current_station_idx = matched_idx
                        elif cur_label and (self.has_scanned_stations or not os.path.exists(STATE_FILE)):
                            self.stations.append({
                                "id": cur_sid or cur_label,
                                "sid": cur.get("sid") or cur_label,
                                "scids": cur_scids,
                                "name": cur_label,
                                "channel": ch,
                            })
                            if self.has_scanned_stations:
                                self.stations.sort(key=lambda x: str(x.get("name") or "").lower())
                                target_k = self._svc_key(ch, cur.get("sid") or cur_label, cur_scids)
                                for idx_s, st_item in enumerate(self.stations):
                                    if self._svc_key(st_item.get("channel"), st_item.get("sid") or st_item.get("id"), st_item.get("scids", 0)) == target_k:
                                        self.current_station_idx = idx_s
                                        break
                                self._save_state()
                            else:
                                self.current_station_idx = len(self.stations) - 1

                        # Letzten aktiven DAB+ Sender (auch bei Wechsel im AbracaDABra WebUI) fuer Coldboot merken
                        if not self._dab_restore_pending and cur_sid and cur_label and ch:
                            prev = self.standby_station if isinstance(self.standby_station, dict) else {}
                            prev_key = self._svc_key(prev.get("channel"), prev.get("sid") or prev.get("id"), prev.get("scids", 0))
                            live_key = self._svc_key(ch, cur.get("sid"), cur_scids)
                            if live_key != prev_key:
                                self.standby_station = {
                                    "id": cur.get("sid"),
                                    "sid": cur.get("sid"),
                                    "scids": cur_scids,
                                    "name": cur_label,
                                    "channel": ch,
                                }
                                self._save_state()

                # Optionale flache Felder als Fallback
                if "dls" in data and data["dls"]:
                    self.current_dls = data["dls"]
                field_map = {
                    "rfLevel": "rf_level",
                    "rfLevelDbm": "rf_level",
                    "ficQuality": "fic_quality",
                    "fic": "fic_quality",
                    "tii": "tii_code",
                    "transmitter": "transmitter",
                    "location": "transmitter",
                    "eid": "eid",
                    "frequencyMhz": "freq_mhz",
                    "bitrate": "bitrate",
                    "bitrateKbps": "bitrate",
                    "codec": "codec",
                    "serviceId": "sid",
                    "subchannelId": "scid",
                    "protectionLevel": "protection",
                    "genre": "genre",
                }
                for api_key, local_key in field_map.items():
                    if api_key in data and data[api_key] not in (None, ""):
                        self.station_info[local_key] = data[api_key]
        except Exception:
            pass

    def _get_info_pages(self):
        if self.source_mode == "webradio":
            st = self.current_web_station or {}
            ws = self.web_status
            codec = ws.get("codec") or st.get("codec") or "Stream"
            br = ws.get("bitrate") or st.get("bitrate") or 0
            br_txt = f"{br} kbps" if br else "VBR"
            sr_txt = ws.get("sample_rate") or ""
            out_rate_lbl = ws.get("out_rate_label") or ""
            out_bits = ws.get("out_bit_depth") or 0
            if out_rate_lbl and out_bits:
                spdif_lbl = f"{out_rate_lbl}/{out_bits}Bit S/PDIF"
            elif out_rate_lbl:
                spdif_lbl = f"{out_rate_lbl} S/PDIF"
            else:
                spdif_lbl = "S/PDIF Auto"
            icy = ws.get("icy_title") or st.get("name") or "Webradio"
            meta = " · ".join([x for x in (st.get("country"), st.get("tags")) if x]) or "Internetradio"
            stream_parts = [f"{codec} {br_txt}"]
            if sr_txt:
                stream_parts.append(sr_txt)
            stream_parts.append(spdif_lbl)
            return [
                ("Info 1/3 Stream ", " · ".join(stream_parts)),
                ("Info 2/3 Titel  ", icy),
                ("Info 3/3 Quelle ", f"Webradio · {meta} · S/PDIF 100%"),
            ]

        info = self.station_info
        return [
            (
                "Info 1/6 Signal ",
                f"SNR {info['snr']}dB · Pegel {info['rf_level']}dBm · FIC {info['fic_quality']}%",
            ),
            (
                "Info 2/6 TII-Ort",
                f"{info['transmitter']} · TII {info['tii_code']}",
            ),
            (
                "Info 3/6 Ensembl",
                f"{info['channel']} {info['ensemble']} · EID {info['eid']}",
            ),
            (
                "Info 4/6 Audio  ",
                f"{info['bitrate']} kbps {info['codec']} · {info['sample_rate']} S/PDIF",
            ),
            (
                "Info 5/6 Service",
                f"SID {info['sid']} · SCID {info['scid']} · {info['protection']} · {info['genre']}",
            ),
            (
                "Info 6/6 SDR/RF ",
                f"{info['freq_mhz']} MHz Band III · S/PDIF 100% Bit-Perfekt",
            ),
        ]

    # ------------------------------------------
    # WLAN / WIFI STEUERUNG (NMCLI / RPi OS)
    # ------------------------------------------
    def _run_cmd(self, cmd, timeout=6):
        try:
            res = subprocess.run(
                cmd, capture_output=True, text=True, timeout=timeout, check=False
            )
            return res.returncode, res.stdout.strip(), res.stderr.strip()
        except Exception as e:
            logging.debug(f"Cmd {cmd}: {e}")
            return -1, "", str(e)

    def _refresh_wifi_status(self):
        connected = False
        ssid = "Nicht verbunden"
        signal = 0
        ip_addr = "--"
        gateway = "--"

        rc, out, _ = self._run_cmd(["nmcli", "-t", "-f", "ACTIVE,SSID,SIGNAL", "dev", "wifi"])
        if rc == 0 and out:
            for line in out.splitlines():
                parts = line.split(":")
                if len(parts) >= 3 and parts[0] == "yes":
                    connected = True
                    ssid = parts[1] or "Verbunden"
                    try:
                        signal = int(parts[2])
                    except ValueError:
                        signal = 0
                    break
        else:
            rc_ssid, out_ssid, _ = self._run_cmd(["iwgetid", "-r"])
            if rc_ssid == 0 and out_ssid:
                connected = True
                ssid = out_ssid

        rc_ip, out_ip, _ = self._run_cmd(["ip", "-4", "-o", "addr", "show", WIFI_IFACE])
        if rc_ip == 0 and out_ip:
            for token in out_ip.split():
                if "/" in token and "." in token:
                    ip_addr = token.split("/")[0]
                    connected = True
                    break

        rc_gw, out_gw, _ = self._run_cmd(["ip", "route", "show", "default", "dev", WIFI_IFACE])
        if rc_gw == 0 and "via " in out_gw:
            parts = out_gw.split()
            if "via" in parts:
                idx = parts.index("via")
                if idx + 1 < len(parts):
                    gateway = parts[idx + 1]

        self.wifi_status = {
            "connected": connected,
            "ssid": ssid,
            "signal": signal,
            "ip": ip_addr,
            "gateway": gateway,
        }

    def _get_wifi_status_pages(self):
        st = self.wifi_status
        if not st["connected"]:
            return [
                ("WLAN 1/3 Verb.  ", "Nicht verbunden - Netzwerk suchen"),
                ("WLAN 2/3 IP/Web ", "Keine IP-Adresse - Offline"),
                ("WLAN 3/3 Ger.   ", f"{WIFI_IFACE} BEREIT - DHCP aktiv"),
            ]
        return [
            ("WLAN 1/3 Verb.  ", f"{st['ssid']} - Signal {st['signal']}%"),
            ("WLAN 2/3 IP/Web ", f"IP {st['ip']} - WebIF http://{st['ip']}"),
            ("WLAN 3/3 Ger.   ", f"{WIFI_IFACE} AKTIV - GW {st['gateway']}"),
        ]

    def _start_wifi_scan_async(self):
        self.ui_mode = "wifi_scanning"

        def worker():
            nets = {}
            rc, out, _ = self._run_cmd(
                ["nmcli", "-t", "-f", "SSID,SIGNAL,SECURITY", "dev", "wifi", "list", "--rescan", "yes"],
                timeout=12,
            )
            if rc == 0 and out:
                for line in out.splitlines():
                    parts = line.split(":")
                    if len(parts) >= 3:
                        ssid = parts[0].strip()
                        if not ssid:
                            continue
                        try:
                            sig = int(parts[1])
                        except ValueError:
                            sig = 0
                        sec = parts[2].strip() not in ("", "--", "none")
                        if ssid not in nets or sig > nets[ssid]["signal"]:
                            nets[ssid] = {"ssid": ssid, "signal": sig, "secured": sec}
            sorted_nets = sorted(nets.values(), key=lambda x: x["signal"], reverse=True)
            self.wifi_networks = sorted_nets
            self.wifi_list_idx = 0
            self.dls_scroll_pos = 0
            if self.ui_mode == "wifi_scanning":
                if sorted_nets:
                    self.ui_mode = "wifi_list"
                else:
                    self._show_toast("KEIN WLAN", "Nichts gefunden", 1.8)
                    self.ui_mode = "wifi_menu"

        threading.Thread(target=worker, daemon=True).start()

    def _connect_wifi_async(self, ssid, passphrase, secured):
        self.ui_mode = "wifi_connecting"

        def worker():
            cmd = ["nmcli", "dev", "wifi", "connect", ssid]
            if secured:
                cmd += ["password", passphrase]
            rc, out, err = self._run_cmd(cmd, timeout=22)
            if rc != 0:
                # Falls altes Profil mit falschem Key existiert: Profil bereinigen und neu versuchen
                self._run_cmd(["nmcli", "connection", "delete", ssid], timeout=5)
                rc, out, err = self._run_cmd(cmd, timeout=22)

            if rc == 0:
                self._refresh_wifi_status()
                self.wifi_status_page_idx = 0
                self.dls_scroll_pos = 0
                self.ui_mode = "wifi_status"
                self._show_toast("WLAN VERBUNDEN", self.wifi_status["ip"], 2.2)
                logging.info(f"WLAN verbunden mit {ssid} ({self.wifi_status['ip']})")
            else:
                logging.warning(f"WLAN Verbindung fehlgeschlagen ({ssid}): {err or out}")
                self._show_toast("WLAN FEHLER", "Key pruefen!", 2.0)
                self.ui_mode = "wifi_key" if secured else "wifi_list"

        threading.Thread(target=worker, daemon=True).start()

    def _disconnect_wifi(self):
        self._run_cmd(["nmcli", "dev", "disconnect", WIFI_IFACE], timeout=6)
        self._refresh_wifi_status()
        self._show_toast("WLAN GETRENNT", "Verbindung aus", 1.5)

    def _format_wifi_key_wheel(self, selected_idx):
        def tok_disp(tok, is_sel):
            if tok == "[OK]":
                return "[OK]" if is_sel else "OK"
            if tok == "[<-]":
                return "[<-]" if is_sel else "<-"
            if tok == "[CL]":
                return "[CL]" if is_sel else "CL"
            ch = "_" if tok == " " else tok
            return f"[{ch}]" if is_sel else ch

        total = len(WIFI_KEY_TOKENS)
        center = tok_disp(WIFI_KEY_TOKENS[selected_idx], True)
        left_str = ""
        for step in range(1, 5):
            lbl = tok_disp(WIFI_KEY_TOKENS[(selected_idx - step) % total], False)
            cand = f"{lbl} {left_str}"
            if len(cand) <= 6:
                left_str = cand
            else:
                break
        right_str = ""
        for step in range(1, 5):
            lbl = tok_disp(WIFI_KEY_TOKENS[(selected_idx + step) % total], False)
            cand = f"{right_str} {lbl}"
            if len(cand) <= 6:
                right_str = cand
            else:
                break
        return f"{left_str.rjust(6)}{center}{right_str}".ljust(16)[:16]

    # ------------------------------------------
    # KONTINUIERLICHER RADIOTEXT-TICKER (+++)
    # ------------------------------------------
    def _reset_ticker(self, ctx_key=None, text=""):
        self._ticker_ctx = ctx_key
        self._ticker_active = text
        self._ticker_next = None
        self._ticker_queue = []
        self._ticker_pos = 0
        self._ticker_pending_since = 0.0

    def _is_ticker_placeholder(self, text):
        return (not text) or ("Lade Radiotext..." in text) or ("Puffert Stream..." in text)

    def _sync_ticker(self, ctx_key, target_text):
        text = " ".join(str(target_text or "").split())
        if ctx_key != self._ticker_ctx or not self._ticker_active:
            self._reset_ticker(ctx_key, text)
            return
        if self._is_ticker_placeholder(self._ticker_active) and not self._is_ticker_placeholder(text):
            self._reset_ticker(ctx_key, text)
            return
        last_known = (
            self._ticker_queue[-1]
            if self._ticker_queue
            else (self._ticker_next if self._ticker_next is not None else self._ticker_active)
        )
        if text != last_known:
            self._ticker_queue.append(text)
            if len(self._ticker_queue) > 2:
                self._ticker_queue = self._ticker_queue[-2:]
            if self._ticker_pending_since == 0.0:
                self._ticker_pending_since = time.monotonic()

        # Anti-Lag: Bei gestauten Romanen nach max. 50s sauber auf den aktuellen Text springen
        if self._ticker_queue and self._ticker_pending_since > 0.0:
            if (time.monotonic() - self._ticker_pending_since) >= 50.0:
                self._reset_ticker(ctx_key, self._ticker_queue[-1])

    def _advance_ticker(self):
        if not self._ticker_active:
            return
        if len(self._ticker_active) <= 16 and not self._ticker_queue and self._ticker_next is None:
            self._ticker_pos = 0
            return
        sep = "  +++  "
        head_len = len(self._ticker_active) + len(sep)
        self._ticker_pos += 1
        if self._ticker_pos >= head_len:
            self._ticker_pos -= head_len
            if self._ticker_next is not None:
                self._ticker_active = self._ticker_next
                self._ticker_next = None
            elif self._ticker_queue:
                self._ticker_active = self._ticker_queue.pop(0)
            self._ticker_pending_since = time.monotonic() if self._ticker_queue else 0.0
            if len(self._ticker_active) <= 16 and not self._ticker_queue and self._ticker_next is None:
                self._ticker_pos = 0

    def _render_ticker_line(self, ctx_key, target_text):
        self._sync_ticker(ctx_key, target_text)
        if not self._ticker_active:
            return " " * 16
        if len(self._ticker_active) <= 16 and not self._ticker_queue and self._ticker_next is None:
            return self._ticker_active.ljust(16)[:16]
        sep = "  +++  "
        head = self._ticker_active + sep
        if self._ticker_next is None and (len(head) - self._ticker_pos) < 16:
            if self._ticker_queue:
                self._ticker_next = self._ticker_queue.pop(0)
                if not self._ticker_queue:
                    self._ticker_pending_since = 0.0
            else:
                self._ticker_next = self._ticker_active
        nxt = (
            self._ticker_next
            if self._ticker_next is not None
            else (self._ticker_queue[0] if self._ticker_queue else self._ticker_active)
        )
        tail = nxt.ljust(16) if (len(nxt) <= 16 and not self._ticker_queue) else (nxt + sep)
        tape = head + tail
        while len(tape) < self._ticker_pos + 16:
            tape += tail
        return tape[self._ticker_pos : self._ticker_pos + 16]

    # ------------------------------------------
    # LCD DARSTELLUNG (2x16)
    # ------------------------------------------
    def _render_lcd(self):
        if self._power_transition:
            return
        if not self.power_on:
            self._ticker_ctx = None
            # Backlight bleibt im Standby immer 0% (aus)!
            # Nur wenn ein RTL-TCP Client verbunden ist, dezent ohne Backlight anzeigen.
            if self.rtl_tcp_client_ip:
                self.lcd.write_line("RTL-TCP AKTIV   ", 0)
                self.lcd.write_line(self.rtl_tcp_client_ip[:16].ljust(16), 1)
            else:
                self.lcd.write_line("                ", 0)
                self.lcd.write_line("                ", 1)
            return

        now = time.time()
        if now < self.toast_until:
            self.lcd.write_line(self.toast_line1, 0)
            self.lcd.write_line(self.toast_line2, 1)
            return

        if self.ui_mode == "browse":
            if now > self.browse_timeout:
                self.ui_mode = "normal"
            else:
                active_list = self._active_station_list()
                st = active_list[self.browse_idx] if (active_list and 0 <= self.browse_idx < len(active_list)) else {"name": "Kein Sender"}
                prefix = "Web" if self.source_mode == "webradio" else "Sender"
                line1 = f"{prefix} [{self.browse_idx+1}/{len(active_list)}]" if active_list else f"{prefix} [0/0]"
                line2 = f"> {st['name']}"
                self.lcd.write_line(line1, 0)
                self.lcd.write_line(line2, 1)
                return

        if self.ui_mode == "menu":
            items = self._get_menu_items()
            self.lcd.write_line("MENU (Reply)    ", 0)
            self.lcd.write_line(f"> {items[self.menu_idx % len(items)]}", 1)
            return

        if self.ui_mode == "station_info":
            pages = self._get_info_pages()
            header, detail = pages[self.info_page_idx % len(pages)]
            self.lcd.write_line(header, 0)
            if len(detail) <= 16:
                self.lcd.write_line(detail.ljust(16), 1)
            else:
                padded = detail + "   +++   "
                idx = self.dls_scroll_pos % len(padded)
                self.lcd.write_line((padded[idx:] + padded[:idx])[:16], 1)
            return

        if self.ui_mode == "edit_brightness":
            bars = int((self.brightness / 100.0) * 10)
            bar_str = "=" * bars + "-" * (10 - bars)
            self.lcd.write_line("Helligkeit LCD  ", 0)
            self.lcd.write_line(f"{self.brightness:3d}% [{bar_str}]", 1)
            return

        if self.ui_mode == "scan_confirm":
            self.lcd.write_line("Sendersuchlauf  ", 0)
            detail = "Aktuelle Liste wird gelöscht! Weiter?"
            padded = detail + "   +++   "
            idx = self.dls_scroll_pos % len(padded)
            self.lcd.write_line((padded[idx:] + padded[:idx])[:16], 1)
            return

        if self.ui_mode == "scanning":
            bars = int((self.scan_progress / 100.0) * 10)
            bar_str = "=" * bars + "-" * (10 - bars)
            self.lcd.write_line("DAB+ Suchlauf...", 0)
            self.lcd.write_line(f"{self.scan_progress:3d}% [{bar_str}]", 1)
            return

        if self.ui_mode == "wifi_menu":
            badge = "ON " if self.wifi_status["connected"] else "OFF"
            self.lcd.write_line(f"WLAN MENU  [{badge}]", 0)
            self.lcd.write_line(f"> {self.wifi_menu_items[self.wifi_menu_idx]}", 1)
            return

        if self.ui_mode == "wifi_status":
            pages = self._get_wifi_status_pages()
            header, detail = pages[self.wifi_status_page_idx % len(pages)]
            self.lcd.write_line(header, 0)
            if len(detail) <= 16:
                self.lcd.write_line(detail.ljust(16), 1)
            else:
                padded = detail + "   +++   "
                idx = self.dls_scroll_pos % len(padded)
                self.lcd.write_line((padded[idx:] + padded[:idx])[:16], 1)
            return

        if self.ui_mode == "wifi_scanning":
            self.lcd.write_line("WLAN SUCHLAUF   ", 0)
            self.lcd.write_line("Suche Netze...  ", 1)
            return

        if self.ui_mode == "wifi_list" and self.wifi_networks:
            net = self.wifi_networks[self.wifi_list_idx % len(self.wifi_networks)]
            lock_mark = "*" if net["secured"] else "O"
            header = f"WLAN {self.wifi_list_idx+1}/{len(self.wifi_networks)} {net['signal']}% {lock_mark}"
            self.lcd.write_line(header, 0)
            detail = f"> {net['ssid']}"
            if len(detail) <= 16:
                self.lcd.write_line(detail.ljust(16), 1)
            else:
                padded = detail + "   +++   "
                idx = self.dls_scroll_pos % len(padded)
                self.lcd.write_line((padded[idx:] + padded[:idx])[:16], 1)
            return

        if self.ui_mode == "wifi_key":
            pw_len = len(self.wifi_passphrase)
            tail = "(Dreh+OK)" if pw_len == 0 else f"{self.wifi_passphrase[-8:]}_"
            self.lcd.write_line(f"PW({pw_len:02d}): {tail}", 0)
            self.lcd.write_line(self._format_wifi_key_wheel(self.wifi_char_idx), 1)
            return

        if self.ui_mode == "wifi_connecting":
            self.lcd.write_line("WLAN Verbinde...", 0)
            self.lcd.write_line(f"> {self.wifi_target_net.get('ssid', '')}", 1)
            return

        # Normaler Wiedergabe-Modus: Webradio
        if self.source_mode == "webradio":
            st = self.current_web_station or (self.web_stations[0] if self.web_stations else None)
            st_name = st["name"] if isinstance(st, dict) and st.get("name") else "Webradio"
            if not self.wifi_status.get("connected"):
                wifi_lvl = 0
            else:
                wsig = int(self.wifi_status.get("signal") or 0)
                wifi_lvl = 3 if wsig >= 70 else (2 if wsig >= 35 else 1)
            self.lcd.set_wifi_level(wifi_lvl)
            line1 = f"{st_name[:14].ljust(14)}|{chr(1)}"
            self.lcd.write_line(line1, 0)

            if self.show_dab_time:
                line2 = time.strftime("%d.%m.%Y %H:%M").ljust(16)[:16]
            else:
                ws = self.web_status
                if ws.get("icy_title"):
                    ticker = ws["icy_title"]
                elif ws.get("buffering"):
                    ticker = "Puffert Stream..."
                else:
                    parts = [p for p in (ws.get("codec") or (st.get("codec") if st else ""), f"{ws['bitrate']}k" if ws.get("bitrate") else "") if p]
                    ticker = " ".join(parts) if parts else "Webradio S/PDIF"
                ctx_key = ("webradio", st.get("url") if isinstance(st, dict) and st.get("url") else st_name)
                line2 = self._render_ticker_line(ctx_key, ticker)
            self.lcd.write_line(line2, 1)
            return

        # Normaler Wiedergabe-Modus: DAB+
        if self.live_station_name:
            st_name = self.live_station_name
        elif self.stations and 0 <= self.current_station_idx < len(self.stations):
            st_name = self.stations[self.current_station_idx]["name"]
        else:
            st_name = "DAB+ Radio"
        sig_lvl = 5 if self.snr_db >= 18 else (4 if self.snr_db >= 14 else (3 if self.snr_db >= 11 else (2 if self.snr_db >= 8 else 1)))
        self.lcd.set_signal_level(sig_lvl)
        line1 = f"{st_name[:14].ljust(14)}|{chr(1)}"
        self.lcd.write_line(line1, 0)

        if self.show_dab_time:
            line2 = (self.dab_time_str if self.dab_time_str else "DAB Zeit: --:-- ").ljust(16)[:16]
        else:
            line2 = self._render_ticker_line(("dab", st_name), self.current_dls)
        self.lcd.write_line(line2, 1)

    def _status_poll_loop(self):
        """Fragt DAB+, mpv oder RTL-TCP Status im Hintergrund ab, damit LCD & Tasten nie blockieren."""
        wifi_tick = 0
        while not self._stop_event.is_set():
            try:
                if not self.power_on:
                    self._poll_rtl_tcp_status()
                elif self.source_mode == "webradio":
                    self.web_status = self.mpv.get_status()
                    wifi_tick += 1
                    if wifi_tick >= 6:
                        wifi_tick = 0
                        self._refresh_wifi_status()
                elif self.ui_mode != "scanning":
                    self._fetch_status()
            except Exception as e:
                logging.debug(f"Status-Poll Fehler: {e}")
            self._stop_event.wait(1.5)

    def run(self):
        self._ensure_independent_bridge_unit()
        self._start_control_server()
        # Beim Coldboot gespeicherten Zustand (Standby, DAB+ oder Webradio) inkl. letztem Sender wiederherstellen
        self._apply_runtime_mode()
        threading.Thread(target=self._status_poll_loop, daemon=True).start()
        try:
            while True:
                now = time.time()
                self._poll_buttons()

                if self.power_on and (now - self.last_scroll_time > 0.35):
                    self.last_scroll_time = now
                    self.dls_scroll_pos += 1
                    if self.ui_mode == "normal" and not self.show_dab_time:
                        self._advance_ticker()

                self._render_lcd()
                time.sleep(0.03)
        except KeyboardInterrupt:
            logging.info("Beende dnt IPdio mini Bridge...")
        finally:
            self._stop_event.set()
            self.ism_weather.shutdown()
            self.mpv.stop()
            self.lcd.clear()
            self.pwm_brightness.stop()
            GPIO.cleanup()


if __name__ == "__main__":
    controller = IpdioMiniController()
    controller.run()
