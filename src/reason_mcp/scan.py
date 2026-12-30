"""Everything about a saved song at once: signal paths, every device and its knob positions.

Knob positions come straight from the .reason file, so a scan takes about a second, works for devices
without a sequencer track and does not touch Reason. Rack Extensions store their settings by name. For the
classic devices the numbers were matched against the values Reason reports live; a setting whose
meaning is not certain is left out rather than guessed. VST settings are private to the plug-in.
"""

import re
import time
from collections import defaultdict
from pathlib import Path

from .songfile import MASTER, HARDWARE, Song

ON = {0: "bypass", 1: "on", 2: "off"}
_MIXER_DB = ((0.0, -90.0), (0.067, -62.4), (0.482, -10.6), (0.575, -6.36), (0.626, -4.15), (0.733, 0.0), (0.752, 0.63), (0.771, 1.25),
             (0.803, 2.31), (0.867, 4.43), (0.888, 5.14), (0.976, 8.06), (1.0, 8.9))


def _s(v):
    return v - 256 if v > 127 else v


def _log(lo, hi):
    def f(v):
        hz = lo * (hi / lo) ** (v / 1000)
        return f"{hz / 1000:.2f} kHz" if hz >= 1000 else f"{hz:.0f} Hz"
    return f


_gain = lambda v: f"{_s(v) * 18 / 63:+.1f} dB"
_raw = lambda v: str(v)
_sig = lambda v: f"{_s(v):+d}"
_sw = lambda v: "on" if v else "off"
_pct = lambda v: f"{v / 127:.0%}"


def _pick(*names):
    return lambda v: names[v] if v < len(names) else str(v)


# type -> {(block, section, id): (name, format)}; block "p" = patch settings, "d" = panel settings
KNOBS = {
    "MClass High Definition Equalizer": {
        ("d", 0, 0): ("Power", lambda v: ON.get(v, v)), ("p", 0, 2): ("Low Shelf", _sw), ("p", 1, 0): ("Low Shelf Freq", _log(30, 600)),
        ("p", 0, 3): ("Low Shelf Gain", _gain), ("p", 0, 5): ("Param 1", _sw), ("p", 1, 1): ("Param 1 Freq", _log(39, 20000)),
        ("p", 0, 6): ("Param 1 Gain", _gain), ("p", 0, 7): ("Param 1 Q", _raw), ("p", 0, 8): ("Param 2", _sw),
        ("p", 1, 2): ("Param 2 Freq", _log(39, 20000)), ("p", 0, 9): ("Param 2 Gain", _gain), ("p", 0, 10): ("Param 2 Q", _raw),
        ("p", 0, 11): ("Hi Shelf", _sw), ("p", 1, 3): ("Hi Shelf Freq", _log(3000, 12000)), ("p", 0, 12): ("Hi Shelf Gain", _gain)},
    "ECF-42 Envelope Controlled Filter": {
        ("d", 0, 0): ("Power", lambda v: ON.get(v, v)), ("p", 0, 5): ("Freq", _raw), ("p", 0, 6): ("Res", _raw),
        ("p", 0, 7): ("Env Amount", _raw)},
    "Dr.REX Loop Player": {
        ("p", 0, 4): ("Master Level", _raw), ("p", 0, 16): ("Transpose", _sig), ("p", 0, 15): ("Octave", _raw),
        ("p", 0, 11): ("Filter Freq", _raw), ("p", 0, 12): ("Filter Res", _raw), ("p", 0, 13): ("Filter Mode", _raw),
        ("p", 0, 9): ("Filter Env Amount", _raw), ("p", 0, 5): ("Filter Attack", _raw), ("p", 0, 6): ("Filter Decay", _raw),
        ("p", 0, 8): ("Filter Release", _raw), ("p", 0, 0): ("Amp Attack", _raw), ("p", 0, 1): ("Amp Decay", _raw),
        ("p", 0, 3): ("Amp Release", _raw), ("p", 0, 19): ("LFO Rate", _raw)},
    "RV7000 Reverb": {
        ("d", 0, 0): ("Power", lambda v: ON.get(v, v)), ("d", 0, 1): ("Dry/Wet", _pct), ("p", 0, 2): ("Decay", _raw),
        ("p", 0, 3): ("HF Damp", _raw), ("p", 0, 4): ("Hi EQ", _sig), ("p", 0, 6): ("EQ", _sw)},
    "DDL Digital Delay Line": {
        ("d", 0, 0): ("Power", lambda v: ON.get(v, v)), ("p", 0, 1): ("Unit", _pick("ms", "steps")), ("p", 0, 3): ("Steps", _raw),
        ("p", 1, 0): ("Time", lambda v: f"{v} ms"), ("p", 0, 4): ("Feedback", _raw), ("p", 0, 5): ("Pan", _sig),
        ("p", 0, 6): ("Dry/Wet", _pct)},
    "LM6 Line Mixer": {
        ("d", 0, 0): ("Master Level", _raw), **{("p", 0, 1 + i): (f"Ch{i + 1} Level", _raw) for i in range(6)},
        **{("p", 0, 7 + i): (f"Ch{i + 1} Pan", _sig) for i in range(6)}, **{("p", 0, 13 + i): (f"Ch{i + 1} Mute", _sw) for i in range(6)},
        **{("p", 0, 19 + i): (f"Ch{i + 1} Solo", _sw) for i in range(6)}, **{("p", 0, 25 + i): (f"Ch{i + 1} Aux Send", _raw) for i in range(6)},
        ("p", 0, 31): ("Aux Return", _raw), ("p", 0, 40): ("Aux", _pick("post", "pre"))},
}
_POWER_ONLY = ("COMP-01 Compressor", "MClass Maximizer", "MClass Stereo StereoImager", "MClass Stereo Compressor", "Scream 4 Distortion", "RV-7 Digital Reverb",
               "CF-101 Chorus/Flanger", "UN-16 Unison", "D-11 Foldback Distortion")
