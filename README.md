<h1 align="center">Omega-7 — The AI Servo-Skull Assistant</h1>

<p align="center">
  <em>An autonomous Warhammer 40,000 machine-spirit running on a Raspberry Pi 5 — complete with edge neural biometrics, autofocus computer vision, a round ocular HUD, tabletop GM engines, and an HTTPS cogitator web remote.</em>
</p>

<p align="center">
  <img src="images/servoskull_hero_custom.jpg" width="100%" alt="Omega-7 Cybernetic Servo-Skull Assistant framed in a green-phosphor Mechanicus visor">
</p>

<p align="center">
  <a href="#build-your-own"><img src="https://img.shields.io/badge/Hardware-Raspberry%20Pi%205-C51A4A?style=for-the-badge&logo=raspberrypi&logoColor=white" alt="Raspberry Pi 5"></a>
  <a href="#architecture"><img src="https://img.shields.io/badge/Brain-Anthropic%20Claude-6E56CF?style=for-the-badge&logo=anthropic&logoColor=white" alt="Anthropic Claude"></a>
  <a href="#edge-biometrics"><img src="https://img.shields.io/badge/Edge%20Biometrics-ONNX%20%C2%B7%20Zero%20PyTorch-1F883D?style=for-the-badge&logo=onnx&logoColor=white" alt="ONNX Edge Biometrics"></a>
  <a href="#tabletop"><img src="https://img.shields.io/badge/Tabletop-40k%20%7C%20Necromunda%20%7C%20WFRP%204e-B5651D?style=for-the-badge" alt="Tabletop Rules"></a>
  <a href="#development"><img src="https://img.shields.io/badge/Tests-917%20on%20Pi%205-2EA44F?style=for-the-badge&logo=pytest&logoColor=white" alt="917 Pytest Passing on Pi 5"></a>
</p>

<p align="center">
  <a href="#capabilities">Capabilities</a> •
  <a href="#architecture">Architecture</a> •
  <a href="#edge-biometrics">Edge Biometrics</a> •
  <a href="#ocular-hud">Ocular HUD &amp; LEDs</a> •
  <a href="#tabletop">Tabletop &amp; Retro</a> •
  <a href="#home-audio">Home &amp; Audio</a> •
  <a href="#web-remote">Web Remote</a> •
  <a href="#build-your-own">Build Your Own</a>
</p>

> *"This unit serves the Omnissiah — and, in its infinite mercy, you."*

---

**Omega-7** is a 3D-printed Warhammer 40,000 servo-skull powered by a **Raspberry Pi 5** that sits on your desk, watches the room through an autofocus camera and laser rangefinder, recognizes who is speaking or sitting before it using on-device neural biometrics, and talks back out loud in character as a solemn, dry-witted Adeptus Mechanicus machine-spirit.

Say **"Servo-skull"** and it snaps awake with a white flash of its RGBW optic tubes, spins its circular IPS cogitator eye, sends your speech to a local Whisper server or streams it to OpenAI Realtime, thinks with Anthropic Claude across 50+ tools, and speaks back sentence-by-sentence while pulsing its iris to its voice. Prefer warm enthusiasm over grimdark reverence? Tell it to switch to **Jax** (*"Hey Buddy"*) and the skull transforms into a loyal Golden Retriever companion with its own voice, sound pack, canine eye animations, and curated tools.

Despite packing neural speaker verification, aligned face recognition, 48 procedural screensavers, a live HTTPS Web Remote PWA, and offline SQLite tabletop rules engines, the entire appliance runs comfortably at **~293 MiB RSS** on a **2 GiB Raspberry Pi 5** with **zero PyTorch dependencies**.

<p align="center">
  <img src="images/omega7_real_build.jpg" width="100%" alt="Live physical Omega-7 3D-printed servo-skull build with lit candles, GC9A01 cog eye, IMX708 camera, and glowing red RGBW optics">
</p>

---

<a id="capabilities"></a>
## ⚡ What It Does

| Domain | Highlights |
| :--- | :--- |
| **🗣️ Low-Latency Voice Loop** | Custom ONNX openWakeWord (*"Servo-skull"* / *"Hey Buddy"*) with PipeWire WebRTC AEC and raw-source barge-in, Silero VAD end-of-speech detection, **local Whisper (`STT_BASE_URL`)** or OpenAI Realtime WebSocket streaming, and sentence-streamed **ElevenLabs** TTS with automatic local **Piper ONNX** fallback. |
| **🧬 On-Device Neural Biometrics** | Apache-2.0 **WeSpeaker ResNet34-LM** (or fast **CAM++**) neural speaker verification + **YuNet 5-point `alignCrop` + SFace** on full-FoV 720p IMX708 autofocus frames + calibrated **VL53L1X** laser presence/departure tracking + **4-digit physical eye-code** root of trust. |
| **👁️ Round Ocular HUD & PIO Optics** | GC9A01 1.28" 240×240 SPI display with **11 switchable eye styles** (plus `shuffle`), **48 procedural screensavers**, **3D tumbling Necromunda & standard dice**, artwork projection, and UP alignment mode — paired with two Pi 5 RP1 PIO **SK6812 RGBW** status eyes and transistor-switched candle LEDs. |
| **🎲 Tabletop GM, Rules & Retro Play** | Offline SQLite rulebooks for **WFRP 4e** (with live **Foundry VTT MCP bridge** & campaign manager) and **Necromunda** (including gang books & combat helpers), Markdown rules for **Warhammer 40,000**, bundled **NetEA / NetEpic**, and an autonomous **Apple IIe *The Bard's Tale* (1985)** player rendered live on the eye. |
| **🏠 Smart Home, Fabricator & Media** | Allowlisted **Home Assistant** device/light/speaker/script control, **Bambu Lab** local MQTT 3D printer telemetry & voice pairing, **Spotify Connect** hands-free playback, Google Home casting, and a desired-state **BlueZ D-Bus** Bluetooth speaker manager that auto-reconnects dropped links. |
| **🌐 HTTPS Cogitator Web Remote** | Installable mobile PWA over TLS on port `8080`: live ocular/camera mirrors, vitals gauges, streaming vox transcript & browser mic upload, **Long-Term Memory Bank (`/memory`)**, **Biometric Identity Registry (`/biometrics`)**, **WFRP 4e Campaign Sheet (`/campaign`)**, and a first-boot Wi-Fi hotspot setup wizard. |

