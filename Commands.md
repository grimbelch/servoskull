# 💀 Omega-7 / Servo Skull — Standard Voice & Remote Command Reference

This document provides a comprehensive sitemap and reference of all standard voice commands, system controls, and web remote capabilities supported by the **Omega-7 AI Servo Skull** (Adeptus Mechanicus Cogitator Appliance).

---

## ⚡ Wake Words & Activation
You can activate the Servo Skull by speaking the active personality's wake word (customizable per personality via `WAKE_WORD_MODEL_<NAME>` in `.env` or `personalities/<key>/config.json`):
- **`"Servo-skull"`** *(Default for Omega-7 — `models/Servo_Skull.onnx`)*
- **`"Hey Buddy"`** *(Default for Jax — `models/Hey_Buddy.onnx`)*
- Built-in openWakeWord models such as **`"Hey Jarvis"`** can also be configured in `.env`.

> 💡 *Note: You can also trigger a wake sequence directly from the Cogitator Web Terminal (`https://<skull-name>.local:8080`) by clicking the **`Wake`** button.*

---

## 🔊 System & Volume Controls

| Command Category | Example Spoken Commands | Action |
| :--- | :--- | :--- |
| **Volume Level** | *"Set volume to 50%"* / *"Set volume to 80"* | Sets hardware output volume to an absolute percentage across PipeWire/PulseAudio/ALSA. |
| **Relative Volume** | *"Volume up"* / *"Volume down"* / *"Louder"* / *"Quieter"* | Increases or decreases output volume by 15%. |
| **Quiet Mode** | *"Enable quiet mode"* / *"Disable quiet mode"* | Suppresses non-essential spoken notifications and canned responses. |
| **Sleep Schedule** | *"Set sleep schedule from 10 pm to 7 am"* | Sets automatic quiet/dormancy hours. |
| **Mic Sensitivity** | *"Increase microphone sensitivity"* / *"Make mic less sensitive"* | Adjusts noise rejection & input threshold. |
| **Wake Sensitivity** | *"Set wake word threshold to 0.70"* / *"Make wake word more sensitive"* | Tunes openWakeWord detection threshold (0.25 – 0.90; default 0.65). |

---

## Doom on demand

After the wake word, ask Omega-7 to play. His eye shows the live game with the
map number at the top, health in red and armour in green. He starts at the
Hangar each time and leaves the idle screensaver rotation alone.

| Spoken command | What Omega-7 does |
| :--- | :--- |
| *"Play Doom"* | Plays the shareware episode and comments on what happens in his usual voice. |
| *"Play Doom quietly"* | Starts a new session with commentary off. |
| *"Stop narrating"* / *"Resume commentary"* | Changes narration for the current game. |
| *"Stop Doom"* / *"Stop playing"* / *"Stop the game"* | Ends the session and releases the eye. |

