# Omega-7 — The Servo Skull Assistant

<p align="center">
  <img src="images/servoskull_hero_custom.jpg" width="100%" alt="Omega-7 Cybernetic Servo-Skull Assistant">
</p>

<p align="center">
  <a href="#-what-it-does"><img src="https://img.shields.io/badge/Hardware-Raspberry%20Pi%205-red.svg?style=for-the-badge&logo=raspberrypi" alt="Raspberry Pi 5"></a>
  <a href="#-what-it-does"><img src="https://img.shields.io/badge/Brain-Anthropic%20Claude-7377AD.svg?style=for-the-badge&logo=anthropic" alt="Anthropic Claude"></a>
  <a href="#-tabletop-game-context--dice-simulator"><img src="https://img.shields.io/badge/Rules-Warhammer%2040k%20%7C%20Necromunda-green.svg?style=for-the-badge" alt="40k Rules"></a>
</p>

> *"This unit serves the Omnissiah, and, in its infinite mercy, you."*

---

An AI-powered **Warhammer 40,000 servo skull** that floats on your shelf, glares at you with glowing red optics, ignites its own candle flames when it wakes, and answers you out loud — in character as an ancient, Emperor-devoted machine-spirit. 

Powered by a **Raspberry Pi 5**, Omega-7 sees you through an autofocus camera, hears you through an embedded microphone, and speaks through a real voice. It knows tabletop rulebooks cold, plays music via Spotify Connect, monitors your 3D printer, simulates specialized dice rolls, and remembers your preferences.

Simply speak the wake phrase — **"Servo-skull"** — and it wakes, ignites its top-mounted candle LEDs, pulses its eye iris in time with its voice, and responds.

---

## ⚡ Key Capabilities

| Capability | Description |
| :--- | :--- |
| **🗣️ In-Character Voice AI** | Wakes to *"Servo-skull"*, processing queries with Anthropic Claude and speaking aloud via local Piper or ElevenLabs text-to-speech. Formal, archaic, and devoted to the Emperor. |
| **👁️ Computer Vision & Biometrics** | Arducam IMX708 autofocus camera for scene description (*"What do you see?"*), SFace facial recognition, and GMM voice profile identification. |
| **💡 Physical Eye HUD & Candle LEDs** | GC9A01 1.28" circular IPS panel "machine-spirit eye" with 6 dynamic HUD animation states, 51 screensavers, and **Live Visual UP Alignment Mode (`▲`)** for precision rotation. Transistor-switched flame LEDs ignite on wake and extinguish on sleep. |
| **📖 Offline Tabletop Rules Engine** | Instant lookup for **Warhammer 40,000 (11th ed.)**, **Necromunda**, **NetEpic**, and **Net Epic Armageddon** datasheets, stratagems, weapon traits, skills, and points. |
| **🎲 Tabletop Dice Simulator** | Intercepts dice requests (standard, firepower, injury, scatter, order, save) with sound effects and projects vector-drawn alphanumeric outcomes directly onto the eye HUD. |
| **🖨️ Bambu Lab 3D Printer Telemetry** | Secure local MQTT client monitoring active print progress, nozzle/bed temperatures, and vocalizing diagnostic HMS fault warnings. Includes **Step-by-Step Voice Pairing** (*"Connect to a new 3D printer"*). |
| **🎵 Spotify Playback & Bluetooth Control** | Hands-free music playback, live playback status queries (*"What song is playing on Spotify?"*), volume control, and Bluetooth speaker discovery/pairing. |
| **⚙️ Hands-Free Verbal Configuration** | Reconfigure system settings verbally: geocode weather locations (*"Set weather location to Seattle"*), adjust eye rotation, tune mic sensitivity, or change Google Home cast targets. |
| **🧠 Proactive Memory & Reminders** | Remembers facts across conversations, tracks personal preferences, maintains drifting personality states, and delivers daily morning briefings (weather + news). |
| **🌐 Adeptus Mechanicus Web Remote** | A green-phosphor cogitator terminal over HTTPS on port 8080 — live telemetry, feed mirrors, vox channel and mic streaming. Installs to a phone home screen. |

---

## 🌐 Adeptus Mechanicus Web Remote