---

<a id="architecture"></a>
## 🏗️ System & Edge Biometrics Architecture

<p align="center">
  <img src="images/architecture_pipeline.png" width="100%" alt="Omega-7 System and Edge Biometrics Architecture Diagram">
</p>

### Engineering Highlights
- **Lean Edge Inference Footprint:** Wake-word inference (`openWakeWord`), speech slicing (`Silero VAD`), neural speaker embeddings (`WeSpeaker ResNet34-LM` / `CAM++`), and optional custom face embedders run on `onnxruntime` CPU sessions (`allow_spinning=0` on VAD, speaker ID, and custom face sessions, with CPU memory arena disabled on speaker ID), while bundled YuNet + SFace run on OpenCV DNN (`cv2.dnn`) — keeping live RSS around ~293 MiB on a 2 GiB Pi 5 with zero PyTorch dependencies.
- **Local intents (`core/intents.py`)** handle dice rolls, Spotify transport and volume, eye styles, screensavers, *Doom* and *Bard's Tale* controls, personality switches, volume, mic and wake tuning, quiet hours, and confirmations on the device.
- **Sentence-Streamed Replies & Prompt Caching (`core/llm.py`, `core/speech_stream.py`):** Claude responses stream directly into sentence chunks for TTS playback while the remainder is still generating, keeping perceived response latency tight while caching the static persona prompt.
- **Appliance Hardening:** Systemd watchdog integration (`core/watchdog.py`, fed exclusively from the main loop), Pi 5 thermal monitoring (`≥ 80°C` spoken alerts), firmware under-voltage detection (`vcgencmd get_throttled`), SQLite WAL storage under `~/.config/omega7/state.db`, and atomic crash-safe writes for profiles and galleries.

---

<a id="edge-biometrics"></a>
## 🧬 Edge Biometrics, Presence & Physical Trust

Omega-7 knows *who* it is talking to — and just as importantly, knows when it is **unsure** — without ever sending biometric data to the cloud or weakening physical security.

### 1. Neural Voice Identification (`core/speaker_id.py`)
- **Apache-2.0 ONNX Embeddings:** Defaults to **WeSpeaker ResNet34-LM** (256-D) with an optional fast **`campplus`** (512-D) or custom **`onnx`** toggle (`SPEAKER_MODEL`). Extracts 80-mel Kaldi fbank features (`kaldi-native-fbank`), slices voiced speech with Silero VAD, and caps runtime inference to bounded `≤ 3 × 3.5 s` windows so long answers or 10 MiB web uploads stay flat in RAM.
- **3-State Verdicts & Margin Gating:** Returns structured `accept` / `reject` / `abstain` verdicts with Top-1 vs Top-2 cosine margin checking (`SPEAKER_COSINE_THRESHOLD=0.45`, `SPEAKER_AMBIGUITY_BAND=0.10`, `SPEAKER_ID_MARGIN=0.06`). Short commands (`0.5–1.5 s`) may confirm a speaker, but only dependable speech (`≥ 1.5 s`) can decisively reject and evict continuity.
- **Safe Wake-Phrase Assist:** On clean idle wakes (never barge-in or web uploads), short commands can fuse the preceding wake-word audio *only* when the wake and command embeddings agree on the same speaker (`cos ≥ 0.40`).
- **Hardened Storage:** Multi-template galleries are stored atomically as pickle-free `.npz` archives (`speaker_embeddings.npz`) bound to a content fingerprint of the ONNX weights, with pinned SHA-256 download verification and rollback-safe 6-prompt enrollment.

### 2. Full-FoV IMX708 Optics & Aligned Face Recognition (`core/camera.py`, `core/face_rec.py`)
- **Full Field of View:** Configures `picamera2` on the IMX708's full-sensor `2304×1296` 2×2 binned mode scaled to `1280×720` RGB888 (avoiding libcamera's 1.5× cropped mode), waits cleanly for `AeState=Converged`, and runs non-blocking **`AfSpeed=Fast`** face-targeted autofocus (`~600 ms`, 2.5 s hard timeout) before resetting back to hyperfocal scene focus.
- **Single-Pass Alignment & Best-of-N:** Runs OpenCV **YuNet** 5-point landmark detection + `alignCrop()` into bundled Apache-2.0 **SFace** (or optional personal `edgeface_s` / custom 112×112 ArcFace ONNX via `FACE_EMBEDDER`). Spaced multi-frame capture picks the sharpest, most frontal face (`FACE_RECOG_MIN_IOD=18.0` px to ignore posters/TVs), and guided **3-stage multi-pose enrollment** saves raw un-warped 720p frames so future model upgrades re-embed cleanly.

