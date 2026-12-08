# Omega-7 Servo Skull — Raspberry Pi 5 Setup Guide

A start-to-finish guide for building the skull from a fresh Raspberry Pi 5, matched
to this project's actual code (pin assignments come straight from [core/config.py](core/config.py)).

> **Golden rule:** Do **all wiring with the Pi powered off and unplugged.** Only the
> camera ribbon and GPIO header are static-sensitive — handle the board by its edges.

---

## 0. Inventory check — what should be in front of you

From [`Shopping list.md`](<Shopping list.md>), you should have:

| Group | Item |
|---|---|
| Core | Raspberry Pi 5, official Active Cooler, 64 GB microSD, 27 W USB-C PD supply |
| Audio | UGREEN USB sound card, XMSJSIY mini speakers, 3.5 mm electret/lavalier mic |
| Vision | Arducam IMX708 Wide camera + the included 15-to-22-pin CSI adapter cable |
| Eyes | 3× 5 mm red LEDs, 3× 220 Ω resistors, M-F jumper wires, mini breadboard/perfboard |
| Display | GC9A01 1.28" round IPS panel (240×240, SPI) + 7 jumper wires |
| Setup-only | micro-HDMI→HDMI cable, USB keyboard (borrow if needed) |
| Optional | VL53L1X ToF laser rangefinder sensor (I2C, integrated in `proximity.py`) |

If anything core is missing, stop and source it before Friday — the Pi 5 **requires** the
27 W supply (under-powering causes random crashes) and **will throttle** without the cooler.

---

## 1. Install the Active Cooler (do this first, board unpowered)

1. Peel the film off the cooler's thermal pads.
2. Align the fan/heatsink over the Pi 5 SoC; the two spring-pins push into the holes
   either side of the SoC (they click).
3. Plug the fan's 4-pin cable into the small **FAN** connector near the USB ports.
4. Orient the skull mount so the fan exhaust points **away** from where the mic will sit —
   fan noise into the mic ruins wake-word detection.

---

## 2. Flash the microSD (on your Mac, before touching the Pi)

1. Download **Raspberry Pi Imager** from raspberrypi.com/software.
2. Insert the microSD.
3. In Imager:
   - **Device:** Raspberry Pi 5
   - **OS:** Raspberry Pi OS (64-bit) — the full desktop version
   - **Storage:** your microSD

> **OS version note:** current Imager installs **Debian _Trixie_** (Python 3.13, PipeWire
> audio), which is what this guide targets. Trixie dropped some packages this build used to
> rely on — `pi_setup.sh` already handles the substitutions (`libopenblas-dev` for the old
> `libatlas-base-dev`; openWakeWord installed ONNX-only because `tflite-runtime` has no
> Python-3.13 wheels). Audio also goes through **PipeWire**, not PulseAudio (see §6).
4. Click the gear / **Edit Settings** before writing and pre-configure:
   - **Hostname:** `omega7`
   - **Username/password:** pick a user (the examples below use `<user>`) — the systemd service runs as this user
   - **Wi-Fi:** your SSID + password + country
   - **Locale/timezone**
   - **Enable SSH** (password or your key) — lets you work headless later
5. Write and verify. This takes a few minutes.

> 64-bit OS matters: `picamera2`, the ONNX voice model, and the Python wheels all assume it.

---

## 3. First boot & base OS config

1. Insert the microSD, connect micro-HDMI + keyboard (or go straight to SSH if Wi-Fi worked).
2. Plug in the 27 W supply **last**. The Pi boots.
3. From your Mac you should be able to: `ssh <user>@omega7.local` (or just `ssh omega7`)
4. Update everything and enable the SPI bus the round display needs:

```bash
sudo apt-get update && sudo apt-get full-upgrade -y
sudo raspi-config nonint do_spi 0      # enable SPI0 (the pi_setup.sh script also does this)
sudo reboot
```

The camera (CSI) and USB audio need **no** manual enabling — they auto-detect.

---

## 4. Wiring

### Powered off. Unplug the USB-C supply before you touch a single pin.

### 4.1 GPIO header reference (Pi 5 — same 40-pin layout as Pi 4)

Only the pins this build uses are annotated. Physical pin 1 is the corner nearest the
microSD/Wi-Fi end, with the SD card facing you and USB ports to the right.