for _t in _POWER_ONLY:
    KNOBS[_t] = {("d", 0, 0): ("Power", lambda v: ON.get(v, v))}
# Values nobody needs to read when they are at rest.
_QUIET = {"+0", "off", "+0.0 dB"}
# Sequencer lane number -> knob, confirmed by comparing playback with the resting value
_AUTOMATION = {("ECF-42 Envelope Controlled Filter", 74): "Freq", ("MClass High Definition Equalizer", 74): "Param 1 Freq",
               ("MClass High Definition Equalizer", 79): "Param 2 Freq", ("RV7000 Reverb", 15): "Dry/Wet",
               ("Dr.REX Loop Player", 9): "Amp Decay", ("Dr.REX Loop Player", 3): "loop slot"}
_SHORT = {"MClass High Definition Equalizer": "MClass EQ", "ECF-42 Envelope Controlled Filter": "ECF-42 filter", "MClass Maximizer": "Maximizer",
          "Dr.REX Loop Player": "Dr.REX", "RV7000 Reverb": "RV7000", "DDL Digital Delay Line": "DDL delay", "LM6 Line Mixer": "LM6 mixer",
          "MClass Stereo StereoImager": "Stereo Imager", "MClass Stereo Compressor": "Compressor", "Scream 4 Distortion": "Scream 4"}
_KEY = re.compile(r"dry.?wet|mix$|feedback$|space amount|^delay time$|synced time$|volume|master|decay|cutoff|freq$", re.I)
LIMIT = 60000  # characters of the full report; larger songs get the short one


def _settings(block):
    """{(section, id): value}: one section of single-byte values, then one of 32-bit values."""
    out, o = {}, 5
    for section, width in ((0, 1), (1, 4)):
        if o >= len(block):
            break
        n, o = block[o], o + 1
        if o + n * (1 + width) > len(block):
            break
        for _ in range(n):
            out[(section, block[o])] = int.from_bytes(block[o + 1:o + 1 + width], "big")
            o += 1 + width
    return out


_XML = re.compile(r'<Value property="([^"]+)"\s+type="(\w+)"\s*>\s*(.*?)\s*</Value>', re.S)
_SLOT = re.compile(rb"REX \xff\xff\xff\xff\x00\x00\x00\x00\xbc\x01\x00\x00\x00")
_LOADED = re.compile(rb"\x01\xbc\x04\x01\x00\x00\x01....(....)", re.S)
_SOUND = re.compile(rb"\x00\x00\x00[\x05-\xff][^\x00-\x1f\x7f]{1,250}?\.(?:wav|aif|aiff|rx2|rex|rcy|mp3|flac|sf2|smp)(?=[\x00\x01\xbc])", re.I)