### 3. Unified Identity State, Roles & Calibrated ToF Presence (`core/identity.py`, `core/db.py`)
- **Voice-First Fusion:** Voice drives `active_speaker`. A single-face camera match records `last_face` and **never** overwrites `active_speaker` directly — it may only confirm a clean, non-tied borderline voice lean within a 45 s window. A decisive voice `reject` immediately clears `active_speaker`.
- **24/7 Calibrated VL53L1X Presence:** Continuously polls the laser rangefinder even after the daily greeting fires and during sleep hours. Auto-learns static empty chairs when a camera check sees no face (stopping repeated wakes), protects explicit owner calibrations from the Web Remote, backs off cleanly on dark/blank frames (`60 s → 300 s`), and clears voice & face continuity after sustained physical departure (`TOF_DEPARTURE_SECS=20.0`).
- **Household Roles & Time-of-Day Greetings:** SQLite's `identities` table stores `owner`, `household`, and `guest` roles plus sanitized honorifics (`≤ 40` chars), driving both conversational persona prompts and time-aware greetings (*Good morning* / *Good afternoon* / *Good evening*). Speaker-attributed memory extraction prevents guest chatter from polluting the owner's long-term profile.

### 4. Physical 4-Digit Eye-Code Root of Trust
- Destructive and security-sensitive actions — **Web Remote sign-in**, **overwriting an existing face or voice profile**, and **irreversible identity purges** (whether requested by voice, Claude tool, or the Web Remote) — require a fresh 4-digit code rendered **only on the physical eye display**, never spoken aloud or written to logs.
- Because the eye code is never gated on voice or face recognition, a hoarse voice, haircut, or microphone swap can never lock the owner out of their own device.

---

<a id="ocular-hud"></a>
## 👁️ Ocular Display, 48 Screensavers & Optic LEDs

### Live Production Renders — Eye Styles & HUD Overlays

<p align="center">
  <img src="images/eye_styles_showcase.png" width="100%" alt="Live production renders of Omega-7 GC9A01 eye styles, Omnissiah boot glyph, and 3D Necromunda injury die">
</p>

The circular **GC9A01 1.28" IPS panel** (`240×240`, SPI0) is Omega-7's primary visual organ:
- **11 Switchable Eye Styles (`personalities/omega7/eyes/`):** Five core designs (`cog`, `auspex`, `aperture`, `noosphere`, `augmetic`) plus six mood-matched eyes (`vigilant`, `dutiful`, `fervent`, `suspicious`, `contemplative`, `melancholic`). Default **`shuffle`** rotates designs after screensavers and mood shifts; switch anytime by voice (*"Switch your eye to auspex"*).
- **Dynamic Activity Overlays:** Phosphor CRT Omnissiah boot glyph, pulsing Auspex scan, vision targeting crosshair, Spotify equalizer, bright green `▲` **UP Alignment Ring** for live hardware rotation calibration, DeviantArt RSS artwork projection, live *Bard's Tale* Apple IIe screen mirror, and **3D polygon-projected tumbling dice** (`core/dice3d.py`, `core/dice_faces.py`).

### Live Production Renders — 48 Built-In Screensavers

<p align="center">
  <img src="images/screensavers_showcase.png" width="100%" alt="Live production renders of 8 built-in Omega-7 screensavers across classic phosphor CRT and full-colour 40k lore packs">
</p>

When idle past `DISPLAY_IDLE_TIMEOUT`, Omega-7 cycles across **48 procedural screensavers** — **28 green-phosphor CRT displays** (`personalities/omega7/classic/`) sharing an afterglow/bloom/scanline compositor, and **20 full-colour Warhammer 40k simulations** (`personalities/omega7/lore/`). During sleep hours the panel sleeps automatically (`SLPIN` + backlight off), and when the rangefinder sees an empty room it drops to `DISPLAY_IDLE_FPS` to conserve power.

### Optic Status LEDs (Pi 5 RP1 PIO RGBW)

The two **SK6812 RGBW** LEDs inside the optic tubes (`GPIO 18`, driven directly through `/dev/pio0` at 50 FPS by [`core/eyes.py`](core/eyes.py) — wiring in [`EYE_WIRING.md`](EYE_WIRING.md)) leave mood to the round display and report world state instead. **Left eye = links**, **right eye = tasks**; at rest both breathe a faint ember on independent rhythms.

<details>
<summary><b>📋 Full Optic LED State &amp; Priority Layer Table (Health &gt; Activity &gt; Confirm &gt; Blip &gt; Status &gt; Ember)</b></summary>