```
PROX VIN  ●  3V3  (1) (2)  5V    ● ←EYE LED 5V (rails + shifter Vin)
PROX SDA  ● GPIO2 (3) (4)  5V
PROX SCL  ● GPIO3 (5) (6)  GND   ● ←EYE LED GND
PROX XSHUT● GPIO4 (7) (8)  GPIO14
PROX GND  ●  GND  (9) (10) GPIO15
            GPIO17(11) (12) GPIO18● ←EYE LED DATA (shifter Data)
            GPIO27(13) (14) GND
            GPIO22(15) (16) GPIO23
DISP VCC  ●  3V3  (17) (18) GPIO24● ←DISP RES
DISP SDA  ● GPIO10(19) (20) GND   ● ←DISP GND
            GPIO9 (21) (22) GPIO25● ←DISP DC
DISP SCL  ● GPIO11(23) (24) GPIO8 ● ←DISP CS (CE0)
             GND  (25) (26) GPIO7
            ID_SD (27) (28) ID_SC
            GPIO5 (29) (30) GND
            GPIO6 (31) (32) GPIO12● ←DISP BLK (Backlight)
           GPIO13 (33) (34) GND
           GPIO19 (35) (36) GPIO16
           GPIO26 (37) (38) GPIO20
              GND (39) (40) GPIO21
```

There are **no pin conflicts**:
- **Proximity Sensor (I2C1)**: Pins 1, 3, 5, 7, 9 (contiguous 5-pin block on upper left).
- **Eye LEDs**: Pins 2 (5V), 6 (GND), 12 (GPIO18 data).
- **Round Face Display (SPI0)**: Pins 17 to 26 (contiguous 2x5 dual-row 10-pin header block!).

### 4.2 Eye LEDs (2× addressable RGBW pixels + level shifter) — `eyes.py`

The 3rd lens housing is mounted with the camera, so **2 addressable RGBW pixels** (SK6812-type, GRBW byte order; Left Eye = Index 0, Right Eye = Index 1) light the optic tubes. A "Smart LED" level shifter steps the Pi's 3.3 V data up to 5 V; it carries data only, and the eyes take +5 V and ground from the harness rails. Full pad map, assembly and bring-up: [EYE_WIRING.md](EYE_WIRING.md).

| Component | Connection | Physical Pin / Destination | Config Var |
|---|---|---|---|
| **5V Power** | Pin 2 | +5 V rail: shifter `Vin` and both eyes in parallel | — |
| **Ground** | Pin 6 | GND rail: shifter `GND` and both eyes in parallel | — |
| **Data Signal** | GPIO18 | Physical Pin 12 ➔ shifter `Data` ➔ `5vData` ➔ 330 Ω ➔ Eye 1 DIN ➔ Eye 1 DOUT ➔ Eye 2 DIN | `EYE_LED_PIN` |

```text
 Raspberry Pi Header        Smart LED Shifter        330Ω          RGBW Chain
 [Pin 2  (5V)] ──┬──────────► Vin                               ┌─► Eye 1 (+5V) ─► Eye 2 (+5V)
                 └──────────────────────────────────────────────┘
 [Pin 12 (GPIO18)] ─────────► Data
                              5vData ───[ 330Ω ]──────────────────► Eye 1 (DIN) ──► Eye 1 (DOUT) ──► Eye 2 (DIN)
 [Pin 6  (GND)] ──┬─────────► GND                               ┌─► Eye 1 (GND)  ─► Eye 2 (GND)
                  └─────────────────────────────────────────────┘
```

The driver is Adafruit's Pi 5 PIO writer (`adafruit-blinka-raspberry-pi5-neopixel`, in `requirements.txt`); the Pi 4's `rpi_ws281x` cannot reach the Pi 5's GPIO.


### 4.3 Round face display — GC9A01 1.28" (4-wire SPI) — `display.py`

#### Option A: 8-Pin Header Module (`VCC, RES, SDA, GND, DC, SCL, CS, BLK`)
Wiring is optimized into a single contiguous **2x5 (10-pin) header block** (Pins 17–26):

| Panel pin | Connects to | GPIO (BCM) | Physical pin | Notes |
|---|---|---|---|---|
| VCC | 3.3 V Power | — | 17 | Header Pin 17 |
| RES | Reset | GPIO24 | 18 | Header Pin 18 |
| SDA (MOSI) | SPI Data | GPIO10 | 19 | Header Pin 19 |
| GND | Ground | — | 20 | Header Pin 20 |
| DC | Data/Command | GPIO25 | 22 | Header Pin 22 |
| SCL (SCK) | SPI Clock | GPIO11 | 23 | Header Pin 23 |
| CS | SPI Chip Select | GPIO8 | 24 | Header Pin 24 (CE0) |
| BLK | Backlight | GPIO12 | 32 | Header Pin 32 (`DISPLAY_BL_PIN=12`) |

