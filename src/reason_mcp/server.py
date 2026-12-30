"""MCP server that controls Propellerhead/Reason Studios Reason 13 through Remote.

Reason sees this server as two control surfaces ("Claude MCP" and "Claude MCP Mixer")
connected through loopMIDI ports. Everything goes through the official Remote API, so it is
stable across Reason updates and needs no patching of Reason itself.
"""

import importlib
import json
import os
import re
import subprocess
import sys
import threading
import time
from collections import Counter
from importlib import resources
from pathlib import Path

import mido
from mcp.server.fastmcp import FastMCP, Image

from . import listening
from . import scan as scanning
from . import protocol as P
from .link import SurfaceLink, find_port
from .songfile import Song

mcp = FastMCP(
    "reason",
    instructions=(
        "Controls Reason (Reason Studios) and reads its songs. ALWAYS start with reason_status, before the first answer "
        "about a song: it also returns a full scan of the open song (signal path to the speakers, every mixer channel "
        "with all devices and their knob positions, loops, clips, automation, controllers). Do this without being asked, "
        "as soon as the user mentions a song or project, and call scan_song again when a result carries a 'song_note' "
        "(another song was opened or the file was saved again). The scan shows the last save. "
        "The 'main' surface follows the selected track/device (transport + that device's parameters); the 'mixer' "
        "surface is locked to the Master Section (main mixer). list_controls shows the parameters available right now; "
        "names are Reason remotable item names."
    ),
)

MAIN = SurfaceLink(
    "main",
    os.environ.get("REASON_MCP_OUT", "Claude to Reason"),
    os.environ.get("REASON_MCP_IN", "Reason to Claude"),
)
MIXER = SurfaceLink(
    "mixer",
    os.environ.get("REASON_MCP_MIXER_OUT", "Claude to Reason Mixer"),
    os.environ.get("REASON_MCP_MIXER_IN", "Reason to Claude Mixer"),
)
SURFACES = {"main": MAIN, "mixer": MIXER}
# Notes go to a plain MIDI port that Reason listens to under "Easy MIDI Inputs", so no
# control surface has to be the Master Keyboard. Set REASON_MCP_NOTES="" to use the surface.
NOTES_PORT = os.environ.get("REASON_MCP_NOTES", "Bus 1" if sys.platform == "darwin" else "")
_notes_out = None


def _notes_send():
    """Function that sends one note message, plus the name of the port used."""
    global _notes_out
    if not NOTES_PORT:
        MAIN.connect()
        return MAIN.send, MAIN.out_name
    if _notes_out is None:
        names = mido.get_output_names()
        port = find_port(names, NOTES_PORT)
        if port is None:
            raise ValueError(f"MIDI port '{NOTES_PORT}' for notes not found. Outputs: {names}")
        _notes_out = mido.open_output(port)
    return _notes_out.send, NOTES_PORT

CATALOG = json.loads(resources.files(__package__).joinpath("catalog.json").read_text(encoding="utf-8"))
SCOPE_SLOT_MAIN = f"T{CATALOG['document_text_slot_scope']}"
SCOPE_SLOT_MIXER = "T1"
KIND_NAMES = {v: k for k, v in P.KIND_BY_NAME.items()}


def _scope_name(shown):
    """Full scope name from the (possibly truncated) literal the codec reports."""
    if not shown:
        return None
    return next((s for s in CATALOG["scopes"] if s == shown), None) or next(
        (s for s in CATALOG["scopes"] if s.startswith(shown)), shown
    )


def _surface(name):
    link = SURFACES.get(name)
    if link is None:
        raise ValueError(f"surface must be one of {list(SURFACES)}")
    link.connect()
    if not link.items:
        link.request_dump()
    elif time.monotonic() - link.last_rx < 0.6:
        link.wait_idle()  # a dump is still coming in: do not answer from half of it
    return link


def _describe(s):
    d = {"name": s.name, "type": KIND_NAMES[s.kind], "slot": s.key, "text": s.text}
    if s.kind in (P.KIND_VALUE, P.KIND_DELTA):
        d["value"] = round(s.value / P.VALUE_MAX, 4)
    elif s.kind == P.KIND_BUTTON:
        d["value"] = s.value
    return d


def _require(link, name):
    item = link.find(name)
    if item is None:
        raise ValueError(
            f"'{name}' is not available on the {link.label} surface right now. "
            "Use list_controls to see the current names (the main surface follows the selected device)."
        )
    return item


