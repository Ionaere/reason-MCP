# reason-mcp (macOS fork)

Control **Reason** (Reason Studios) from Claude or any other MCP client.

> This is a fork of [igBerroteran/reason-MCP](https://github.com/igBerroteran/reason-MCP) by Igor Berroteran, who
> designed and wrote the MCP server, the Remote codec and the maps. The original targets Windows and Reason 13.
> This fork adds:
>
> * **macOS**: IAC Driver ports, an install script, used with Reason 14.1 on Apple silicon
> * **`scan_song`**: the whole song at once when work on it starts: signal path to the speakers, every mixer channel with its
>   devices and knob positions, loops, clips and automation by bar, controllers. Reads the saved file, usually in well under a second
> * **`song_structure`**: reads the whole rack from a saved `.reason` file (devices, cables, buses, tracks, controller mappings)
> * **`listen`** (macOS, experimental): records Reason's own sound and returns measurements and a spectrum picture
> * **`select_track` by name** that jumps straight to the track, also when several tracks share a name
> * complete mixer reads: the server asks the codec how much is still queued instead of guessing from silence

reason-mcp has two parts that talk to each other. One is an MCP server written in Python. The other is a custom
**Remote** control-surface codec that runs inside Reason. Remote is the official API that hardware controllers
(Mackie Control, Launchkey, …) use, so the codec never patches or injects anything into Reason.

```
Claude ──MCP (stdio)──> reason_mcp (Python)
                           │ SysEx  F0 7D 43 4D …          ▲ item state: remotable name,
                           ▼ (virtual MIDI ports)         │ value, text shown by Reason
                    Reason    ── Lua codec "Claude MCP" ───┘
                                 + remote maps (141 device scopes)
```

The codec reports what is mapped right now: the parameter name, its value and the text Reason shows. So the agent
always knows which controls exist for the selected device, and can drive them in a closed loop. For example, it
can set "Filter Freq" to exactly 600 Hz or "Tempo" to 140 BPM.

## What it can do

| Tool | What it does |
|---|---|
| `reason_status` | Connection, selected track/device, tempo, position, play/loop/click |
| `list_controls`, `get_control` | Parameters available **now** (the main surface follows the selected track's device) |
| `set_control` | Set by normalized `value` 0..1, or by `number` as displayed (Hz, ms, dB, %, BPM), using a closed-loop search |
| `press_control`, `nudge_control` | Buttons and delta (jog) controls |
| `transport` | play, stop, record, loop, click, undo, redo, tap tempo, all notes off, … |
| `set_tempo`, `locate`, `set_loop` | Exact tempo (incl. decimals), go to bar, loop locators |
| `select_track`, `track` | Next/previous track or by name (uses the order in the saved song); mute/solo/monitor/next patch |
| `mixer_overview`, `mixer_set`, `mixer_bank` | Main mixer (banks of 8 channels from the Remote Base Channel) |
| `listen`, `listen_result` | macOS: plays a range of bars, records Reason's own sound (ScreenCaptureKit, no audio driver), returns measurements and a spectrum picture. **Experimental** |
| `scan_song` | The whole last saved song in one report; `device=` gives every knob of one device or of a channel's whole chain. `reason_status` runs it automatically at the start and after another song was opened or saved |
| `song_structure` | Read-only view of the last saved `.reason` file: devices, cables, buses, tracks, controller mappings |
| `play_notes` | Play notes into the selected track |
| `catalog` | Offline list of mappable parameters per device |

Parameter changes made while Reason is recording (with automation recording enabled) are written as automation. Notes
are recorded too, so the agent can record parts and filter sweeps into a song.

### Devices, loops and clips: together with screen control

Reason's Remote API has no commands for creating devices, choosing loops or samples, or editing clips, so the tools
above cannot do these on their own. **An agent that can also control the screen can**, and the two work well together:
screen control makes the change, the MCP tools find the track, set the exact values and check the result.

Done this way with Claude (computer use, macOS, Reason 14.1):

* added effect devices and set them up
* created automation tracks for existing devices
* swapped loops in Dr. OctoRex and samples in Redrum
* drew automation and deleted clips

Screen control comes from your MCP client, not from this server. Reason's windows may flicker while it works. For
clients without it there is an experimental Windows helper in `scripts/` (see below).

## Requirements

* macOS 13+ with Reason 14.1, or Windows 10/11 with Reason 13 (the original target; this fork has not been tested on Windows)
* Python ≥ 3.10
* Virtual MIDI ports: the built-in IAC Driver on macOS, [loopMIDI](https://www.tobias-erichsen.de/software/loopmidi.html) on Windows (`winget install TobiasErichsen.loopMIDI`)
* An MCP client (Claude Code, Claude Desktop, …)

## Setup

### 1. Virtual MIDI ports

macOS: open *Audio MIDI Setup → Window → Show MIDI Studio → IAC Driver*, tick *Device is online* and add the four ports below.
Keep the default port `Bus 1` too: notes go through it.

Windows: create the four ports in loopMIDI (it does not allow `>` in names).

```
Claude to Reason
Reason to Claude
Claude to Reason Mixer
Reason to Claude Mixer
```

You can use other names; see *Configuration*.

### 2. Install the package and the Remote codec

macOS (needs [uv](https://docs.astral.sh/uv/)). Installs to `~/reason-mcp`, adds the surface to Reason and the server to Claude Desktop
(your old Claude settings are backed up); step 4 is then already done:

```bash
git clone https://github.com/Ionaere/reason-MCP.git
cd reason-MCP
bash install.sh
```

Windows:

```bash
git clone https://github.com/Ionaere/reason-MCP.git
cd reason-MCP
pip install -e .
python tools/install_remote.py      # copies codec + maps to %APPDATA%\Propellerhead Software\Remote
```

Restart Reason afterwards. Reason only reads codecs at start-up.

### 3. Add the control surfaces in Reason

*Preferences → MIDI → Remote keyboards and control surfaces → Add manually*

| Manufacturer | Model | In | Out |
|---|---|---|---|
| Claude | MCP | `Claude to Reason` | `Reason to Claude` |
| Claude | MCP Mixer | `Claude to Reason Mixer` | `Reason to Claude Mixer` |

* Notes on macOS: tick `Bus 1` under *Easy MIDI Inputs*. Your own keyboard can then stay the Master Keyboard.
* Notes on Windows: tick **Master Keyboard** for `Claude MCP`.
* Under *Easy MIDI Inputs*, untick the two `Reason to Claude…` ports. They carry Reason's own output.
* *Options → Surface Locking*: lock `Claude MCP Mixer` to **Master Section**. The lock is saved in the song,
  so set it once in your template. Without it the mixer tools see nothing.

### 4. Register the MCP server

Claude Code:

```bash
claude mcp add reason --scope user -- python -m reason_mcp
```

Claude Desktop (`claude_desktop_config.json`):

```json
{ "mcpServers": { "reason": { "command": "python", "args": ["-m", "reason_mcp"] } } }
```

Then ask the agent for `reason_status`.

## Configuration

Port names can be overridden with environment variables:
`REASON_MCP_OUT`, `REASON_MCP_IN`, `REASON_MCP_MIXER_OUT`, `REASON_MCP_MIXER_IN`.

`REASON_MCP_NOTES` is the MIDI port for notes (default `Bus 1` on macOS; empty = through the control surface).
`REASON_MCP_RECORDINGS` is the folder for `listen` recordings (default `~/reason-mcp/recordings`).

`listen` needs *System Settings → Privacy & Security → Screen & System Audio Recording*. Depending on how the server is
started, the entry is called `python3.12` or carries the name of your MCP client. macOS has one switch for screen and
sound: `listen` only takes Reason's sound, but anything else run by the same Python could then record the screen too.

## Regenerating the codec and maps

`tools/generate.py` builds the codec, the two remote maps and `src/reason_mcp/catalog.json` from your Reason
installation:

* Remotable item names per device come from Reason's bundled remote maps.
* The type of each item (button / value / delta / text) is inferred from the bundled codecs.
* The built-in Rack Extensions' `remote_implementation_chart` (Alligator, Pulveriser, The Echo) supply their parameters.

```bash
python tools/extract_strings.py "C:/Program Files/Propellerhead/Reason 13/Reason.exe" strings.txt   # optional
python tools/generate.py --strings strings.txt
python tools/install_remote.py
```

The optional strings file is a list of strings extracted from `Reason.exe`. With it, the generator fixes the
spelling and casing of item names. It also adds Document items that no bundled map uses, such as `Document Name`
and `Send All Notes Off`. Neither the strings file nor any Reason file is part of this repository.

## Tests

```bash
pip install -e ".[test]"
python -m pytest tests
```

The tests run the real Lua codec in Lua 5.1 (via `lupa`). Missing globals and per-call limits are set up the way
Reason sets them. On top of that, a full simulation goes MCP tool → SysEx → codec → fake Remote engine → state.

## Experimental: creating devices via UI automation (Windows)

Remote cannot create devices, so `scripts/ui.ps1` drives Reason's window directly with screenshots, clicks and
keystrokes. The device palette works this way: search, then **drag** the device into the sequencer. Double-clicking
does not create anything. `scripts/record_drums.py` and `scripts/record_wobble.py` are example sessions: they
record a half-time drum beat into Kong and a wobble bass (notes plus live filter automation) into Europa.

These scripts depend on screen coordinates and Reason's layout, and they take over the mouse while running. Treat
them as examples, not as a stable API.

## Notes for codec developers

What we learned while building this:

* Reason's Remote Lua is **5.1 without `pcall`** (`attempt to call global 'pcall' (a nil value)`).
* Callbacks that run too many instructions get the surface **inactivated** ("did not respond properly"). Keep
  `remote_init`, `remote_set_state` and `remote_deliver_midi` lean: no per-item `pairs` copies, and bounded work
  per call.
* `remote_deliver_midi` got a `max_bytes` budget of only **104 bytes** per call (~20 calls/s) in testing.
* Remote maps reject a remotable mapped twice in one scope, and **scope names are case-insensitive**
  ("Scope already defined" for `PX7` vs `px7`).
* Literal strings can be mapped to text items (`Map T6 "Some text"`). This is how the codec reports which device
  scope is active.
* The surface shown in *Add manually* uses the `description` of each port as its label; keep it short.

## Limitations

* The real range of a parameter is not exposed by Remote. `set_control(number=…)` searches against the displayed
  text and assumes it grows with the value.
* Third-party Rack Extensions without a bundled map have no mapped parameters.
* A full state dump of a large device takes ~10 s because of the 104-byte budget, and the first mixer read over 20 s.
* `song_structure` and `select_track` by name use the last **saved** song. Save after adding or renaming tracks.
* The `.reason` format is not documented; `scan_song` and `song_structure` only read it and may fail on other versions
  (checked with 184 songs saved by Reason 13.3, 14.0 and 14.1, up to 4 GB).
* `scan_song` shows knob positions of Rack Extensions, MClass EQ, Dr. REX, RV7000, ECF-42, DDL-1 and LM6. Other built-in
  devices are listed without knobs (read those live with `list_controls`), and VST settings stay private to the plug-in.
  For loops loaded from your own folders the file only gives the folder and the number of slices.
* On Windows notes only reach the selected track when `Claude MCP` is the Master Keyboard (Reason allows one).
* `listen` measures sound; it does not judge music. The key guess is rough, above all with percussive material.

## Disclaimer

Not affiliated with or endorsed by Reason Studios. "Reason", "Rack Extension" and device names are trademarks of
their respective owners. This project uses only the documented Remote control-surface mechanism. It contains no
Reason code.

## License

MIT. Original work © 2026 Igor Berroteran, see [LICENSE](LICENSE).