<p align="center">
  <img src="images/web_remote_preview.jpg" width="800" alt="Adeptus Mechanicus Web Remote Terminal">
</p>

Omega-7 hosts a responsive, green-phosphor cogitator terminal accessible securely over HTTPS.

### Remote Features:
- **Ocular Feed Mirror**: Real-time MJPEG stream mirroring the physical circular GC9A01 eye screen (HUD states, screensavers, cog rotation, and artwork projections).
- **Secure Audio Capture**: Capture and stream browser microphone audio (WAV PCM 16kHz) securely over the network.
- **Vitals at a Glance**: CPU, core temperature, RAM, storage and printer gauges that turn amber then red as each one approaches trouble, plus the laser rangefinder, power-supply health, master, mood, silent mode and active game.
- **Link Health**: A pill in the top bar says whether what you are looking at is live, stale or offline — the first thing worth knowing over a flaky remote link.
- **Vox Log Channel**: Live streaming transcript of every verbal exchange, with quick rites, a copyable transcript, and a command line that remembers what you sent (`/` to focus, up/down to recall).
- **Remote Commands & Visual Emulation**: Inject direct text commands or trigger any of the 51 visual screensavers on demand.
- **Telemetry Console**: The unit's live log, with a follow toggle so an error stays on screen instead of scrolling away.
- **Install to a Home Screen**: A web-app manifest and cog icon, so the terminal opens full-screen from a phone like an app. The CRT scanline overlay can be switched off for daylight legibility, and the whole layout reorders itself for a narrow screen.

---

## 👁️ Machine-Spirit Eye HUD & Animations

<p align="center">
  <img src="images/cog_eye_preview.png" width="320" alt="Machine Spirit Eye HUD">
</p>

The circular GC9A01 IPS panel serves as Omega-7's main visual feedback element, dynamically updating across multiple states:

- **Praise the Omnissiah Logo**: The Mechanicus cog-skull struck onto the phosphor raster on boot and code updates, its bionic lens igniting in the mood colour.
- **UP Alignment Calibration Mode**: Bright green `▲` UP arrow and cyan compass ring pointing to 12 o'clock for real-time visual hardware display rotation.
- **Auspex Scan**: Concentric Noosphere beacon pulsing waves mapping surroundings.
- **Targeting Lock-On**: Floating crosshair tracking target focus during vision queries.
- **Equalizer Visualizer**: Bouncing frequency bars synchronized to Spotify playback.
- **Cogitation Gear**: Rotating bezel cog wheel spinning at 80°/sec during brain processing.
- **Vector Digit Projector**: High-tech segment lines drawing physical dice values.
- **Artwork Projector**: Direct DeviantArt RSS search fetching and displaying 40k and Necromunda fan art inside the mechanical lens aperture.

### Optic LEDs

The two RGBW LEDs in the optic tubes leave mood to the display and show the world around Omega-7 instead. The **left eye is links**, the **right eye is tasks**; at rest both glow a faint ember that breathes slowly, each eye on its own rhythm.

| When | Eyes | Light |
| :--- | :--- | :--- |
| Wake word heard | both | white flash, like an eye opening |
| Thinking (waiting on Claude, running tools) | both | slow left-right ping-pong in the mood colour |
| Speaking | both | follows the voice, in the mood colour |
| Waiting for a spoken yes/no (update, reboot, shutdown) | both | amber blink |
| Bluetooth speaker connected | left | two quick blue blinks, then dim steady blue |
| Bluetooth speaker dropped / reconnecting | left | one fading blue blink / slow blue blink |
| Casting to a Google speaker | left | dim steady violet |
| Cannot reach the internet | left | amber flicker |
| Print running / paused | right | cyan breathing / steady cyan |
| Print finished | right | green pulse, held |
| Printer fault | right | amber double-blink, held |
| Reminder due | right | white blink until acknowledged |
| Announcements withheld in silent mode | right | slow white pulse, held |
| Overheating | both | orange pulse, over everything |
| Under-voltage | both | a sharp amber flicker each time it happens |