#### Option B: 7-Pin Header Module (`VCC, GND, SCL, SDA, DC, CS, RST`)
> [!IMPORTANT]
> **No BLK Pin**: On 7-pin modules, backlight is hardwired internally to `VCC`. Set `DISPLAY_BL_PIN=-1` in `.env`.
> The pin ordering on 7-pin modules is **completely different** from 8-pin modules — use individual female-to-female jumper wires to connect each pin to its designated Pi header pin:

| 7-Pin Panel Pin | Signal Name | Raspberry Pi 40-Pin Header Pin | BCM GPIO | Notes |
|---|---|---|---|---|
| **VCC** | 3.3 V Power | **Pin 17** (or Pin 1) | — | 3.3V Power Rail |
| **GND** | Ground | **Pin 20** (or Pin 6 / 9 / 14) | — | Common Ground |
| **SCL** | SPI Clock (SCK) | **Pin 23** | GPIO11 | SPI0 SCK |
| **SDA** | SPI Data (MOSI) | **Pin 19** | GPIO10 | SPI0 MOSI |
| **DC** | Data / Command | **Pin 22** | GPIO25 | Data/Command control |
| **CS** | SPI Chip Select | **Pin 24** | GPIO8 | SPI0 CE0 |
| **RST** | Display Reset | **Pin 18** | GPIO24 | Hardware reset pin |

> [!NOTE]
> **Backlight Control Pin**: `BLK` is connected to **GPIO 12 (Pin 32)** on 8-pin boards (or set `DISPLAY_BL_PIN=-1` for 7-pin boards). Pin 7 cannot be used for BLK on Pi 5 because GPIO 7 is reserved by the Linux kernel as SPI0 CE1.


### 4.4 Camera — Arducam IMX708 (CSI ribbon)

The Pi 5 has **two narrow 22-pin** camera/display connectors (labelled CAM/DISP 0 and 1).
The Arducam kit includes the 15-to-22-pin adapter you need.

1. Pi **off and unplugged.**
2. Lift the black tab on connector **CAM/DISP 1** (the one nearer the USB-C/HDMI edge).
3. Insert the ribbon **blue stripe facing the USB/Ethernet side** of the board (contacts
   face the opposite way). Push the tab down to lock.
4. Do the camera-end of the ribbon the same way (contacts to the lens side).
5. Never insert/remove the ribbon while powered.

`picamera2` auto-detects the IMX708 — your [core/camera.py](core/camera.py) uses
it directly. You'll flip `CAMERA_ENABLED=true` in step 6.

### 4.5 Audio — UGREEN USB sound card

No GPIO involved — all USB/3.5 mm:

```
 [Pi USB port] ── UGREEN USB sound card ──┬── 3.5mm OUT ──► speaker 3.5mm IN
                                          └── 3.5mm IN  ──► electret/lavalier mic
 [Pi USB port] ── XMSJSIY speaker USB (power)
```

- UGREEN card → any Pi USB port (use a **USB-A 2.0** port — the black ones — to keep the
  blue USB 3.0 ports free and avoid 2.4 GHz Wi-Fi interference).
- Mic plug → UGREEN **mic in**.
- Speaker audio cable → UGREEN **headphone out**; speaker USB → Pi for power.
- You'll capture the device indices in step 6.

### 4.6 (Optional) Proximity sensor — DWEII VL53L1X (time-of-flight, I2C) — `proximity.py`

Gives the camera a reliable trigger: when someone comes within `PROXIMITY_THRESHOLD_CM`
(default 150 cm), Omega-7 fires a vision call. Unlike frame-difference motion it doesn't
false-trip on lighting changes and it **works in the dark** — a laser rangefinder needs no
ambient light. If the sensor is absent the camera falls back to motion detection, so this
is genuinely optional.

Four wires to the free I2C1 bus. **VIN → 3.3 V, not 5 V** — the breakout has a regulator
but the SDA/SCL lines idle at the Pi's 3.3 V and there's no level-shifting on the Pi side.

| Breakout pin | Connects to | GPIO (BCM) | Physical pin | Notes |
|---|---|---|---|---|
| VIN | 3.3 V Power | — | 1 | Powers sensor |
| GND | Ground | — | 9 | Header Pin 9 (Common Ground) |
| SDA | I2C Data | GPIO2 | 3 | I2C1 Data line |
| SCL | I2C Clock | GPIO3 | 5 | I2C1 Clock line |
| XSHUT (Enable) | GPIO4 / Enable | GPIO4 | 7 | Driven HIGH by software *(or tie to 3.3 V)* |

