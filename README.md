# dnt IPdio mini Hybrid Tuner (DAB+ / Webradio / RTL-TCP) für Raspberry Pi 4

Python 3 basiert, benötigt https://github.com/MHdotM/AbracaDABra_IPdio sowie `mpv`, `python3-aiohttp` und `rtl-sdr`.

- **HiFi-Tuner-Prinzip**: Kein globaler Software-Lautstärkeregler – S/PDIF-Ausgabe über `raspdif` (Pin 40 / GPIO 21, 48 kHz) bit-perfekt auf 100 % (im Webradio-Modus optional feste Pegelabsenkung pro Sender von `0 dB` bis `-12 dB`, live umschaltbar)
- **Hybrid-Betrieb (`ipdio_bridge.py` + `ipdio_gateway.py` auf Port 80)**:
  - **DAB+**: Reverse Proxy auf `AbracaDABra` (`127.0.0.1:8080`) mit einheitlicher Modus-Leiste
  - **Webradio**: Verlustfreie Wiedergabe über `mpv` auf S/PDIF, Radio-Browser-Suche, eigene Stream-URLs, optionaler Browser-Webstream (`Play`) und mobil-optimierte Oberfläche
  - **Standby**: Display aus (`0 %` Backlight), `rtl_tcp` automatisch aktiv auf Port `1234` (LCD zeigt verbundenen Client nur bei aktiver Verbindung)
- **2×16 LCD (HD44780 4-Bit)**:
  - Kontrast (`Pin 3 V0`) fest über R2 an GND; Backlight (`Pin 15 A`) per Hardware-PWM über Q19 (`S8050`) → Q18 (`S8550`) an GPIO 12 (`PWM0`)
  - Live-Empfangssymbol rechts oben: DAB+-Signalbalken im DAB+-Modus, WLAN-Signalstärke-Fächer im Webradio-Modus
- **Frontpanel-Bedienung**:
  - **Dreh-Drück-Rad**: Senderliste durchblättern / Menüwert ändern, Druck = Auswählen
  - **Favoriten-Tasten I, II, III** (`|<<`, `>||`, `>>|`): getrennt gespeichert für DAB+ und Webradio (kurz = abrufen, lang ≥ 1,2 s = speichern)
  - **Reply-Taste**: kurzer Druck öffnet Menü (1. Quelle wechseln, Senderinfo, Suchlauf, Helligkeit, WLAN / WiFi), langer Druck = direkter Quellenwechsel (`DAB+` ↔ `Webradio`)
  - **Back-Taste**: Zurück / Menü schließen (in WLAN-Key-Eingabe: Zeichen löschen)
- **Coldboot-Restore**: Letzter Zustand (Standby, DAB+ oder Webradio) sowie letzter Sender werden persistent gespeichert und nach einem Neustart automatisch wiederhergestellt (inkl. WLAN-Wait & Retry im Webradio-Modus)

<p align="center" width="100%">
  <img width="3654" height="2145" alt="IPdio_DAB" src="https://github.com/user-attachments/assets/cbabac69-f888-4da8-ac1a-acdcabed7adb" />
</p>