See [Doom setup](README.md#doom-on-demand) for the optional Pi packages.

## 🎲 The Bard's Tale (Omega-7 plays it himself)

Omega-7 plays the 1985 Apple II *Bard's Tale* on an emulated Apple IIe, showing the
game on his eye with the keys he presses above it and what he's doing below it, and
commenting aloud on notable moments.

By default (`BARDSTALE_MODE=hybrid`) a rule-based autopilot plays: it reads the
game's memory (position, facing, party HP/SP/gold, the city map) and the screen text,
fights with fixed tactics per class, flees fights it has learned are deadly, heals at
the temple, and at the Guild replaces fallen low-level heroes with newly created ones.
The language model only voices the commentary (a small text call) and handles a few
rare screens — the Review Board, Garth's shop, or anything unfamiliar. That costs
cents per hour. `BARDSTALE_MODE=llm` has the model decide every move instead
(`BARDSTALE_MODEL`, Sonnet by default; about $3–4 per hour).

| Spoken Command | Function |
| :--- | :--- |
| *"Play Bard's Tale"* / *"Resume Bard's Tale"* | Resumes the saved game (or starts one if there is none). |
| *"Start a new game of Bard's Tale"* | Starts over with the pre-built party (*A Team). |
| *"Stop the game"* / *"Quit Bard's Tale"* / *"Stop playing"* | Saves and stops. ("Stop playing music" still goes to Spotify.) |

Settings: `BARDSTALE_MODE` (hybrid), `BARDSTALE_STEP_SECS` (0.8; the autopilot's pace),
`BARDSTALE_NARRATOR_MODEL` (Haiku 4.5), `BARDSTALE_MODEL` (Sonnet 5; rescue turns and
llm mode), `BARDSTALE_MAX_MINUTES` (120; a session saves and stops after this),
`BARDSTALE_NARRATE_SECS` (45; minimum gap between spoken comments). What the autopilot
learns (buildings, dangerous monsters) is kept in `<data dir>/bardstale/knowledge.json`.
Web API: `GET /api/game/status`, `POST /api/game/start` (`{"new": true}` for a new
game), `POST /api/game/stop`.

---

## ⚙️ Voice & Personality Management

| Spoken Command | Function |
| :--- | :--- |
| **`"Rebuild your voice cache"`** / **`"Rebuild speech phrases"`** | Clears the voice phrase cache (`models/phrase_cache/`) and re-synthesizes all boot, wake, and cogitation phrases using the active ElevenLabs voice (`ELEVENLABS_VOICE_ID_<NAME>`) and model (`ELEVENLABS_MODEL`). |
| **`"Switch personality to Omega-7"`** | Activates the default Adeptus Mechanicus Servo-Skull persona (`"Servo-skull"`). |
| **`"Switch personality to Jax"`** *(aliases: `dog`, `puppy`)* | Switches to the upbeat Golden Retriever companion persona (`"Hey Buddy"`). |

---

## 🎲 Warhammer 40k, Necromunda & Wargaming Rules

The Servo Skull includes built-in rules reference engines and random dice generators for tabletop gaming:

### Rules Lookups
- **Warhammer 40k:** *"Look up Space Marine Armor Saves in 40k"* / *"Explain Oath of Moment"*
- **Necromunda:** *"What are the Gang Tactics for House Escher in Necromunda?"* / *"Look up Plasma Gun weapon stats in Necromunda"*
- **NetEpic / Epic 40k:** *"Look up Warlord Titan weapon stats in NetEpic"*
- **NetEA:** *"Explain assault phase rules in NetEA"*
- **Lore & Mechanicus:** *"Recite the Litany of Ignition"* / *"Who is Belisarius Cawl?"*

### Dice Generators & Auspex Scan
- **Dice Rolls:** *"Roll 3d6"* / *"Roll 3d6 needing 4"* / *"Roll 5 D6"*
- **Tabletop Combat Rolls:** *"Roll 5 40k armor saves with 3+ threshold and AP -2"*
- **Necromunda Dice:** *"Roll an ammo die"* / *"Roll an injury die"* / *"Roll a scatter die"*
- **Auspex Tactical Scan:** *"Run an Auspex scan"* *(Triggers sensor sweep SFX and visual telemetry)*

---

## 🎵 Music & Audio (Spotify Connect & Ambient Hymns)

| Spoken Command | Action |
| :--- | :--- |
| **`"Play [Song / Artist / Album] on Spotify"`** | Searches and streams music via Spotify Connect (Raspotify). |
| **`"Pause music"`** / **`"Resume music"`** | Controls active playback. |
| **`"Next track"`** / **`"Skip"`** | Skips to the next song in the playback queue. |
| **`"What song is playing?"`** | Reports active track, artist, and album details. |
| **`"Set Spotify volume to 75%"`** | Adjusts Spotify Connect daemon volume level. |
| **`"Play Mechanicus ambient hymns"`** | Streams grimdark background ambient soundscapes. |

---

## 👁️ Ocular & Camera Sensor Commands

| Spoken Command | Action |
| :--- | :--- |
| **`"What do you see?"`** / **`"Describe surroundings"`** | Captures a high-resolution camera frame and uses Claude Vision to describe the scene. |
| **`"Register face as [Name]"`** | Captures multi-pose face frames and saves identity to the local face registry (`face_rec.py`). |
| **`"Who do you see?"`** | Runs real-time face detection against registered identities. |
| **`"Register voice as [Name]"`** | Samples current speaker audio and registers speaker voice profile (`speaker_id.py`). |
| **`"Purge identity [Name]"`** | Deletes registered face/voice profiles and memories after confirming the 4-digit code shown on the physical eye display. |

---

## 🖥️ Face Display & Visual Telemetry (GC9A01 Round Panel)

| Command / Option | Action |
| :--- | :--- |
| **`"Play the glitch screensaver"`** / **`"Play the radar screensaver"`** *(48 built-in modules: `canticle_rain`, `golden_throne_ekg`, `titan_duel`, `gothic_broadside`, `galactic_orrery`, `votive_candle`, etc.)* | Plays the selected screensaver animation on the round face display. |
| **`"Rotate display 180 degrees"`** *(relative) / `"Rotate display to 180 degrees"` (absolute, any angle `0°–359°`)* | Adjusts panel orientation (`DISPLAY_ROTATION` / `DISPLAY_FINE_ROTATION`). |
| **`"Show display alignment grid"`** | Displays alignment crosshairs for physical bezel adjustment. |
| **`"Display artwork of [subject]"`** | Generates or fetches visual art to show on the round panel. |

---

## ⛅ Information, Weather, News & Proximity

| Spoken Command | Function |
| :--- | :--- |
| **`"What is the weather today?"`** | Fetches live weather forecast using Open-Meteo API. |
| **`"What's the weather in Seattle, WA?"`** | Fetches Open-Meteo weather for a named city (otherwise uses the unit's IP location). |
| **`"Search the web for [topic]"`** | Searches web using DuckDuckGo search engine. |
| **`"What's in the news today?"`** | Summarizes current global / tech headlines. |
| **`"Give me the daily briefing"`** | Provides weather, news, reminders, and daily Mechanicus litany. |
| **`"How far is the wall?"`** / **`"Get proximity reading"`** | Queries the VL53L1X laser rangefinder (0 - 8 meters). |

---

## 📝 Reminders, Timers & Memory Storage

| Spoken Command | Action |
| :--- | :--- |
| **`"Remind me to [task] in [X] minutes"`** | Schedules a background timer with audio notification. |
| **`"List reminders"`** | Reads out active pending reminders. |
| **`"Cancel reminder [ID]"`** | Removes a scheduled reminder. |
| **`"Remember that [fact]"`** | Stores long-term memory fact in SQLite (`~/.config/omega7/state.db`). |
| **`"What do you remember?"`** | Lists stored facts and owner profile information. |
| **`"Forget [fact]"`** | Removes entry from long-term memory. |

---

## 🕯️ Hardware Peripherals (Candles & 3D Printer)

| Spoken Command | Function |
| :--- | :--- |
| **`"Turn on candles"`** / **`"Turn off candles"`** | Controls GPIO transistor flicker candles (`CANDLE_PIN`). |
| **`"Check 3D printer status"`** | Queries Bambu Lab 3D printer status (print % / temp / ETA). |
| **`"Connect to Bambu printer at [IP]"`** | Configures Bambu MQTT connection. |
| **`"Cancel printer alerts"`** | Mutes recurring print completion notifications and clears the printer light on the right eye. |
| **`"Acknowledged"`** / **`"Got it"`** | Silences repeating reminders and clears every held light (finished print, printer fault, withheld announcements); anything silent mode withheld is read back. |

---

## 🛠️ System Maintenance Commands

| Spoken Command | Action |
| :--- | :--- |
| **`"Self update"`** | Pulls latest code from GitHub, installs Python dependencies, and restarts `omega7.service` / `omega8.service`. |
| **`"Reboot system"`** | Executes `sudo reboot` on the Raspberry Pi. |
| **`"Shutdown system"`** | Executes `sudo poweroff` on the Raspberry Pi. |

---

## 🌐 Useful SSH Terminal Commands

For administrators managing the skull via SSH (`ssh <user>@omega7.local`):

```bash
# Check service status
sudo systemctl status omega7

# View live system logs
journalctl -u omega7 -f

# Restart service cleanly
sudo systemctl restart omega7

# Force rebuild voice phrase cache
python3 -c "import shutil, os; shutil.rmtree(os.path.expanduser('~/Servoskull/models/phrase_cache'))"