```
 VL53L1X Rangefinder      Raspberry Pi 5 header (Block Pins 1,3,5,7,9)
 ───────────────────      ────────────────────────────────────────────
  VIN   ───────────────►  3V3     (pin 1)
  SDA   ───────────────►  GPIO2   (pin 3)
  SCL   ───────────────►  GPIO3   (pin 5)
  XSHUT ───────────────►  GPIO4   (pin 7)
  GND   ───────────────►  GND     (pin 9)
```

`pi_setup.sh` enables the I2C bus and installs the `VL53L1X` package. Confirm the sensor
is on the bus with `i2cdetect -y 1` — it should show up at address **0x29**. Then set
`PROXIMITY_ENABLED=true` (and `CAMERA_ENABLED=true`) in `.env`. Leftover interrupt pin (GPIO1 on breakout) is unused.

### 4.7 Candle LEDs (self-flickering, GPIO-switched) — `candles.py`

The EDGELEC 2 V yellow flicker LEDs atop the skull generate their flame effect on an
internal IC — the Pi doesn't animate them. A single GPIO gates them on/off through a
**2N2222 transistor low-side switch**, so the skull lights its candles when it wakes and
snuffs them on shutdown. Because the LED current flows from the 5 V rail through the
transistor (not out of the GPIO), you can drive any number of candles this way — the GPIO
only sources the tiny base current.