| Condition | Eyes | Light Pattern |
| :--- | :--- | :--- |
| **Overheating / Under-voltage** | Both | Orange pulse (overheating) / sharp amber flicker (brownout) — overrides all layers |
| **Wake word heard** | Both | Brief white flash, like an eye opening |
| **Thinking / Speaking** | Both | Slow left–right ping-pong (thinking) / voice-amplitude modulation (speaking) in mood colour |
| **Waiting for confirmation** | Both | Amber blink (spoken yes/no or 4-digit eye code) |
| **Bluetooth speaker connected / dropped / reconnecting** | Left | Two quick blue blinks → dim steady blue / fading blue blink / slow blue blink |
| **Casting to Google speaker** | Left | Dim steady violet |
| **Internet unreachable** | Left | Amber flicker |
| **3D print running / paused / finished / fault** | Right | Cyan breathing / steady cyan / held green pulse / held amber double-blink |
| **Reminder due / Silent-mode withheld notices** | Right | White blink until acknowledged / held slow white pulse |

Multiple waiting tasks take turns on the right eye. Held alerts clear when you say *"Acknowledged"* (playing any withheld silent-mode notices) or when announced while the rangefinder detects presence; alerts announced to an empty room repeat when someone returns. Sleep hours dim LEDs to 25% and stop blinking; silent mode and empty rooms dim to 50%.

</details>

---

<a id="tabletop"></a>
## 🎲 Tabletop Wargaming, RPG GM & Retro Gaming

### Offline Rules Engines & 3D Dice
- **Warhammer Fantasy Roleplay 4th Edition (`games/wfrp/`):** Full Gamemaster persona, SQLite-backed structured rulebook tables (`games/wfrp/extract/`), character generation, combat & spell/prayer lookups, persistent campaign journals, and an interactive **Campaign Sheet (`/campaign`)** in the Web Remote.
- **Foundry VTT Live Bridge ([`FOUNDRY_VTT_BRIDGE.md`](FOUNDRY_VTT_BRIDGE.md)):** Opt-in (`FOUNDRY_MCP_ENABLED=true`) stdio JSON-RPC bridge to `foundry-mcp-server` letting Omega-7 inspect live scenes, tokens, and character sheets directly inside your open Gamemaster browser tab — degrading gracefully to narration if the tab closes.
- **Necromunda (`games/necromunda/`):** Reproducible SQLite rules database rebuilt from your PDFs (`python -m games.necromunda.extract.ingest`), gang-book support (equipment, skills, weapon traits, trading post), attack resolvers, and **3D tumbling Injury, Ammo/Firepower, and Scatter dice** rendered on the eye HUD.
- **Warhammer 40,000, NetEA & NetEpic:** Fast offline Markdown rule search for 40k (ingested from your own PDFs) plus bundled fan-made **NetEpic** and **Net Epic Armageddon** libraries.

### Doom on demand

Say *"Play Doom"* to watch Omega-7 play the eight main maps of the shareware episode on his eye. He follows map waypoints and reacts to live game state. He starts each map with a fresh inventory and retries once if he dies or gets stuck. *"Stop Doom"* ends the session. Idle time never starts a game.

His usual voice reads short reactions to events such as picking up a key, spotting an imp or taking damage. Game audio stays off. Commentary pauses during sleep hours and Spotify playback. The idle chatter mute stays as configured. Say *"Play Doom quietly"* for a game without commentary, or *"Stop narrating"* and *"Resume commentary"* while he plays.

On a 64-bit Pi with Debian's `non-free` repository enabled, run these optional setup commands from the project root.

```sh
sudo apt-get install --no-install-recommends doom-wad-shareware
.venv/bin/python -m pip install --only-binary=:all: vizdoom==1.3.3
```

The game data stays on the Pi. `DOOM_WAD` defaults to `/usr/share/games/doom/doom1.wad`. The default minimum gap between comments is 22 seconds (`DOOM_NARRATE_SECS`) and the session limit is 25 minutes (`DOOM_MAX_MINUTES`). Set either to zero to disable commentary or the time limit, respectively.

### Autonomous *The Bard's Tale* (1985, Apple IIe)
Tell Omega-7 *"Play Bard's Tale"* and it boots an emulated **Apple IIe** inside MAME (`games/bardstale/`), projects the live game viewport onto its circular eye display (with keypresses above and current objective below), and explores Skara Brae by itself while delivering occasional dry Mechanicus commentary aloud.
- **`BARDSTALE_MODE=hybrid` (default):** A deterministic autopilot reads Apple IIe RAM & screen text for movement, combat, healing, and Guild recovery while Claude narrates highlights and rescues rare menus — costing only cents per hour.
- **`BARDSTALE_MODE=llm`:** Claude drives every move directly from vision captures. Progress persists automatically via MAME save states across sessions.

---

<a id="home-audio"></a>
## 🏠 Smart Home, 3D Printer & Audio

