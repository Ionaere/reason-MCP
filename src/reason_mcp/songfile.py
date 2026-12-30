"""Read-only parser for saved .reason songs: devices, cables, routing, tracks, controller mappings.

The layout was worked out from Reason 13 and 14 songs (it is undocumented). A file is a 52-byte header
plus 256 KiB pages. The header names two index pages with a revision number each; the higher revision is
the last save. An index page lists the pages of every stream, and the stream that starts with FORM X15S is
the song itself, an IFF tree (FORM/CAT/LIST). Without a usable index the pages are found by checking which
run makes the whole tree parse. A layout this module does not understand raises SongError instead of
returning wrong data.
"""

import mmap
import struct
from collections import defaultdict, deque

HEADER, PAGE = 52, 262144
GROUPS = (b"FORM", b"CAT ", b"LIST", b"PROP")
MIX, DISK = "X15 Main Mixer Mix Channel", "X15 Main Mixer Disk Channel"
MASTER, HARDWARE = "X15 Main Mixer Master Section", "Reason Hardware Interface Device"


class SongError(ValueError):
    pass


def _u32(b, o):
    return struct.unpack_from(">I", b, o)[0]


def _ok(tag):
    return all(48 <= c <= 57 or 65 <= c <= 90 or 97 <= c <= 122 or c == 32 for c in tag)


def _parses(b, o, end):
    while o + 8 <= end:
        tag, size = b[o:o + 4], _u32(b, o + 4)
        stop = o + 8 + size
        if len(tag) < 4 or not _ok(tag) or stop > end or stop > len(b):
            return False
        if tag in GROUPS and size >= 4 and not _parses(b, o + 12, stop):
            return False
        o = stop + (size & 1)
    return True


def _chunks(b, o, end):
    """Direct children: (tag, kind or None, content start, content end)."""
    while o + 8 <= end:
        tag, size = b[o:o + 4], _u32(b, o + 4)
        if not _ok(tag) or o + 8 + size > end:
            return
        group = tag in GROUPS
        yield tag, b[o + 8:o + 12] if group else None, o + (12 if group else 8), o + 8 + size
        o += 8 + size + (size & 1)


def _pstr(b, o):
    n = _u32(b, o)
    if n > 4096 or o + 4 + n > len(b):
        raise SongError("unexpected string length")
    return b[o + 4:o + 4 + n].decode("utf-8", "replace"), o + 4 + n


def _indexed_streams(m):
    """Song streams named by the page index, last save first."""
    pages = (len(m) - HEADER) // PAGE
    roots = sorted((struct.unpack_from(">2Q", m, o) for o in (16, 34)), reverse=True)
    for revision, page in roots:
        if not revision or page >= pages:
            continue
        o = HEADER + page * PAGE
        end = o + PAGE
        streams, o = _u32(m, o + 8), o + 12
        for _ in range(min(streams, 4096)):
            if o + 20 > end:
                break
            _, size, count = struct.unpack_from(">I2Q", m, o)
            o += 20
            if o + 8 * count + 4 > end or count > pages:
                break
            chain = struct.unpack_from(f">{count}Q", m, o)
            o += 8 * count + 4
            if not chain or max(chain) >= pages:
                continue
            at = HEADER + chain[0] * PAGE
            if m[at:at + 4] == b"FORM" and m[at + 8:at + 12] == b"X15S":
                length = _u32(m, at + 4) + 8
                yield b"".join(m[HEADER + q * PAGE:HEADER + (q + 1) * PAGE] for q in chain)[:length], length
                break


def _song_stream(path):
    """(song bytes, start of the device list, number of candidates)."""
    with open(path, "rb") as f, mmap.mmap(f.fileno(), 0, access=mmap.ACCESS_READ) as m:
        if m[:8] != b"X15_FILE" or _u32(m, 8) != PAGE:
            raise SongError("not a Reason song in the known format")
        for s, length in _indexed_streams(m):
            d = s.find(b"DEVL") - 8
            if len(s) == length and d >= 0 and _parses(s, d, length):
                return s, d, 1
        return _search_stream(m)