Several tasks at once take turns on the right eye. A held light clears when you say "acknowledged" (Omega-7 then tells you anything silent mode withheld), or when it is announced while the rangefinder can see someone; announced to an empty room, it is repeated when someone next walks in. A new print clears the last one's light. Sleep hours dim everything to a quarter and stop the blinking; silent mode and an empty room dim it to half.

---

## 🗣️ Verbal Command Quick Reference

<details>
<summary><b>🎵 Music & Audio Control (Spotify & Bluetooth)</b></summary>

- **Play Music**: *"Play [song/artist/playlist]"*, *"Play Warhammer soundtrack"*
- **Track Status**: *"What song is playing on Spotify right now?"*, *"Who sings this track?"*
- **Playback**: *"Pause"*, *"Resume"*, *"Skip track"*
- **System Volume**: *"Set volume to 80"*, *"Louder"*, *"Quieter"*
- **Spotify Volume**: *"Set Spotify volume to 50"*
- **Bluetooth Pairing**: *"Scan for Bluetooth speakers"*, *"Connect to speaker [name/number]"*
</details>

<details>
<summary><b>⚙️ System & Hardware Verbal Configuration</b></summary>

- **Weather Location**: *"Set my location for weather to Seattle, WA"*, *"Change weather location to Chicago"*
- **Eye Rotation Calibration**: *"Show me up on the display"* (shows green UP arrow), *"Rotate eye display 15 degrees clockwise"*
- **Microphone Sensitivity**: *"Make microphone more sensitive to quiet speech"*, *"Increase noise rejection for a loud room"*
- **3D Printer Voice Pairing**: *"Connect to a new 3D printer"* (guided sequential setup: IP -> Serial -> Access Code)
- **Google Home Casting**: *"Set default cast speaker to Living Room Speaker"*, *"Disable audio casting"*
</details>

<details>
<summary><b>🎲 Tabletop Dice Roller & Rules Lookup</b></summary>

- **Standard Dice**: *"Roll 2d6"*, *"Roll a d20"*, *"Roll three d10s"*
- **Necromunda Special Dice**: *"Roll a Necromunda injury dice"*, *"Roll firepower"*, *"Roll scatter"*
- **Active Game Setting**: *"Set active game to Necromunda"*, *"We are playing Warhammer 40k"*
- **Warhammer 40,000**: *"What does [Ability/Stratagem] do?"*, *"Look up [Unit Name] stats"*
- **Necromunda**: *"What are the rules for [Weapon Trait/Skill]?"*, *"What does From the Shadows do?"*, *"Look up Trading Post cost for plasma pistol"*
</details>

<details>
<summary><b>👁️ Vision, Biometrics & 3D Printer Monitor</b></summary>

- **Describe Scene**: *"What do you see?"*, *"Describe the room"*
- **Biometric Calibration**: *"Register my face as [Name]"*, *"Calibrate your eye for [Name]"*
- **3D Printer Status**: *"What is the printer doing?"*, *"Check 3D printer status"*
- **Alert Suppression**: *"Acknowledged. Cancel the alerts."*
</details>

<details>
<summary><b>🖥️ Visual Screensavers & Artwork Projection</b></summary>

- **Trigger Screensaver**: *"Play the [screensaver_name] screensaver"*
  - *Available*: `titan_duel`, `space_hulk_auspex`, `gothic_broadside`, `warp_translation`, `tyranid_swarm`, `necron_awakening`, `inquisitorial_dossier`, `cathedral_rose`, `underhive_descent`, `dreadnought_wake`, `battlezone`, `asteroids`, `canticle_rain`, `warp_core`, `cogitator_terminal`, `votive_candle`, `imperial_chronometer`, and more (51 in total).
- **Project Artwork**: *"Display artwork of [Space Marine / Gang Name]"*
</details>

<details>
<summary><b>🧠 Reminders, Memory & System Operations</b></summary>

- **Reminders**: *"Remind me to check the stove in 20 minutes"*, *"What are my reminders?"*
- **Store Memory**: *"Remember that I play House Van Saar"*
- **Purge Biometrics**: *"Purge your memory of [Name]"*
- **System Commands**: *"Reboot system"*, *"Power off"*, *"Self update"*
</details>

---

## 🛠️ Build Your Own