- **Scoped Home Assistant Integration ([`HOME_ASSISTANT.md`](HOME_ASSISTANT.md)):** Reads allowed entities and controls lights, media players, and explicitly allowlisted scripts via `~/.config/omega7/home_assistant.json` + a `chmod 600` token file. Enforces strict per-entity action allowlists, rejects HTTP redirects, never retries mutations, and uses `audio_target_aliases` so household speaker commands never collide with local Spotify/volume shortcuts.
- **Bambu Lab 3D Printer Monitor (`core/bambu_ctrl.py`):** Local TLS MQTT client tracking active print percentage, remaining time, nozzle/bed temps, and HMS error codes — driving the right optic LED and vocalizing completion or faults, complete with hands-free step-by-step voice pairing (*"Connect to a new 3D printer"*).
- **Spotify Connect & BlueZ D-Bus Reconciler (`core/spotify_ctrl.py`, `core/bt/`):** Hands-free Spotify search, playback, track queries, and volume ducking during speech. On Linux (`BLUETOOTH_BACKEND=dbus`), a dedicated asyncio BlueZ D-Bus manager holds your paired speaker as a desired state, automatically reconnects dropped links, and keeps Omega-7's own voice pinned to its local speaker (`VOICE_OUTPUT_DEVICE`) unless explicitly routed elsewhere.
- **Local or Cloud Speech Pipeline (`core/transcribe.py`, `core/tts.py`, `core/vad.py`):** Point `STT_BASE_URL` at a local OpenAI-compatible Whisper box (such as **Speaches**) for zero-cost GPU transcription after speech capture, or stream live over OpenAI's realtime WebSocket with batch fallback. Speech synthesis supports ElevenLabs (including bracketed vocal direction tags on v3/v4 models) with disk-cached canned phrases and automatic fallback to offline **Piper ONNX** (and OS `espeak` as a final safety net).
- **Switchable Personalities (`personalities/`):** Say *"Switch personality to Jax"* (or run `./switch-personality`) to swap between **Omega-7** (*"Servo-skull"*) and **Jax** (*"Hey Buddy"*, an upbeat Golden Retriever companion with its own voice, playful sound effects, canine eye display, and safe toolset).

---

<a id="web-remote"></a>
## 🌐 Adeptus Mechanicus Web Remote

Omega-7 hosts a mobile-friendly, installable **HTTPS PWA** on port `8080` (`https://omega7.local:8080`), authenticated with a **4-digit eye access code** (*"Show the web access code"*), HttpOnly `SameSite=Lax` cookies, CSRF checks, and per-route body limits. *(Views below are rendered directly from the live `core/web.py` interface with in-universe demo profiles.)*

### Main Cogitator Terminal (`/`)
<p align="center">
  <img src="images/web_remote_preview.jpg" width="96%" alt="Omega-7 Adeptus Mechanicus Web Remote Cogitator Terminal rendered with demo telemetry">
</p>

### Biometric Identity Registry (`/biometrics`)
<p align="center">
  <img src="images/web_remote_biometrics.png" width="96%" alt="Omega-7 Web Remote Biometric Identity Registry rendered from the live interface with demo profiles">
</p>