def _search_stream(m):
    pages = (len(m) - HEADER) // PAGE
    found, at = [], m.find(b"X15S")
    while at >= 0:
        start = at - 8
        if start >= HEADER and m[start:start + 4] == b"FORM":
            size = _u32(m, start + 4) + 8
            page, off = divmod(start - HEADER, PAGE)
            need = (off + size + PAGE - 1) // PAGE
            first = m[start:HEADER + (page + 1) * PAGE]
            runs = [page + 1] + [q for q in range(pages - 1, 0, -1) if q != page + 1]
            for q in runs:
                s = first + m[HEADER + q * PAGE:HEADER + min(pages, q + need) * PAGE]
                d = s.find(b"DEVL") - 8
                if d < 0:
                    continue
                # Everything up to the end of the song must line up, not only the device list.
                if len(s) >= size and _parses(s, d, size):
                    found.append((s[:size], d))
                    break
        at = m.find(b"X15S", at + 4)
    if not found:
        raise SongError("could not assemble the song data; the format may be newer than this parser")
    return found[-1][0], found[-1][1], len(found)


CLIPS = {b"SAUT": "automation", b"SPTN": "pattern/loop", b"SNTE": "notes", b"SAUD": "audio"}


class Song:
    def __init__(self, path):
        self.path = str(path)
        b, start, self.copies = _song_stream(path)
        self.info, self.devices, self.cables = {}, {}, []
        self.parents, self.tracks, self.mappings = {}, [], []
        for tag, kind, o, e in _chunks(b, 12, len(b)):
            if kind == b"WWWI":
                self._read_info(b, o, e)
        for tag, kind, o, e in _chunks(b, start, len(b)):
            if kind == b"DEVL":
                for _, k, do, de in _chunks(b, o, e):
                    if k == b"DEVI":
                        self._read_device(b, do, de)
            elif kind == b"CCTL":
                for t, _, co, ce in _chunks(b, o, e):
                    if t == b"CNCT" and ce - co >= 26:
                        to, to_port, src, src_port, auto = struct.unpack_from(">5I", b, co + 6)
                        self.cables.append({"from": src, "out": src_port, "to": to, "in": to_port, "auto": bool(auto)})
            elif kind == b"PLCL":
                for t, _, co, ce in _chunks(b, o, e):
                    if t == b"PLNC":
                        child, parent = struct.unpack_from(">2I", b, co + 5)
                        self.parents[child] = parent
            elif kind == b"SOVL":
                for t, _, co, ce in _chunks(b, o, e):
                    if t == b"SOVR":
                        self._read_mapping(b[co:ce])
            elif kind == b"SQCT":
                self._read_tracks(b, o, e)
        self.into, self.out_of = defaultdict(list), defaultdict(list)
        for c in self.cables:
            self.into[c["to"]].append(c)
            self.out_of[c["from"]].append(c)

    # -- reading ----------------------------------------------------------------------------

    def _read_info(self, b, o, e):
        for _, _, fo, fe in _chunks(b, o, e):
            key = val = None
            for t, _, co, ce in _chunks(b, fo, fe):
                if t == b"WWID":
                    key = _pstr(b, co + 6)[0]
                elif t == b"BODY":
                    val = _pstr(b, co)[0]
            if key:
                self.info[key] = val

    def _read_device(self, b, o, e):
        device, data = None, {}
        for t, k, co, ce in _chunks(b, o, e):
            if t == b"DESC":
                d = b[co:ce]
                ident = _u32(d, 6)
                name, p = _pstr(d, 10)
                kind, _ = _pstr(d, p + 9)
                device = {"id": ident, "name": name, "type": self._type_name(kind), "raw_type": kind}
            elif k == b"PTCH":
                for t2, _, a, c in _chunks(b, co, ce):
                    data["patch " + t2.decode("latin1")] = b[a:c]
            elif k is None:
                data[t.decode("latin1")] = b[co:ce]
        if device:
            device["data"] = data  # raw settings; see scan.py
            self.devices[device["id"]] = device

    @staticmethod
    def _type_name(kind):
        if kind.lstrip(".").lower().startswith("vst"):
            parts = kind.split(".", 2)
            return "VST: " + (parts[2] if len(parts) > 2 else kind)
        return {MIX: "Mix Channel", DISK: "Audio Track", MASTER: "Master Section", HARDWARE: "Hardware Interface"}.get(kind, kind)

    def _read_mapping(self, d):
        surface, p = _pstr(d, 5)
        _, p = _pstr(d, p)
        _, p = _pstr(d, p)
        control, p = _pstr(d, p)
        key = d[p + 4]
        for q in range(p + 5, len(d) - 3):  # item name closes the record
            if _u32(d, q) == len(d) - q - 4:
                item, dev = d[q + 4:].decode("utf-8", "replace"), _u32(d, q - 4)
                self.mappings.append({"surface": surface, "control": control + (f" note {key}" if control == "Keyboard" and key != 255 else ""),
                                      "device_id": dev, "parameter": item})
                return

    def _read_tracks(self, b, o, e):
        for _, kind, co, ce in _chunks(b, o, e):
            if kind == b"TRFM":
                ident, clips, lanes, automated = None, [], 0, []
                for t, k, to, te in _chunks(b, co, ce):
                    if t == b"TRDC":
                        ident = _u32(b, to + 9)
                    elif k == b"LNCT":
                        for _, lk, lo, le in _chunks(b, to, te):
                            if lk == b"LANF":
                                lanes += 1
                                for x, ck, xo, xe in _chunks(b, lo, le):
                                    if x == b"LASC" and xe - xo == 11:  # a parameter lane (note lanes have 9 bytes)
                                        automated.append(b[xo + 1])
                                    elif ck == b"LCCT":
                                        clips += self._read_clips(b, xo, xe)
                self.tracks.append({"device_id": ident, "lanes": lanes, "clips": len(clips), "automated": automated,
                                    "placed": clips})
            elif kind is not None:
                self._read_tracks(b, co, ce)

    def _read_clips(self, b, o, e):
        """[(kind, start, length)] in ticks; 15360 ticks are one quarter note."""
        out = []
        for _, k, co, ce in _chunks(b, o, e):
            if k != b"LCFM":
                continue
            for _, k2, so, se in _chunks(b, co, ce):
                for _, k3, fo, fe in _chunks(b, so, se) if k2 is not None else ():
                    if k3 is None:
                        continue
                    what, start, length = "clip", 0, 0
                    for t, _, xo, xe in _chunks(b, fo, fe):
                        if t == b"SNIC" and xe - xo >= 13:
                            start, length = _u32(b, xo + 5), _u32(b, xo + 9)
                        what = CLIPS.get(t, what)
                    out.append((what, start, length))
        return out

    def bar(self, ticks):
        """Bar number of a tick position (songs with one time signature)."""
        try:
            top, bottom = map(int, (self.info.get("SONGSIGNATURE") or "4/4").split("/"))
        except ValueError:
            top, bottom = 4, 4
        return ticks / (15360 * 4 * top / bottom) + 1

    # -- views ------------------------------------------------------------------------------

    def label(self, ident):
        d = self.devices.get(ident)
        return f"#{ident} (not in file)" if d is None else f"{d['name'].strip() or '(unnamed)'} [{d['type']}] #{ident}"

    def is_channel(self, ident):
        return self.devices.get(ident, {}).get("raw_type") in (MIX, DISK)

    def channels(self):
        return [i for i in self.devices if self.is_channel(i)]

    def upstream(self, ident):
        """Every device that feeds a channel through cables, nearest first, stopping at other channels."""
        seen, order, queue = {ident}, [], deque([ident])
        while queue:
            for c in self.into[queue.popleft()]:
                s = c["from"]
                if s in seen or self.devices.get(s, {}).get("raw_type") in (MASTER, HARDWARE):
                    continue
                seen.add(s)
                order.append(s)
                if not self.is_channel(s):
                    queue.append(s)
        return order

    def neighbours(self, ident):
        fmt = lambda c, side: {"device": self.label(c[side]), "out": c["out"], "in": c["in"], "auto_routed": c["auto"]}
        return {"inputs": [fmt(c, "from") for c in self.into[ident]], "outputs": [fmt(c, "to") for c in self.out_of[ident]]}

    def unused(self):
        """Devices with neither a cable nor a sequencer track (channels, master and hardware excluded)."""
        on_track = {t["device_id"] for t in self.tracks}
        return [i for i, d in self.devices.items()
                if d["raw_type"] not in (MIX, DISK, MASTER, HARDWARE) and i not in on_track
                and not self.into[i] and not self.out_of[i]]

    def no_output(self):
        """Devices that receive signal but send it nowhere."""
        return [i for i, d in self.devices.items()
                if d["raw_type"] not in (MIX, DISK, MASTER, HARDWARE) and self.into[i] and not self.out_of[i]]