def _files(data):
    """Loaded sounds. Loop players: one text per slot. Reason stores the name of the user's own loops
    encrypted, so for those the folder and the number of slices is all there is; factory loops have a name."""
    body = data.get("patch BODY", b"")
    slots = [m.end() for m in _SLOT.finditer(body)]
    if slots:
        out = []
        for a, z in zip(slots, slots[1:] + [len(body)]):
            seg = body[a:z]
            n = int.from_bytes(seg[:4], "big")
            name = seg[4:4 + n].decode("utf-8", "replace") if n < 256 else "?"
            m = _LOADED.search(seg)
            out.append(f"{name} ({int.from_bytes(m.group(1), 'big')} slices)" if m else "empty")
        return out
    return list(dict.fromkeys(m.group()[4:].decode("utf-8", "replace") for m in _SOUND.finditer(body)))


def fader_db(v):
    """Main mixer fader position (0..1000) as text in dB, from positions Reason showed live."""
    x = v / 1000
    if x == 0:
        return "silent"
    for (a, da), (b, db) in zip(_MIXER_DB, _MIXER_DB[1:]):
        if x <= b:
            return f"≈ {da + (db - da) * (x - a) / (b - a):.1f} dB"
    return f"≈ {_MIXER_DB[-1][1]} dB"


def knobs(device):
    data, kind = device["data"], device["raw_type"]
    body = data.get("patch BODY", b"")
    if body[:5] == b"<?xml":
        out = {}
        for name, t, value in _XML.findall(body.decode("utf-8", "replace")):
            if t in ("number", "boolean") and len(value) < 40:
                name = "Power" if name == "builtin_onoffbypass" else name
                try:
                    f = float(value)
                    value = ON.get(int(f), value) if name == "Power" else f"{f:.3g}"
                except ValueError:
                    pass
                out[name] = value
        return out
    known = KNOBS.get(kind)
    if not known:
        return {}
    values = {("p", *k): v for k, v in _settings(data.get("patch PARM", b"")).items()}
    values.update({("d", *k): v for k, v in _settings(data.get("PARM", b"")).items()})
    return {name: show(values[k]) for k, (name, show) in known.items() if k in values}