Use the **470 Ω resistors from the EDGELEC pack** here (one per LED). At 5 V that's ≈6 mA
per LED — safe and comfortably bright for a 2 V flicker LED. (These are the resistors the
eye-LED section told you *not* to use at 3.3 V; on the 5 V candle rail they're correct.)

| Signal | GPIO (BCM) | Physical pin | Config var |
|---|---|---|---|
| Candle switch | GPIO17 | 11 | `CANDLE_PIN` |
| LED supply | 5 V | 2 | — |
| Transistor GND | GND | 9 | — |

```
                        ┌──[470Ω]──▶|── ┐   (one 470Ω + LED per candle,
 5V (pin 2) ────────────┼──[470Ω]──▶|── ┤    all cathodes to the collector)
                        └──[470Ω]──▶|── ┘
                                        │
                                        ▼ collector
                          2N2222 NPN  ──┤
 GPIO17 (pin 11) ──[1kΩ]──► base       ─┤
                                        ▼ emitter
                                     GND (pin 9)
```

Add a **10 kΩ resistor from base to GND** so the transistor stays off while GPIO17 floats
during boot (otherwise the candles may glow faintly until the software drives the pin low).
Then set `CANDLE_ENABLED=true` in `.env`. On non-Pi dev environments and any Pi without the
circuit wired, `candles.py` is a silent no-op.

### Wiring sanity check before powering on

- [ ] Display **VCC on pin 17 (3.3 V)** — not a 5 V pin.
- [ ] LED resistors are your **220 Ω** ones, not the pack resistors.
- [ ] LED long legs toward the resistor/GPIO, short legs to GND.
- [ ] Nothing bridging two header pins (look for stray strands).
- [ ] Camera ribbon fully seated, tab locked, correct orientation.
- [ ] Proximity/candle **VIN and 5 V taps** on the right rails (proximity → 3.3 V, candles → 5 V).
- [ ] Candle transistor has its **10 kΩ base-to-GND pulldown** so it boots off.

---

## 5. Deploy the software

The project expects to live at `~/Servoskull`. From an SSH session on the Pi:

```bash
# Option A — clone from your git remote (preferred):
git clone <your-repo-url> ~/Servoskull

# Option B — copy from your Mac over the network:
#   (run this ON YOUR MAC, from the project folder)
#   rsync -av --exclude '.venv' --exclude '.git' "./" <user>@omega7.local:~/Servoskull/
```

Then copy your secrets file in (it is git-ignored, so it won't have come from the clone):

```bash
# From your Mac:
scp /path/to/your/.env <user>@omega7.local:~/Servoskull/.env
```

Run the one-shot installer — it installs system packages, builds the venv, fetches the
Piper voice + wake-word models, and installs both the `omega7` and `raspotify` services:

```bash
cd ~/Servoskull
bash pi_setup.sh
```

At the end it prints your **audio device indices** — keep that output, you need it next.

> **Pi 5 GPIO shim (important).** The classic `RPi.GPIO` library does **not** work on the Pi 5
> (its GPIO chip changed). [core/display.py](core/display.py) and [core/candles.py](core/candles.py)
> import `RPi.GPIO`, and without it the display silently does nothing (`display.py` prints
> "spidev/RPi.GPIO/Pillow unavailable — skipping"). Install the drop-in shim into the venv:
> ```bash
> # rpi-lgpio depends on lgpio, which has NO prebuilt wheel for Python 3.13 — it compiles
> # from source, so install the build tools first or the wheel build fails (swig / -llgpio):
> sudo apt install -y swig liblgpio-dev python3-dev
> cd ~/Servoskull && source .venv/bin/activate
> pip uninstall -y RPi.GPIO          # remove the incompatible classic lib if present
> pip install rpi-lgpio              # provides the RPi.GPIO API on Pi 5
> ```
> (If you ever see "RuntimeError: Cannot determine SOC peripheral base address", that's the
> missing shim — or the classic `RPi.GPIO` installed over it. `adafruit-blinka` does that, so
> never install it here; see [EYE_WIRING.md](EYE_WIRING.md). `error: command 'swig' failed` or `cannot find -llgpio` means the build deps
> above aren't installed.)

---

## 6. Configure `.env`

Edit `~/Servoskull/.env` and set the hardware-specific values. The keys come from
[core/config.py](core/config.py):

```ini
# Audio — route through PipeWire, NOT the raw USB card. On Trixie the audio server
# (PipeWire) owns the card; opening it raw via PortAudio gives "Device unavailable"
# (PaErrorCode -9985) or paInvalidSampleRate, and mixing raw capture with PipeWire
# playback caused PortAudio double-free crashes. -1 = PortAudio's default device,
# which is PipeWire — it resamples and shares the card cleanly.
MIC_DEVICE_INDEX=-1
AUDIO_OUTPUT_DEVICE=-1

# Cast OFF — pychromecast isn't installed on the Pi. With it on, the reply audio is
# routed to a (missing) Google Home and silently dropped instead of playing locally.
CAST_ENABLED=false

# Round face display — turn it on now that it's wired
DISPLAY_ENABLED=true
# If you tied BLK to 3.3V instead of pin 32, also set: DISPLAY_BL_PIN=-1

# Camera vision — turn it on now that the ribbon is connected
CAMERA_ENABLED=true

# Proximity trigger — turn on if the VL53L1X is wired (section 4.6). With it on,
# vision fires on physical approach and works in the dark; without it the camera
# falls back to frame-difference motion. Tune PROXIMITY_THRESHOLD_CM to taste.
PROXIMITY_ENABLED=true
PROXIMITY_THRESHOLD_CM=150

# Candle LEDs — turn on if the flicker LEDs are wired to GPIO17 via the transistor
# (section 4.7). They light at boot and snuff on shutdown.
CANDLE_ENABLED=true
```

> **Why `-1` instead of the UGREEN's index?** Pinning the raw card (e.g. `hw:2,0`) fights the
> PipeWire session for exclusive access and skips resampling. Letting PipeWire mediate is what
> makes voice **and** Spotify share the one speaker. Only pin a specific index if you've
> deliberately disabled PipeWire.

Inspect devices any time (sounddevice's list shows which is the PipeWire `default`):

```bash
cd ~/Servoskull && source .venv/bin/activate
python -c "import sounddevice as sd; print(sd.query_devices())"
```

Set the **PipeWire** default sink to the UGREEN output once (so music routes correctly). Trixie
uses `wpctl`, not `pactl`:

```bash
wpctl status                           # find the USB sink's numeric ID under "Sinks"
wpctl set-default <id>                 # e.g. wpctl set-default 45
```
(If you prefer the `pactl` syntax, `sudo apt install pulseaudio-utils` adds a PipeWire-compatible shim.)

---

## 7. Bring-up tests (one subsystem at a time)

Run each from `cd ~/Servoskull && source .venv/bin/activate`. Test before final assembly so you
can still reach the wiring.

**Eye LEDs:**
```bash
python -c "from core import eyes, config; import time; eyes.setup(config.EYE_LED_PIN, config.EYE_LED_COUNT, config.EYE_LED_ORDER); eyes.on(); time.sleep(2); eyes.off(); eyes.cleanup()"
```
Both eyes should glow red for 2 s. If they don't, or the colours differ between them, work
through the bring-up table in [EYE_WIRING.md](EYE_WIRING.md).

**Round display:**
```bash
python -c "from core import display; display.setup(); display.on(); __import__('time').sleep(3); display.cleanup()"
```
You should see the glowing red iris with the Mechanicus tick-ring. Nothing? Re-check VCC=3.3 V,
that SPI is enabled (`ls /dev/spidev0.*`), and the DC/RES/CS pins.

**Camera:**
```bash
libcamera-hello -t 3000     # 3-second preview; confirms the IMX708 is detected
```

**Mic + speaker:** use the existing helper —
```bash
python _miccheck.py         # see _miccheck.py
```
Speak and confirm it registers input; play any test sound to confirm output.

---

## 8. Run it

Manual run (watch the logs live while you shake out problems):
```bash
cd ~/Servoskull && source .venv/bin/activate && python -m core.main
```

As the auto-start service (already enabled by `pi_setup.sh`):
```bash
sudo systemctl start omega7
journalctl -u omega7 -f          # follow logs
sudo systemctl status omega7
```

The service ([omega7.service](omega7.service)) restarts on failure and launches on every boot,
so the finished skull is a headless appliance — power it and it wakes on its own.

Say the wake word (`"Servo-skull"` by default) and Omega-7 should answer in character, eyes and iris pulsing with its
speech. Per-personality `WAKE_WORD_MODEL_<NAME>` (e.g. `WAKE_WORD_MODEL_OMEGA-7`) in `.env`
can override each personality's default from `personalities/<key>/config.json` (Omega-7 uses
`models/Servo_Skull.onnx`, Jax uses `models/Hey_Buddy.onnx`, or a built-in name like `hey_jarvis`).

---

## 9. Troubleshooting

| Symptom | Likely cause / fix |
|---|---|
| Random reboots / lightning-bolt icon | Under-powered — use the 27 W supply, not a phone charger |
| Display stays black (backlight on) | VCC not on 3.3 V; SPI not enabled (`do_spi 0` + reboot); DC/RES miswired or floating; SPI clock too fast — set `DISPLAY_SPI_HZ=8000000` in `.env` |
| `display.py` prints "spidev/RPi.GPIO/Pillow unavailable — skipping" | Pi 5 GPIO shim missing — install `rpi-lgpio` (+ `swig liblgpio-dev`, see §5); or `pip install spidev Pillow` |
| One LED dark | Reversed polarity (flip the LED) or open resistor joint |
| Camera "not detected" | Ribbon orientation/seating; only insert with power off; try `libcamera-hello` |
| Boot sound, then `-9985` / `paInvalidSampleRate` in logs | Audio pinned to the raw USB card — set `MIC_DEVICE_INDEX=-1` and `AUDIO_OUTPUT_DEVICE=-1` (route via PipeWire, §6) |
| Speaks the acknowledgement then goes silent; `[cast] Discovery error: No module named 'pychromecast'` | Cast enabled without the library — set `CAST_ENABLED=false` (§6) |
| `double free` / `Segmentation fault` / `Pa_CloseStream` abort | Old code — ensure the Pi has pulled the latest (single-stream recorder + reused wake-word model) |
| No mic input / wrong device | Recording captures silence — confirm `MIC_DEVICE_INDEX=-1`; test with `python -c "import sounddevice as sd,numpy as np; d=sd.rec(int(3*44100),samplerate=44100,channels=1,dtype='int16',blocking=True); sd.wait(); print('RMS',float(np.sqrt(np.mean(d.astype('f4')**2))))"` |
| Music plays but voice doesn't (or vice-versa) | PipeWire default sink not the UGREEN — `wpctl set-default <id>` (§6) |
| Vision burns API credits | Tune `CAMERA_COOLDOWN`, `CAMERA_MOTION_THRESHOLD`, `CAMERA_MAX_PER_HOUR` in `.env` |

---

## 10. Final assembly notes

- Mount the camera in the eye socket, the round display where the "machine-spirit eye" shows,
  the LEDs behind the red lenses, the mic in the nasal cavity, fan exhaust **away** from the mic.
- Hot-glue the breadboard/perfboard so jumper wires can't pull loose with the skull's movement.
- Leave a service loop of slack in the camera ribbon — it's the most fragile cable.
- The self-flickering candle LEDs are independent (their own power, no Pi control) — wire them
  straight to their supply.
- Once everything tests good, let the `omega7` service handle startup; you shouldn't need a
  keyboard/HDMI again.

The Omnissiah smiles upon a clean install. Praise the Machine God.
```