Complete step-by-step documentation is included in the repository:

1. **Bill of Materials — [`Shopping list.md`](<Shopping list.md>)**
   - Complete hardware checklist (~$167 total for electronics).
   - Designed around the **[Servo Skull LED Candlelit Lantern 3D model](https://www.printables.com/model/1457078-servo-skull-led-candlelit-lantern)**.
   - Highlights: Raspberry Pi 5 (4GB), Official Active Cooler, 27W Power Supply, GC9A01 1.28" IPS Display, Arducam IMX708, VL53L1X Laser Rangefinder, UGREEN USB Sound Card, Candle LEDs.

2. **Step-by-Step Installation — [`PI_SETUP_GUIDE.md`](PI_SETUP_GUIDE.md)**
   - Full OS flashing, annotated GPIO pinout diagrams, one-shot installer (`pi_setup.sh`), PipeWire audio routing setup, and assembly guide.

---

## 📁 Repository Layout

```
core/                  Python application package
  main.py              Wake-word loop & orchestration
  brain.py             Claude conversation & tool dispatch
  tools_schema.py      Claude tool definitions
  llm.py               Anthropic API client (streaming, prompt caching)
  wake_word.py         openWakeWord engine ("Servo-skull")
  transcribe.py        Whisper speech-to-text
  tts.py               Piper & ElevenLabs voice engine
  speech_stream.py     Cuts a streaming reply into speakable sentences
  audio.py             PipeWire audio capture & playback
  camera.py            IMX708 vision & SFace facial recognition
  eyes.py / candles.py RGBW eye LEDs (Pi 5 PIO); candle transistor control
  eye_states.py        What the eye LEDs show: layers, colours, patterns (pure)
  eye_watch.py         Feeds the eye LEDs the state of speaker, printer, network...
  notices.py           Things waiting for you (a finished print) until dealt with
  display.py           GC9A01 circular display driver & HUD engines
  spotify_ctrl.py      Spotify Connect integration
  bambu_ctrl.py        Bambu Lab 3D printer MQTT client
  web.py               Adeptus Mechanicus HTTPS Web Remote (Port 8080)
  memory.py / mood.py  Persistent memory & drifting personality state
  db.py                SQLite state: history, facts, reminders
  config.py            Single source of truth configuration

personalities/         One folder per personality: persona, phrases, tools, screensavers
  omega7/              Omega-7 (screensavers in classic/ and lore/)
  jax/                 Jax, the dog
games/                 Tabletop engines & rules: wfrp/ (WFRP 4e GM), bardstale/,
                       netea/ and netepic/ (fan-made rules), ingest_pdf.py
tests/                 Unit tests (python -m pytest tests)
pi_setup.sh            One-shot Pi installer & service setup
omega7.service         systemd service descriptor (omega8.service: the second unit)
```

---

## 📚 Rules Library (not included)

The offline rules lookups read Markdown pages built from rulebooks **you own**. Games Workshop and Cubicle 7 text is copyrighted, so it is not in this repository: build it locally and keep it on the device (the paths are git-ignored).

| Game | Build from your PDFs into |
| :--- | :--- |
| Warhammer 40,000 | `python games/ingest_pdf.py warhammer40k "/path/to/40k PDFs"` → `games/warhammer40k/rules/` |
| Necromunda | `python games/ingest_pdf.py necromunda "/path/to/Necromunda PDFs"` → `games/necromunda/rules/` |
| WFRP 4e | `games/wfrp/extract` (see its README) → `games/wfrp/rules/` |

The fan-made NetEpic and NetEA rules are included. Run the ingest on a desktop (it needs `pymupdf4llm`), then copy the folders to the Pi.

## 📜 Requirements & Licensing

- **Hardware:** Raspberry Pi 5 (4 GB) + components listed in [`Shopping list.md`](<Shopping list.md>).
- **OS:** Raspberry Pi OS 64-bit (Debian *Trixie*, Python 3.13, PipeWire).
- **API Keys:** Anthropic Claude and OpenAI (Whisper speech-to-text) are required for the voice loop; ElevenLabs and Spotify are optional.

*The Omnissiah smiles upon a clean install. Praise the Machine God.*