class Scan:
    def __init__(self, path):
        self.path = Path(path)
        self.stamp = self.path.stat().st_mtime
        t0 = time.monotonic()
        self.song = Song(path)
        for d in self.song.devices.values():
            d["knobs"] = knobs(d)
            d["files"] = [] if d["type"].startswith("VST") else _files(d["data"])
            desc = d["data"].get("patch DESC", b"")
            n = int.from_bytes(desc[7:11], "big") if len(desc) > 11 else 0
            d["patch"] = desc[11:11 + n].decode("utf-8", "replace") if 0 < n < 256 else ""
        self.track = {t["device_id"]: t for t in self.song.tracks}
        self.mapped = defaultdict(list)
        for m in self.song.mappings:
            self.mapped[m["device_id"]].append(f"{m['parameter']} ← {m['surface']} {m['control']}")
        self.seconds = time.monotonic() - t0

    # -- one device ---------------------------------------------------------------------------

    def name(self, ident):
        d = self.song.devices.get(ident)
        return "?" if d is None else (d["name"].strip() or f"(unnamed {ident})")

    def level(self, ident):
        """Main mixer channel level as text."""
        d = self.song.devices[ident]
        v = _settings(d["data"].get("PARM", b"")).get((1, 8 if d["raw_type"] == MASTER else 6))
        return "?" if v is None else fader_db(v)

    def power(self, ident):
        return self.song.devices[ident]["knobs"].get("Power", "on")

    def line(self, ident, full=False):
        d = self.song.devices[ident]
        kind, power = d["raw_type"], self.power(ident)
        head = f"{self.name(ident)} [{_SHORT.get(kind) or d['type'].replace('se.propellerheads.', '')}] #{ident}"
        parts = []
        if power != "on":
            parts.append(power.upper())
        if self.song.is_channel(ident) or kind == MASTER:
            parts.append(f"level {self.level(ident)}")
        if d["patch"] and d["patch"] not in ("Init Patch", self.name(ident)) and not d["files"]:
            parts.append(f"patch '{d['patch']}'")
        if d["files"]:
            parts.append(("loops: " if "REX" in kind.upper() else "sounds: ") + "; ".join(f"{i}. {f}" for i, f in enumerate(d["files"], 1)))
        ks = {k: v for k, v in d["knobs"].items() if k != "Power"}
        if not full:
            if power == "off" and len(ks) > 8:
                ks = {}
            elif kind.startswith("MClass High"):
                ks = {k: v for k, v in ks.items() if v not in ("on", "off") and d["knobs"].get(re.sub(r" (Freq|Gain|Q)$", "", k)) == "on"}
                if not ks:
                    parts.append("all bands off")
            elif kind.startswith("LM6"):
                ks = {k: v for k, v in ks.items() if not (v in ("off", "+0") or k == "Aux" or k.endswith("Aux Send") and v == "0"
                                                          or v == "100")}
                parts.append("other inputs 100")
            elif len(ks) > 24:
                n, ks = len(ks), {k: v for k, v in ks.items() if _KEY.search(k)}
                ks = dict(list(ks.items())[:8])
                ks[f"(+{n - len(ks)} more"] = "on request)"
            else:
                ks = {k: v for k, v in ks.items() if v not in _QUIET}
        if ks:
            parts.append(", ".join(f"{k} {v}" for k, v in ks.items()))
        if d["type"].startswith("VST"):
            parts.append("settings not readable (plug-in)")
        elif full and not d["knobs"] and not self.song.is_channel(ident) and kind not in (MASTER, HARDWARE):
            parts.append("knobs not decoded; read them live with select_track + list_controls" if ident in self.track else "knobs not decoded")
        t = self.track.get(ident)
        if t:
            placed = t["placed"]
            if placed:
                bar = lambda x: f"{self.song.bar(x):.2f}".rstrip("0").rstrip(".")
                shown = placed if full else placed[:4]
                parts.append("clips (bars): " + ", ".join(f"{k} {bar(a)}–{bar(a + n)}" for k, a, n in shown)
                             + (f" and {len(placed) - 4} more" if len(shown) < len(placed) else ""))
            if t["automated"]:
                names = [_AUTOMATION.get((kind, c)) for c in t["automated"]]
                known = [n for n in names if n]
                parts.append("automation lane: " + ", ".join(known + [f"{len(names) - len(known)} other"] * (len(names) > len(known))))
        if self.mapped[ident]:
            parts.append(("controllers: " + "; ".join(self.mapped[ident])) if full else f"{len(self.mapped[ident])} controller(s)")
        return head + (": " + " | ".join(parts) if parts else "")

    # -- whole song ---------------------------------------------------------------------------

    def to_speakers(self):
        """The devices between the speakers and the nearest mixer channels, last one first."""
        hw = next((i for i, d in self.song.devices.items() if d["raw_type"] == HARDWARE), None)
        feeds = [c for c in self.song.into.get(hw, []) if self.song.devices.get(c["from"], {}).get("raw_type") != MASTER]
        return (hw, self.song.upstream(hw)) if feeds else (hw, [])

    def overview(self, chains=True):
        s = self.song
        info = s.info
        tempo = int(info.get("SONGTEMPO") or 0) / 1000
        size = int(info.get("SONGLENGTHPPQ") or 0)
        secs = int(info.get("SONGLENGTHMS") or 0) // 1000
        out = [f"SONG {self.path.name} | saved {time.strftime('%Y-%m-%d %H:%M', time.localtime(self.stamp))} | Reason {info.get('PROGRAMVERSION', '?')} | "
               f"{tempo:g} BPM, {info.get('SONGSIGNATURE') or '4/4'}, {s.bar(size) - 1:.0f} bars ({secs // 60}:{secs % 60:02d})",
               f"{len(s.devices)} devices, {len(s.cables)} cables, {len(s.tracks)} tracks, {len(s.mappings)} controller mappings"
               + (f" | ReFills: {info['REFILLS']}" if info.get("REFILLS") else ""),
               "This is the last save, not later changes. Numbers without a unit are knob positions 0-127 (0-1 on Rack Extensions); "
               "100 is 0 dB on an LM6. Automated knobs move during playback."]
        hw, path = self.to_speakers()
        used = set()
        if path:
            chain = [i for i in reversed(path) if not s.is_channel(i)]
            src = [i for i in path if s.is_channel(i)]
            out += ["", "TO THE SPEAKERS AND THE EXPORT (straight to the hardware, NOT through the Master Section: its fader does not change this):",
                    "  " + " → ".join([" + ".join(self.name(i) for i in src)] + [self.name(i) for i in chain] + ["Hardware out"])]
            out += ["  " + self.line(i) for i in chain]
            used.update(chain)
        master = next((i for i, d in s.devices.items() if d["raw_type"] == MASTER), None)
        out += ["", "MIXER CHANNELS (level → destination), below each the devices feeding it, nearest first:"]
        if master is not None:
            out.append(f"  Master Section {self.level(master)}")
        for c in s.channels():
            up = s.upstream(c)
            t = self.track.get(c)
            clips = f" | {t['clips']} clip(s)" if t and t["clips"] else ""
            out.append(f"  {self.name(c)} #{c} {self.level(c)} → {self._parent(c) or 'Master Section'}{clips}" + (":" if up and chains else f" | {len(up)} device(s)" if up else ""))
            if chains:
                out += ["    " + (f"{self.name(u)} #{u} (listed above)" if u in used else self.line(u)) for u in up if not s.is_channel(u)]
            used.update(up)
        idle, dead = s.unused(), s.no_output()
        rest = [i for i, d in s.devices.items() if i not in used and not s.is_channel(i) and i not in idle and d["raw_type"] not in (MASTER, HARDWARE)]
        if rest:
            out += ["", "OTHER DEVICES:"] + ["  " + self.line(i) for i in rest]
        out += ["", "WORTH KNOWING:"]
        off = [i for i in s.devices if self.power(i) != "on"]
        if off:
            out.append(f"  switched off or bypassed ({len(off)}): " + ", ".join(f"{self.name(i)} #{i}" for i in off))
        if idle:
            out.append("  neither cable nor track: " + ", ".join(f"{self.name(i)} #{i}" for i in idle))
        if dead:
            out.append("  gets sound but sends it nowhere: " + ", ".join(f"{self.name(i)} #{i}" for i in dead))
        surfaces = defaultdict(int)
        for m in s.mappings:
            surfaces[m["surface"]] += 1
        if surfaces:
            out.append("  controllers: " + ", ".join(f"{k} ({n})" for k, n in sorted(surfaces.items(), key=lambda x: -x[1])))
        out += ["", "TRACKS in sequencer order: " + ", ".join(self.name(t["device_id"]) for t in s.tracks),
                "", "More on request: scan_song(device='name or #number') = every knob and controller of one device or of a channel's whole chain."]
        text = "\n".join(out)
        return self.overview(chains=False) if chains and len(text) > LIMIT else text

    def _parent(self, ident):
        p = self.song.parents.get(ident)
        return self.name(p) if p in self.song.devices else None

    def details(self, wanted):
        s = self.song
        if wanted.strip().lower() == "all":
            return "\n".join(self.line(i, full=True) for i in s.devices)
        key = wanted.strip().lower()
        if re.fullmatch(r"#?\d+", key) and int(key.lstrip("#")) in s.devices:
            hits = [int(key.lstrip("#"))]
        else:
            hits = [i for i in s.devices if self.name(i).lower() == key] or [i for i in s.devices if key in self.name(i).lower()]
        if not hits:
            raise ValueError(f"no device called '{wanted}'")
        out = []
        for i in hits[:12]:
            out.append(self.line(i, full=True))
            if s.is_channel(i):
                out += ["    ← " + self.line(u, full=True) for u in s.upstream(i)]
            else:
                n = s.neighbours(i)
                for label, side in (("gets sound from", "inputs"), ("sends to", "outputs")):
                    if n[side]:
                        out.append(f"    {label}: " + ", ".join(dict.fromkeys(x["device"] for x in n[side])))
        if len(hits) > 12:
            out.append(f"... and {len(hits) - 12} more devices match")
        return "\n".join(out)