- **Cogitator Terminal (`/`):** Live MJPEG mirror of the physical round eye display, on-demand camera snapshots, CPU / temperature / RAM / storage / power-supply / Bambu printer gauges, laser rangefinder bar, link-health pill, streaming Vox Channel with history & browser mic recording, screensaver launcher, and live telemetry console with tail-follow toggle.
- **Biometric Identity Registry (`/biometrics`):** Live `active_speaker` / `last_face` / VL53L1X state, **Calibrate Empty Scene** (3 s step-clear countdown + Reset ToF), owner/household/guest profile & honorific editor, read-only **Test Face** & **Test Voice** diagnostics (browser mic or `.wav` upload) with single-consume TTL-staged **Add Sample** confirmation, main-loop serialized guided **Enroll Face / Voice**, and **Purge** routed strictly through physical 4-digit eye-code confirmation.
- **Long-Term Memory Bank (`/memory`):** Inspect, add, edit, and delete both explicit long-term facts and auto-extracted world facts per personality.
- **WFRP 4e Campaign Manager (`/campaign`):** Manage active campaigns, party character sheets, trappings/weapons/armour/spell modals, NPC rosters, and session timelines.
- **First-Boot Hotspot Setup Wizard:** On an unconfigured unit or lost Wi-Fi, Omega-7 raises the `Omega-7-Setup` WPA2 hotspot, shows its one-time password and HTTPS gateway address (`https://10.42.0.1:8080` under NetworkManager's default shared hotspot IP; accept the self-signed certificate) on the physical eye, and walks you through Wi-Fi, owner profile, personality, and live API key verification.

---

## 🗣️ Voice Command Quick Reference

See [`Commands.md`](Commands.md) for the extended command guide. Highlights:

<details>
<summary><b>👁️ Vision, Biometrics &amp; Security</b></summary>

- **Vision:** *"What do you see?"* · *"Describe the room"*
- **Enrollment:** *"Register my face as [Name]"* · *"Register my voice as [Name]"* *(overwriting an existing profile requires reading the 4-digit physical eye code)*
- **Purge:** *"Purge your memory of [Name]"* *(requires 4-digit physical eye code)*
- **Web Remote Sign-In:** *"Show the web access code"* *(displayed only on the eye screen)*
- **Rangefinder:** *"How close am I?"* · *"Check distance"*

</details>

<details>
<summary><b>🖥️ Eye Styles, 48 Screensavers &amp; Hardware Calibration</b></summary>

- **Eye Styles:** *"Switch your eye to auspex"* · *"Use the aperture eye"* · *"Switch your eye to shuffle"*
- **Screensavers:** *"Play the glitch screensaver"* · *"Play the radar screensaver"* · *"Play the votive candle screensaver"* *(48 classic + lore animations; also selectable from the Web Remote)*
- **Artwork:** *"Display artwork of an Imperial Knight"*
- **Rotation Calibration:** *"Show me up on the display"* · *"Rotate eye display 15 degrees clockwise"*
- **Audio / Wake Tuning:** *"Make the mic more sensitive"* · *"Set wake word threshold to 0.60"* · *"Set voice wait to 2 seconds"*

</details>

<details>
<summary><b>🎲 Tabletop Rules, 3D Dice, Doom &amp; The Bard's Tale</b></summary>

- **Active Game:** *"We are playing Necromunda"* · *"We're playing WFRP"* · *"We are playing Warhammer 40k"*
- **3D &amp; Standard Dice:** *"Roll 2d6"* · *"Roll three injury dice"* · *"Roll a scatter die"* · *"Roll 5 armor saves"* *(with 40k active)*
- **Rules Lookups:** *"What does Blaze do in Necromunda?"* · *"Look up plasma pistol Trading Post cost"* · *"Explain Oath of Moment in 40k"* *(with 40k active)*
- **Doom** · *"Play Doom"* · *"Stop narrating"* · *"Resume commentary"* · *"Stop Doom"*
- **The Bard's Tale:** *"Play Bard's Tale"* · *"Start a new game of Bard's Tale"* · *"Stop playing"*

</details>

<details>
<summary><b>🏠 Home Assistant, Bambu Printer, Spotify &amp; Bluetooth</b></summary>

- **Home Assistant:** *"Turn on the couch lamp"* · *"Set the outdoor lights to 30 percent"* · *"What is the thermostat temperature?"* · *"Run the Good Night script"*
- **3D Printer:** *"Check 3D printer status"* · *"Connect to a new 3D printer"* · *"Acknowledged, clear alerts"*
- **Spotify &amp; Audio:** *"Play Warhammer 40k Mechanicus soundtrack"* · *"What song is playing?"* · *"Set Spotify volume to 50"* · *"Set volume to 65"*
- **Bluetooth &amp; Cast:** *"Scan for Bluetooth speakers"* · *"Connect to speaker [name]"* · *"Set cast speaker to Living Room"*

</details>

<details>
<summary><b>🧠 Memory, Reminders, Personas &amp; System</b></summary>

- **Memory &amp; Briefing:** *"Remember that I play House Van Saar"* · *"Give me my daily briefing"* · *"Address me as Archmagos"*
- **Reminders &amp; Quiet Hours:** *"Remind me to check the printer in 20 minutes"* · *"Enable silent mode"* · *"Set sleep schedule from 10 pm to 7 am"*
- **Personalities:** *"Switch personality to Jax"* · *"Switch personality to Omega-7"*
- **System:** *"Self update"* · *"Reboot system"* · *"Power off"* · *"Rebuild your voice cache"*

</details>

---

<a id="build-your-own"></a>
## 🛠️ Build Your Own

Full hardware guides and wiring schematics live directly in this repository:

| Guide | What It Covers |
| :--- | :--- |
| **[`Shopping list.md`](<Shopping list.md>)** | Bill of materials (~$167 core electronics, excluding the GC9A01 round display) around the [Servo Skull LED Candlelit Lantern 3D print](https://www.printables.com/model/1457078-servo-skull-led-candlelit-lantern): Pi 5 (4 GB recommended; runs comfortably at ~293 MiB RSS on 2 GB), Official Active Cooler, 27 W PD supply, GC9A01 1.28" IPS, Arducam IMX708 Wide AF, VL53L1X ToF, UGREEN USB audio, mic & speakers. |
| **[`PI_SETUP_GUIDE.md`](PI_SETUP_GUIDE.md)** | Raspberry Pi OS 64-bit (Debian 13 *Trixie*, Python 3.13, PipeWire) flashing, annotated 40-pin GPIO map, audio routing, and step-by-step chassis assembly. |
| **[`EYE_WIRING.md`](EYE_WIRING.md)** | Two 5 V SK6812 RGBW optic pixels on `GPIO 18` via a Smart LED level shifter + 330 Ω resistor + 1000 µF cap, driven by Pi 5 RP1 PIO (`/dev/pio0`). |
| **[`PI_SETUP_GUIDE.md §4.7`](PI_SETUP_GUIDE.md#47-candle-leds-self-flickering-gpio-switched--candlespy)** | Active **GPIO 17** 2N2222 transistor low-side switch for self-flickering votive candle LEDs (`core/candles.py`). *(Legacy [`CANDLE_WIRING.md`](CANDLE_WIRING.md) documents an unused WS2812B addressable-candle build on GPIO 18 that conflicts with the SK6812 eye LEDs.)* |
| **[`HOME_ASSISTANT.md`](HOME_ASSISTANT.md)** | Allowlisted Home Assistant entity configuration (`home_assistant.example.json`) and private token setup. |
| **[`FOUNDRY_VTT_BRIDGE.md`](FOUNDRY_VTT_BRIDGE.md)** | Installing `foundry-mcp-server` on the Pi and connecting a live Foundry VTT Gamemaster browser session. |

### Quickstart on Raspberry Pi 5 (Debian 13 *Trixie* 64-bit)

```bash
git clone https://github.com/grimbelch/servoskull.git ~/Servoskull
cd ~/Servoskull
cp .env.example .env
# Edit .env: uncomment ANTHROPIC_API_KEY and OPENAI_API_KEY (or local STT_BASE_URL),
# OR leave the API keys commented out to configure them via the Hotspot Setup Wizard.
# Set MIC_DEVICE_INDEX (-1 for PipeWire default) and flip optional hardware flags:
#   DISPLAY_ENABLED=true  CAMERA_ENABLED=true  PROXIMITY_ENABLED=true  CANDLE_ENABLED=true
bash pi_setup.sh
sudo systemctl start omega7
```

`pi_setup.sh` enables SPI0/I2C1, installs system packages (including PipeWire, OpenCV, `lgpio`, and MAME), creates `.venv` with ONNX-only `openwakeword` + `kaldi-native-fbank` + `onnxruntime`, downloads the openWakeWord feature extractors and local Piper voice model, and installs + enables `omega7.service` (start it afterward with `sudo systemctl start omega7` or reboot). On first boot with API keys left commented out (or without Wi-Fi), connect to **`Omega-7-Setup`** using the password printed on the eye, then open **`https://10.42.0.1:8080`** (accept the self-signed TLS certificate) to complete the **Hotspot Setup Wizard**.

<details>
<summary><b>⚙️ Key Configuration Settings (environment / <code>.env</code> → <code>settings.json</code> → built-in default)</b></summary>

| Variable | Default | Purpose |
| :--- | :--- | :--- |
| `ANTHROPIC_API_KEY` / `CLAUDE_MODEL` | `claude-sonnet-5-5` | Core reasoning, tools, vision, and narration |
| `OPENAI_API_KEY` / `STT_STREAMING` / `STT_STREAMING_MODEL` | `true` / `gpt-4o-mini-transcribe` | Realtime WebSocket speech-to-text (batch `whisper-1` fallback) |
| `STT_BASE_URL` / `STT_LOCAL_MODEL` | *(unset)* / `Systran/faster-distil-whisper-large-v3` | Optional local OpenAI-compatible Whisper server (e.g. Speaches) tried first |
| `TTS_BACKEND` / `ELEVENLABS_MODEL` | `elevenlabs` / `eleven_turbo_v2` | Cloud TTS (`eleven_v4_turbo` enables vocal tags) with automatic local `piper` fallback |
| `MIC_DEVICE_INDEX` / `VOICE_OUTPUT_DEVICE` | `-1` / `-1` | PipeWire audio capture & pinned local speaker output |
| `SPEAKER_MODEL` / `SPEAKER_COSINE_THRESHOLD` | `resnet34` / `0.45` | Neural ONNX voice embedder (`resnet34`, `campplus`, or custom `onnx`) |
| `FACE_EMBEDDER` / `FACE_COSINE_THRESHOLD` | `sface` / `0.363` | Face embedder (`sface` Apache-2.0 default, optional `edgeface_s` / `onnx`) |
| `CAMERA_ENABLED` / `CAMERA_CAPTURE_WIDTH`×`HEIGHT` | `false` / `1280`×`720` | Full-FoV IMX708 2304×1296 binned optics & fast face AF |
| `PROXIMITY_ENABLED` / `TOF_DEPARTURE_SECS` | `false` / `20.0` | VL53L1X laser rangefinder presence, arrival edges & departure clearing |
| `DISPLAY_ENABLED` / `DISPLAY_FPS` / `CANDLE_ENABLED` | `false` / `15` / `false` | GC9A01 round SPI eye panel, screensavers, quiet-hours sleep & GPIO 17 candles |
| `BLUETOOTH_BACKEND` | `dbus` | Desired-state BlueZ D-Bus speaker manager (`cli` `bluetoothctl` fallback) |
| `FOUNDRY_MCP_ENABLED` / `BARDSTALE_MODE` | `false` / `hybrid` | Live Foundry VTT GM bridge and autonomous Apple IIe *Bard's Tale* mode |

</details>

---

## 📚 Offline Rules Library (Bring Your Own Books & Modules)

Copyrighted Games Workshop and Cubicle 7 rulebook text is **not** distributed in this repository (every local rules path below is git-ignored). Build them from PDFs or Foundry VTT modules you own (for WFRP 4e, copy `core.json` to the Pi and run the Python ingest there so you don't overwrite live campaign state in `skull_campaigns.db`):

| Game | Local Build Command | Output |
| :--- | :--- | :--- |
| **Warhammer 40,000** | `python games/ingest_pdf.py rules "/path/to/40k PDFs" --rules-dir games/warhammer40k` | `games/warhammer40k/rules/` (Markdown) |
| **Necromunda** | `python -m games.necromunda.extract.ingest "/path/to/rulebook.pdf"` | `~/.config/omega7/necromunda_rules.db` (SQLite) |
| **WFRP 4e** | Export on desktop: `node games/wfrp/extract/foundry_export.cjs --module <Foundry>/Data/modules/wfrp4e-core --out core.json`, then run on the Pi: `python -m games.wfrp.extract.rulebook.foundry core.json` *(adventure modules: [`games/wfrp/extract/README.md`](games/wfrp/extract/README.md))* | `~/.config/omega7/campaigns/skull_campaigns.db` (`rule_*` SQLite tables) |
| **NetEA &amp; NetEpic** | Included in repo (fan-made community editions) | `games/netea/rules/`, `games/netepic/rules/` |

---

## 📁 Repository Layout

```text
core/                        Main Python application package
  main.py                    Wake-word loop, local intent handlers, main-loop scheduler
  brain.py / tools_schema.py Claude conversation, 50+ tools, dynamic persona & identity prompts
  llm.py / speech_stream.py  Anthropic streaming client (prompt caching) & sentence slicer
  wake_word.py / vad.py      openWakeWord ONNX & Silero VAD speech slicing
  transcribe.py / tts.py     Local/Realtime Whisper STT; ElevenLabs & Piper ONNX TTS
  audio.py / sfx.py          PipeWire audio capture/playback & sound-effect mixer
  speaker_id.py              Neural ONNX speaker ID (WeSpeaker ResNet34-LM / CAM++, .npz)
  face_rec.py / camera.py    IMX708 full-FoV 720p Fast AF, YuNet alignCrop & SFace / ONNX
  identity.py / proximity.py Unified 3-state identity machine & calibrated VL53L1X monitor
  display.py                 GC9A01 240×240 SPI HUD driver & overlay router
  dice3d.py / dice_faces.py  Polygon-projected 3D tumbling Necromunda & standard dice
  eyes.py / eye_states.py    Pi 5 RP1 PIO RGBW optic LEDs (pure 50 FPS state layers)
  eye_watch.py / notices.py  Hardware/network/printer status watcher & held notice queue
  candles.py / quiet.py      GPIO 17 transistor candles, silent mode & sleep schedule
  home_assistant.py          Allowlisted Home Assistant REST adapter
  bambu_ctrl.py              Bambu Lab local TLS MQTT 3D printer monitor
  spotify_ctrl.py / cast_audio.py  Spotify Connect & Google Home Chromecast output
  bt/                        Desired-state BlueZ D-Bus Bluetooth speaker reconciler
  web.py / app.js            HTTPS Cogitator Web Remote PWA (/, /memory, /biometrics, /campaign)
  db.py / memory.py / mood.py  SQLite WAL state (history, facts, reminders, identities)
  config.py / persona.py     Centralized configuration & owner profile loader
  temperature.py / watchdog.py  Thermal, under-voltage & systemd watchdog monitors

personalities/               Modular voice/display/tool personas
  omega7/                    Omega-7: 11 eye styles, 28 classic + 20 lore screensavers, boot glyph
  jax/                       Jax: Golden Retriever persona, sound pack & canine display

games/                       Tabletop rules engines & retro game agents
  wfrp/                      WFRP 4e GM engine, SQLite rules, campaign state & Foundry VTT MCP bridge
  necromunda/                Necromunda SQLite rules, gang books, dice & attack resolver
  bardstale/                 Autonomous Apple IIe The Bard's Tale player (MAME + hybrid bot)
  doom/                      On-demand ViZDoom player, round display and commentary
  netea/ & netepic/          Bundled fan-made Epic rulesets
  ingest_pdf.py              Offline PDF-to-Markdown rulebook ingestion tool

tests/                       917 unit & integration tests (on Pi 5) + bench_biometrics.py harness
pi_setup.sh                  One-shot Raspberry Pi 5 (Debian Trixie) installer
factory_reset.py             Full local data/biometrics wipe (preserves rules & code)
omega7.service               systemd service descriptor (omega8.service for a second unit)
```

---

<a id="development"></a>
## 🧪 Development & Testing

Every runtime file (SQLite `state.db`, voice/face profiles, sessions, campaigns, Home Assistant config) lives under `USER_DATA_DIR` (`~/.config/omega7`), keeping the repository clean.

```bash
# Run the full test suite (917 passing on Raspberry Pi 5; run on Pi/Linux for full socket & hardware coverage)
python -m pytest tests

# Benchmark face & voice recognition accuracy on local samples
python tests/bench_biometrics.py --help

# Safe deploy on the Pi (sync flushes SD writes before service restart)
cd ~/Servoskull && git pull --ff-only && sync && sudo systemctl restart omega7
journalctl -u omega7 -f
```

> **Note:** Never install `adafruit-blinka` on Pi 5 — it pulls `RPi.GPIO` over `rpi-lgpio` and breaks GPIO/display access. `requirements.txt` installs only the standalone Pi 5 PIO pixel writer (`adafruit-blinka-raspberry-pi5-neopixel`). See [`EYE_WIRING.md`](EYE_WIRING.md) for recovery steps if it is ever installed accidentally.

---

## ⚠️ Disclaimer & Notice

This is an unofficial, non-commercial personal fan project and is not affiliated with, endorsed by, or sponsored by Games Workshop Limited or Cubicle 7 Entertainment Ltd. *Warhammer 40,000*, *Necromunda*, *Warhammer Fantasy Roleplay*, *Adeptus Mechanicus*, and related names and marks are trademarks of their respective owners. Copyrighted rulebooks, Foundry modules, and emulator ROMs are **not** included in this repository and must be supplied locally by the owner.

---

<p align="center">
  <em>The Omnissiah smiles upon a clean install. Praise the Machine God.</em>
</p>
