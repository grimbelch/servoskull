# Home Assistant tools for Omega-7

The existing Claude conversation can read allowed HA entities and control lights,
speakers, and explicitly listed scripts. Personality, memory, STT and TTS stay in
Servoskull. This does not replace HA Assist's separate conversation agent.

## Installation on the skull

1. Copy `home_assistant.example.json` to `~/.config/omega7/home_assistant.json`
   (or the directory selected by OMEGA7_DATA_DIR). Review the URL and entity list.
2. Store an HA long-lived access token in `home_assistant.token` in that same
   directory, readable only by the service account (`chmod 600`). Alternatively
   set `token_file` in the JSON to an absolute private file path.
3. Restart the omega7 service after deploying the code and configuration.

Prefer a dedicated non-admin HA user for the token. HA tokens are not scoped by
this JSON: the allowlist is enforced by this Python adapter, not by HA's token
permissions. Never commit a token or put it in the example file.

An empty actions list grants read access only. Actions are individually listed
per entity; unsupported service domains cannot be called even if added to JSON.
There is no generic service-call, arbitrary URL, or arbitrary service-data tool.
Requests have a 12-second timeout, reject redirects, and never retry mutations.
A timeout can mean the request reached HA; ask for state instead of repeating it.
The model receives selected state attributes, not tokens or provider error bodies.

`audio_target_aliases` prevents named household speaker commands being captured
by the skull's local Spotify/volume shortcuts. Bare volume commands retain their
existing meaning. Update aliases when adding speakers.

## Examples

- Turn on the couch lamp.
- Set the outdoor lights to 30 percent.
- Pause the library speaker.
- Set the library speaker volume to 25 percent.
- Run the Good Night script.
- What is the thermostat temperature?
- How far along is Icarus?

The tool reports service acceptance separately from observed device state.
This implementation has not been exercised with live device actions.