def _press(link, item):
    if item.kind == P.KIND_BUTTON:
        link.send_input(P.KIND_BUTTON, item.slot, 1)
        time.sleep(0.03)
        link.send_input(P.KIND_BUTTON, item.slot, 0)
    elif item.kind == P.KIND_VALUE:
        # Value-type toggles (e.g. Click On/Off) – flip between min and max.
        link.send_input(P.KIND_VALUE, item.slot, 0 if item.value > P.VALUE_MAX // 2 else P.VALUE_MAX)
    else:
        raise ValueError(f"'{item.name}' is a {KIND_NAMES[item.kind]} item and cannot be pressed")


def _settled(link, key, since):
    link.wait_item(key, since, timeout=0.8)
    # Reports come in bursts; let the burst finish so the newest value wins.
    link.wait_quiet(quiet=0.12, timeout=0.8)
    return link.get(key)


def _number(text):
    """Displayed number in base units: kHz -> Hz, s -> ms ('1.2 kHz' -> 1200, '1.5 s' -> 1500)."""
    m = re.search(r"(-?\d+(?:[.,]\d+)?)\s*([a-zA-Z%]*)", text or "")
    if not m:
        return None
    value = float(m.group(1).replace(",", "."))
    unit = m.group(2)
    if unit.startswith("k") and len(unit) > 1:
        value *= 1000
    elif unit == "s":
        value *= 1000
    return value


def _seek_number(link, item, target, tolerance=None, iterations=10):
    """Find the absolute 0..16383 value whose displayed number is closest to target.

    Remote does not expose an item's real range, so the displayed text is the only
    authoritative reading. Secant steps on (raw, shown) pairs; assumes monotonic display.
    """

    def probe(raw):
        raw = max(0, min(P.VALUE_MAX, int(round(raw))))
        t0 = time.monotonic()
        link.send_input(P.KIND_VALUE, item.slot, raw)
        state = _settled(link, item.key, t0) or item
        shown = _number(state.text)
        if shown is None:
            raise ValueError(f"'{item.name}' shows no number ({state.text!r}); use set_control with a 0..1 value")
        return raw, shown, state.text

    if tolerance is None:
        tolerance = 0.1 if "dB" in (item.text or "") else 0.5
    tol = tolerance
    a, b = probe(4096), probe(12288)
    best = min((a, b), key=lambda p: abs(p[1] - target))
    for _ in range(iterations):
        if abs(best[1] - target) <= tol:
            break
        (r1, s1, _), (r2, s2, _) = a, b
        if s2 == s1:
            nxt = r2 + (P.VALUE_MAX // 8 if target > s2 else -P.VALUE_MAX // 8)
        else:
            nxt = r2 + (target - s2) * (r2 - r1) / (s2 - s1)
        nxt = max(0, min(P.VALUE_MAX, round(nxt)))
        if nxt == b[0]:
            nxt += 1 if target > b[1] else -1
        a, b = b, probe(nxt)
        if abs(b[1] - target) < abs(best[1] - target):
            best = b
    if best[0] != b[0]:
        best = probe(best[0])
    return best[2]


def _nudge(link, item, steps):
    remaining = int(steps)
    while remaining:
        chunk = max(-P.DELTA_LIMIT, min(P.DELTA_LIMIT, remaining))
        link.send_input(P.KIND_DELTA, item.slot, chunk)
        remaining -= chunk
        time.sleep(0.01)


# --------------------------------------------------------------------------------------------
# Status / discovery
# --------------------------------------------------------------------------------------------


@mcp.tool()
def reason_status(scan: bool = True) -> dict:
    """Connection state, current track/device, tempo, position, transport toggles, plus a full scan of the open
    song (see scan_song). Call this first. scan=False leaves the song out; an unchanged song is not repeated
    within half an hour (call scan_song() if you have not seen it)."""
    out = {}
    for label, link in SURFACES.items():
        try:
            link.connect()
            _surface(label)
            out[label] = {"connected": True, "codec_answered": link.pong is not None, "items_reported": len(link.items)}
        except ConnectionError as e:
            out[label] = {"connected": False, "error": str(e)}
    if out["main"].get("connected"):
        scope = MAIN.get(SCOPE_SLOT_MAIN)
        out["device_scope"] = _scope_name(scope.text) if scope and scope.enabled else None
        for name in ("Document Name", "Target Track Name", "Tempo BPM", "Tempo Decimal", "Bar Position",
                     "Beat Position", "Play", "Record", "Loop On/Off", "Click On/Off", "Reason Version"):
            item = MAIN.find(name)
            if item is not None:
                out[name] = item.text if item.text else item.value
    if out["mixer"].get("connected"):
        scope = MIXER.get(SCOPE_SLOT_MIXER)
        out["mixer_locked_to_master_section"] = bool(scope and scope.enabled and scope.text)
    if out["main"].get("connected"):
        fresh = "song_note" not in _song_note({}) and time.time() - _scanned.get("when", 0) < 1800
        if not scan or fresh:
            out["song"] = "already scanned; call scan_song() if you have not seen the result"
        else:
            try:
                out["song"] = _scan().overview()
            except Exception as e:
                item = MAIN.find("Document Name")
                _scanned.update(name=item.text if item else None, file=None, when=0)
                out["song"] = f"not readable: {e}. A new song has to be saved once before it can be scanned."
    return _song_note(out)


@mcp.tool()
def list_controls(surface: str = "main", contains: str = "", include_disabled: bool = False, refresh: bool = False) -> list:
    """List the controls Reason currently exposes on a surface.

    surface: 'main' (transport + selected device) or 'mixer' (Master Section).
    contains: optional case-insensitive filter on the name.
    refresh: ask Reason to resend every value first.
    """
    link = _surface(surface)
    if refresh:
        link.request_dump()
    f = contains.lower()
    items = [s for s in link.snapshot().values() if (s.enabled or include_disabled) and s.name and f in s.name.lower()]
    items.sort(key=lambda s: (s.kind, s.slot))
    return [_describe(s) for s in items]


@mcp.tool()
def get_control(name: str, surface: str = "main") -> dict:
    """Read one control by its Reason remotable name (e.g. 'Filter Freq', 'Tempo BPM')."""
    return _describe(_require(_surface(surface), name))


@mcp.tool()
def set_control(name: str, value: float | None = None, number: float | None = None, surface: str = "main") -> dict:
    """Set a value control.

    value: normalized 0..1 position of the control.
    number: target as shown by Reason, in base units: Hz (not kHz), ms (not s), dB, %, BPM.
            Found by closed-loop search against Reason's displayed text.
    """
    link = _surface(surface)
    item = _require(link, name)
    if item.kind != P.KIND_VALUE:
        raise ValueError(f"'{name}' is a {KIND_NAMES[item.kind]} item; use press_control or nudge_control")
    if number is not None:
        _seek_number(link, item, number)
    elif value is not None:
        t0 = time.monotonic()
        link.send_input(P.KIND_VALUE, item.slot, round(max(0.0, min(1.0, value)) * P.VALUE_MAX))
        _settled(link, item.key, t0)
    else:
        raise ValueError("give value (0..1) or number")
    return _song_note(_describe(link.get(item.key)))


@mcp.tool()
def press_control(name: str, surface: str = "main") -> dict:
    """Press a button control (Play, Mute, Select Next Patch, ...). Value toggles are flipped."""
    link = _surface(surface)
    item = _require(link, name)
    t0 = time.monotonic()
    _press(link, item)
    _settled(link, item.key, t0)
    return _describe(link.get(item.key))


@mcp.tool()
def nudge_control(name: str, steps: int, surface: str = "main") -> dict:
    """Move a delta control (jog-style) by a number of steps, e.g. 'Bar Position', 'Target Track (Delta)'."""
    link = _surface(surface)
    item = _require(link, name)
    if item.kind != P.KIND_DELTA:
        raise ValueError(f"'{name}' is a {KIND_NAMES[item.kind]} item, not a delta")
    t0 = time.monotonic()
    _nudge(link, item, steps)
    _settled(link, item.key, t0)
    return _describe(link.get(item.key))


@mcp.tool()
def catalog(device: str = "", contains: str = "") -> dict:
    """Offline list of the parameters mapped for each Reason device (from the generated remote map).

    device: substring of a device scope name ('Europa', 'SubTractor', 'Master Section'...). Empty lists scopes.
    """
    scopes = CATALOG["scopes"]
    if not device:
        return {"scopes": sorted(scopes)}
    d, f = device.lower(), contains.lower()
    return {
        s: sorted(n for n in v["items"] if f in n.lower())
        for s, v in scopes.items()
        if d in s.lower()
    }


# --------------------------------------------------------------------------------------------
# Transport / song
# --------------------------------------------------------------------------------------------

TRANSPORT = {
    "play": "Play", "stop": "Stop", "record": "Record", "rewind": "Rewind", "fast_forward": "Fast Forward",
    "return_to_zero": "Return To Zero", "loop": "Loop On/Off", "click": "Click On/Off",
    "precount": "Precount On/Off", "undo": "Undo", "redo": "Redo", "tap_tempo": "Tap Tempo",
    "goto_left_locator": "Goto Left Locator", "goto_right_locator": "Goto Right Locator",
    "new_overdub": "New Overdub", "new_alt_take": "New Alternative Take", "auto_quantize": "Auto-quantize",
    "all_notes_off": "Send All Notes Off", "reset_automation_override": "Reset Automation Override",
}


@mcp.tool()
def transport(action: str) -> dict:
    """Transport/document command. action: play, stop, record, rewind, fast_forward, return_to_zero,
    loop, click, precount, undo, redo, tap_tempo, goto_left_locator, goto_right_locator, new_overdub,
    new_alt_take, auto_quantize, all_notes_off, reset_automation_override."""
    name = TRANSPORT.get(action)
    if name is None:
        raise ValueError(f"unknown action; choose from {sorted(TRANSPORT)}")
    if action in ("stop", "play") and MAIN.connected and MAIN.find(name) is not None:
        # At once: do not wait for a quiet surface while the song plays.
        t0 = time.monotonic()
        item = MAIN.find(name)
        _press(MAIN, item)
        MAIN.wait_item(item.key, t0, timeout=0.6)
        return _describe(MAIN.get(item.key))
    if action in ("rewind", "fast_forward"):
        link = _surface("main")
        item = _require(link, name)
        link.send_input(item.kind, item.slot, P.VALUE_MAX if item.kind == P.KIND_VALUE else 1)
        time.sleep(0.5)
        link.send_input(item.kind, item.slot, 0)
        return _describe(item)
    return press_control(name)


@mcp.tool()
def set_tempo(bpm: float) -> dict:
    """Set the song tempo in BPM (integer part via 'Tempo BPM', decimals via 'Tempo Decimal')."""
    link = _surface("main")
    item = _require(link, "Tempo BPM")
    whole = int(bpm)
    _seek_number(link, item, whole, tolerance=0)
    frac = round((bpm - whole) * 1000)
    dec = link.find("Tempo Decimal")
    if dec is not None and dec.kind == P.KIND_DELTA:
        current = _number(dec.text) or 0
        if current != frac:
            t0 = time.monotonic()
            _nudge(link, dec, frac - int(current))
            _settled(link, dec.key, t0)
    return {"Tempo BPM": link.find("Tempo BPM").text, "Tempo Decimal": (link.find("Tempo Decimal") or dec).text}


def _goto_number(link, name, target, attempts=4):
    item = _require(link, name)
    for _ in range(attempts):
        current = _number(link.get(item.key).text)
        if current is None:
            raise ValueError(f"'{name}' shows no number")
        diff = int(round(target - current))
        if diff == 0:
            break
        t0 = time.monotonic()
        if item.kind == P.KIND_DELTA:
            _nudge(link, item, diff)
        else:
            raise ValueError(f"'{name}' is not a delta item")
        _settled(link, item.key, t0)
    return link.get(item.key).text


@mcp.tool()
def locate(bar: int, beat: int = 1) -> dict:
    """Move the song position to bar/beat (1-based)."""
    link = _surface("main")
    result = {"bar": _goto_number(link, "Bar Position", bar)}
    if link.find("Beat Position") is not None:
        result["beat"] = _goto_number(link, "Beat Position", beat)
    return result


@mcp.tool()
def set_loop(left_bar: int, right_bar: int, enabled: bool | None = None) -> dict:
    """Set loop locators (bars, 1-based) and optionally switch loop on/off."""
    if right_bar <= left_bar:
        raise ValueError("right_bar must be greater than left_bar")
    link = _surface("main")
    # Move the right locator first when extending, the left first when shrinking, so they never cross.
    order = [("Right Loop Bar", right_bar), ("Left Loop Bar", left_bar)]
    current_left = _number(_require(link, "Left Loop Bar").text) or 1
    if left_bar > current_left:
        order.reverse()
    result = {name: _goto_number(link, name, target) for name, target in order}
    if enabled is not None:
        loop = _require(link, "Loop On/Off")
        if bool(loop.value) != enabled:
            press_control("Loop On/Off")
        result["Loop On/Off"] = enabled
    return result


# --------------------------------------------------------------------------------------------
# Tracks / devices
# --------------------------------------------------------------------------------------------


def _track_name(link):
    """Current track name. The delta item follows the selection at once; 'Target Track Name' lags."""
    delta = link.find("Target Track (Delta)")
    if delta is not None and delta.text:
        return delta.text
    return _require(link, "Target Track Name").text


def _move_track(link, delta, steps):
    """Move the track selection and return the new name once Reason has reported it."""
    before = _track_name(link)
    _nudge(link, delta, steps)
    # Every selected track re-maps the whole surface, so the report can take around a second.
    link.wait_for(lambda s: _track_name(s) != before, timeout=1.0)
    link.wait_idle()
    return _track_name(link)


def _saved_track_names():
    """Track names in sequencer order from the last save of the open song ([] if not readable)."""
    try:
        song = Song(_find_song(""))
        return [song.label(t["device_id"]).rsplit(" [", 1)[0] for t in song.tracks]
    except Exception:
        return []


@mcp.tool()
def select_track(direction: str = "", name: str = "", occurrence: int = 1, max_steps: int = 128) -> dict:
    """Select the target track: direction 'next'/'prev', or by track name (exact, else partial).
    occurrence: which one to take when several tracks share the name (1 = the topmost).
    The main surface then follows the selected track's device."""
    link = _surface("main")

    def done(text, **extra):
        link.request_dump()
        return _song_note({"track": text, "device_scope": _scope_name(link.get(SCOPE_SLOT_MAIN).text), **extra})

    if direction:
        item = _require(link, "Target Next Track" if direction == "next" else "Target Previous Track")
        before = _track_name(link)
        _press(link, item)
        link.wait_for(lambda s: _track_name(s) != before, timeout=1.0)
        link.wait_idle()
        return done(_track_name(link))
    if not name:
        raise ValueError("give direction or name")
    delta = _require(link, "Target Track (Delta)")
    wanted = name.lower().strip()
    names = _saved_track_names()
    plain = [n.lower().strip() for n in names]
    hits = [i for i, n in enumerate(plain) if n == wanted] or [i for i, n in enumerate(plain) if wanted in n]
    top = -(max(len(names), max_steps) + 100)

    if hits:
        if not 1 <= occurrence <= len(hits):
            raise ValueError(f"'{name}' matches {len(hits)} track(s): {[names[i] for i in hits]}")
        index = hits[occurrence - 1]
        # The list has a fixed top, so going there and jumping by the index needs no searching.
        _move_track(link, delta, top)
        text = _move_track(link, delta, index) if index else _track_name(link)
        extra = {"same_match": [names[i] for i in hits]} if len(hits) > 1 else {}
        if index == 0 or text.lower().strip() == plain[index]:
            return done(text, **extra)
        # Tracks were added or removed since the last save: look close by.
        position = index
        for offset in (n for k in range(1, 9) for n in (k, -k)):
            if index + offset < 0:
                continue
            text = _move_track(link, delta, index + offset - position)
            position = index + offset
            if text.lower().strip() == plain[index]:
                return done(text, **extra)
    # Not in the saved song (new or renamed track): read the list from the top.
    text = _move_track(link, delta, top)
    seen, unchanged, found = [text], 0, 0
    deadline = time.monotonic() + 45
    for _ in range(max_steps):
        if wanted in text.lower() and unchanged == 0:
            found += 1
            if found == occurrence:
                return done(text)
        previous, text = text, _move_track(link, delta, 1)
        unchanged = unchanged + 1 if text == previous else 0
        if unchanged >= 3 or time.monotonic() > deadline:
            break
        if not unchanged:
            seen.append(text)
    raise ValueError(f"no track matching '{name}'. Save the song and try again. Tracks seen: {seen}")


@mcp.tool()
def track(action: str) -> dict:
    """Act on the selected track: mute, solo, monitor, automation_record, tuner, next_patch, prev_patch."""
    names = {
        "mute": "Target Track Mute", "solo": "Target Track Solo", "monitor": "Target Track Enable Monitoring",
        "automation_record": "Target Track Enable Automation Recording", "tuner": "Target Track Enable Tuner",
        "next_patch": "Select Next Patch for Target Device", "prev_patch": "Select Prev Patch for Target Device",
    }
    if action not in names:
        raise ValueError(f"choose from {sorted(names)}")
    result = press_control(names[action])
    if action.endswith("patch"):
        time.sleep(0.2)
        MAIN.request_dump()
        patch = MAIN.find("Patch Name")
        result["patch"] = patch.text if patch else None
    return result


# --------------------------------------------------------------------------------------------
# Mixer (Master Section, surface locked by the user)
# --------------------------------------------------------------------------------------------

CHANNEL_PARAMS = ("Channel Name", "Level", "Pan", "Mute", "Solo", "Width")


@mcp.tool()
def mixer_overview() -> dict:
    """Channels of the current mixer bank (8 channels from the Remote Base Channel) + master level."""
    link = _surface("mixer")
    channels = []
    for n in range(1, 9):
        row = {}
        for p in CHANNEL_PARAMS:
            item = link.find(f"Channel {n} {p}")
            if item is not None:
                row[p] = item.text if item.text else item.value
        if row:
            channels.append({"channel": n, **row})
    master = link.find("Master Level")
    return _song_note({"channels": channels, "master_level": master.text if master else None})


@mcp.tool()
def mixer_set(channel: int, param: str, value: float | None = None, number: float | None = None, toggle: bool = False) -> dict:
    """Set a parameter of mixer channel 1..8 in the current bank, e.g. param 'Level', 'Pan',
    'FX1 Send Level', 'LF Gain', 'Mute' (toggle=True for buttons). Use channel=0 for master items
    like 'Master Level'."""
    name = param if channel == 0 else f"Channel {channel} {param}"
    if toggle:
        return press_control(name, surface="mixer")
    return set_control(name, value=value, number=number, surface="mixer")


@mcp.tool()
def mixer_bank(direction: str) -> dict:
    """Shift the mixer bank: 'next' / 'prev' moves the Remote Base Channel by 8 channels."""
    link = _surface("mixer")
    name = "Next 8 Remote Base Channel" if direction == "next" else "Previous 8 Remote Base Channel"
    item = link.find(name) or _require(link, "Next Remote Base Channel" if direction == "next" else "Previous Remote Base Channel")
    t0 = time.monotonic()
    _press(link, item)
    link.wait_for(lambda s: s.last_rx > t0, timeout=1.0)
    time.sleep(0.15)
    link.wait_idle()
    return mixer_overview()


# --------------------------------------------------------------------------------------------
# Saved song file (read-only): the whole rack, which Remote cannot show
# --------------------------------------------------------------------------------------------

SONG_FOLDERS = ("Downloads", "Documents", "Desktop", "Music")


def _find_song(path):
    if path and ("/" in path or os.sep in path):
        found = Path(path).expanduser()
        if not found.is_file():
            raise ValueError(f"no such file: {found}")
        return found
    if not path:
        item = _surface("main").find("Document Name")
        if item is None or not item.text:
            raise ValueError("Reason reports no song name; give the path of the .reason file")
        path = item.text
    if not path.lower().endswith(".reason"):
        path += ".reason"
    roots = [Path(p).expanduser() for p in os.environ.get("REASON_MCP_SONGS", "").split(os.pathsep) if p]
    roots += [Path.home() / f for f in SONG_FOLDERS]
    hits = []
    if sys.platform == "darwin":  # Spotlight knows every file at once
        try:
            q = path.replace("\\", "\\\\").replace('"', '\\"')
            found = subprocess.run(["mdfind", f'kMDItemFSName == "{q}"c'], capture_output=True, text=True, timeout=8).stdout
            hits = [Path(f) for f in found.splitlines() if "/.Trash/" not in f and Path(f).is_file()]
        except (OSError, subprocess.SubprocessError):
            pass
    for root in roots if not hits else []:
        for folder, subs, files in os.walk(root):
            if len(Path(folder).relative_to(root).parts) >= 4:
                subs[:] = []
            subs[:] = [d for d in subs if not d.startswith(".") and not d.endswith(".app")]
            hits += [Path(folder) / f for f in files if f.lower() == path.lower()]
    if not hits:
        raise ValueError(f"'{path}' not found in {[str(r) for r in roots]}; give its full path")
    return max(hits, key=lambda f: f.stat().st_mtime)


_scanned = {}  # the song most recently handed out by a scan: name, file, stamp, when


def _scan(path=""):
    """Fresh scan object; the module is reloaded so that it can be improved without restarting the server."""
    file = _find_song(path)
    result = importlib.reload(scanning).Scan(file)
    item = MAIN.find("Document Name")
    _scanned.update(name=item.text if item else None, file=file, stamp=result.stamp, when=time.time())
    return result


def _song_note(out):
    """Tells the client when its picture of the song is out of date."""
    item = MAIN.find("Document Name")
    name = item.text if item else None
    if not name:
        return out
    try:
        if name != _scanned.get("name"):
            out["song_note"] = f"'{name}' is open and was not scanned yet: call scan_song()"
        elif _scanned.get("file") and _scanned["file"].stat().st_mtime != _scanned["stamp"]:
            out["song_note"] = "the song was saved again since the scan: call scan_song()"
    except OSError:
        pass
    return out


@mcp.tool(structured_output=False)
def scan_song(device: str = "", path: str = "") -> str:
    """Read the WHOLE song in about a second, without touching Reason: signal path to the speakers, every mixer
    channel with its level and all devices feeding it, knob positions, loops and samples, clips and automation by
    bar, controllers, switched-off and unconnected devices, track order. Call it at the start of any work on a
    song (reason_status does it too) and again after the user saved or opened another song.

    It reads the saved file, so changes since the last save are missing; for those use get_control/list_controls.
    device: name or #number for every knob of one device, or of the whole chain behind a mixer channel;
            'all' for everything at full length.
    path: file name or full path; empty = the song open in Reason.
    """
    result = _scan(path)
    return result.details(device) if device else result.overview()


def _match_device(song, wanted):
    if wanted.lstrip("#").isdigit() and int(wanted.lstrip("#")) in song.devices:
        return int(wanted.lstrip("#"))
    w = wanted.lower().strip()
    exact = [i for i, d in song.devices.items() if d["name"].lower().strip() == w]
    hits = exact or [i for i, d in song.devices.items() if w in d["name"].lower()]
    if len(hits) == 1:
        return hits[0]
    if not hits:
        raise ValueError(f"no device named '{wanted}' in the file")
    raise ValueError(f"several devices match; use the number: {[song.label(i) for i in hits[:30]]}")


@mcp.tool()
def song_structure(view: str = "overview", device: str = "", contains: str = "", path: str = "") -> dict:
    """Read the whole song from its saved .reason file: every device, cable, bus, track and controller
    mapping. Read-only; shows the LAST SAVE, so ask the user to save first.

    view: 'overview' (counts, channels and their buses, cleanup candidates), 'devices', 'tracks',
          'chain' (everything feeding the mixer channel given in `device`, with its cables),
          'device' (cables and controller mappings of `device`), 'cables', 'controllers'.
    device: device name or number (#223). contains: text filter for list views.
    path: full path or file name; empty = the song open in Reason, looked up by name.
    """
    file = _find_song(path)
    song = Song(file)
    f = contains.lower()
    keep = lambda text: f in text.lower()
    out = {"file": str(file), "saved": time.strftime("%Y-%m-%d %H:%M", time.localtime(file.stat().st_mtime))}
    if song.copies > 1:
        out["note"] = f"{song.copies} saved copies inside the file; showing the last one"
    mapping = lambda m: f"{m['surface']}: {m['control']} -> {song.label(m['device_id'])} {m['parameter']}"
    cable = lambda c: (f"{song.label(c['from'])} out {c['out']} -> {song.label(c['to'])} in {c['in']}"
                       + ("" if c["auto"] else " (manual)"))
    if view == "overview":
        out.update(
            tempo=int(song.info.get("SONGTEMPO") or 0) / 1000, reason_version=song.info.get("PROGRAMVERSION"),
            devices=len(song.devices), cables=len(song.cables), tracks=len(song.tracks), mappings=len(song.mappings),
            device_types=dict(Counter(d["type"] for d in song.devices.values()).most_common()),
            channels=[{"channel": song.label(i), "goes_to": song.label(song.parents[i]) if i in song.parents else None,
                       "devices_feeding_it": len(song.upstream(i))} for i in song.channels()],
            not_connected_and_no_track=[song.label(i) for i in song.unused()],
            receives_signal_but_no_output=[song.label(i) for i in song.no_output()],
            mapped_controllers=dict(Counter(m["surface"] for m in song.mappings).most_common()),
        )
    elif view == "devices":
        out["devices"] = [t for t in map(song.label, song.devices) if keep(t)]
    elif view == "tracks":
        out["tracks"] = [{"track": song.label(t["device_id"]), "lanes": t["lanes"], "clips": t["clips"]}
                         for t in song.tracks if keep(song.label(t["device_id"]))]
    elif view == "cables":
        out["cables"] = [t for t in map(cable, song.cables) if keep(t)]
    elif view == "controllers":
        out["mappings"] = [t for t in map(mapping, song.mappings) if keep(t)]
    elif view in ("chain", "device"):
        if not device:
            raise ValueError("give the device name or number")
        ident = _match_device(song, device)
        out["device"] = song.label(ident)
        if ident in song.parents:
            out["goes_to"] = song.label(song.parents[ident])
        if view == "device":
            out.update(song.neighbours(ident))
            out["mappings"] = [mapping(m) for m in song.mappings if m["device_id"] == ident]
        else:
            feeding = song.upstream(ident)
            members = {ident, *feeding}
            out["feeding_nearest_first"] = [song.label(i) for i in feeding]
            out["cables"] = [cable(c) for c in song.cables if c["from"] in members and c["to"] in members]
    else:
        raise ValueError("view must be overview, devices, tracks, chain, device, cables or controllers")
    return out


# --------------------------------------------------------------------------------------------
# Listening (macOS): record Reason's own sound and measure it
# --------------------------------------------------------------------------------------------

_listen_job = {}


def _listen_answer(wait):
    job = _listen_job
    deadline = time.monotonic() + wait
    while not job.get("done") and time.monotonic() < deadline:
        time.sleep(0.1)
    if not job:
        raise ValueError("nothing was recorded yet; call listen first")
    if not job.get("done"):
        return json.dumps({"still_recording": job.get("title"), "bar": job.get("bar"), "elapsed_s": job.get("elapsed"),
                           "next": "call listen_result to get the measurements"})
    if "error" in job:
        raise ValueError(job["error"])
    result = dict(job["result"])
    picture = result.pop("picture", None)
    text = json.dumps(result, ensure_ascii=False)
    return [text, Image(path=picture)] if picture else text


@mcp.tool(structured_output=False)
def listen(from_bar: int | None = None, to_bar: int | None = None, seconds: float = 10, name: str = ""):
    """Hear the song: plays from_bar up to to_bar, records Reason's sound, stops and returns measurements
    (peak, loudness, flat-topped peaks, frequency bands, low-end notes, key guess, level per bar) plus a
    spectrum picture. Without bars it records `seconds` of whatever plays right now.
    The music is audible to the user, so say so first. To judge one channel, solo it with mixer_set.
    name: keep this recording under a name (otherwise the last one is overwritten).
    Long stretches keep recording in the background: call listen_result."""
    global _listen_job
    if _listen_job and not _listen_job.get("done"):
        raise ValueError("still recording; call listen_result")
    module = importlib.reload(listening)
    job = _listen_job = {}

    def run():
        try:
            module.start(sys.modules[__name__], job, from_bar, to_bar, seconds, name)
        except Exception as e:
            job["error"] = str(e)
        finally:
            job["done"] = True

    threading.Thread(target=run, daemon=True).start()
    return _listen_answer(wait=45)


@mcp.tool(structured_output=False)
def listen_result():
    """Measurements of the last listen call; waits up to 45 s if it is still recording."""
    return _listen_answer(wait=45)


# --------------------------------------------------------------------------------------------
# Notes
# --------------------------------------------------------------------------------------------


@mcp.tool()
def play_notes(notes: list[dict], bpm: float = 120.0, channel: int = 1, record: bool = False) -> dict:
    """Play notes live into the track that has Master Keyboard Input in Reason (sent through the
    'Easy MIDI Inputs' port on macOS). record=True presses Record right before the first note and
    Stop after the last; switch Precount off first. bpm must equal the song tempo.

    notes: [{"note": 60 or "C4", "start": beats, "length": beats, "velocity": 1..127}]
    Blocking; total length is limited to 64 beats.
    """
    send, port = _notes_send()
    beat = 60.0 / bpm
    events = []
    for n in notes:
        pitch = _note_number(n["note"])
        start, length = float(n.get("start", 0)), float(n.get("length", 1))
        vel = int(n.get("velocity", 100))
        events.append((start, 1, mido.Message("note_on", note=pitch, velocity=vel, channel=channel - 1)))
        events.append((start + length, 0, mido.Message("note_off", note=pitch, velocity=0, channel=channel - 1)))
    events.sort(key=lambda e: (e[0], e[1]))
    if events and events[-1][0] > 64:
        raise ValueError("longer than 64 beats; split it up")
    recording = False
    try:
        if record:
            recording = True
            link = _surface("main")
            _press(link, _require(link, "Record"))
        t0 = time.monotonic()
        for at, _, msg in events:
            delay = t0 + at * beat - time.monotonic()
            if delay > 0:
                time.sleep(delay)
            send(msg)
    finally:
        for n in notes:
            send(mido.Message("note_off", note=_note_number(n["note"]), velocity=0, channel=channel - 1))
        if recording:
            _press(MAIN, _require(MAIN, "Stop"))
    return {"played": len(notes), "port": port, "recorded": recording, "seconds": round(time.monotonic() - t0, 2)}


NOTE_NAMES = {"C": 0, "D": 2, "E": 4, "F": 5, "G": 7, "A": 9, "B": 11}


def _note_number(note):
    """60 -> 60, 'C4' -> 60 (Reason/Yamaha style: C3 = 60 would differ; we use C4 = 60)."""
    if isinstance(note, int):
        return max(0, min(127, note))
    m = re.fullmatch(r"([A-Ga-g])([#b]?)(-?\d)", str(note).strip())
    if not m:
        raise ValueError(f"bad note {note!r}")
    n = NOTE_NAMES[m.group(1).upper()] + {"#": 1, "b": -1, "": 0}[m.group(2)] + (int(m.group(3)) + 1) * 12
    return max(0, min(127, n))


def main():
    mcp.run()


if __name__ == "__main__":
    main()
