"""Read-only parser for saved .reason songs: devices, cables, routing, tracks, controller mappings.

The layout was worked out from Reason 14 songs (it is undocumented). A file is a 52-byte header plus
256 KiB pages; the song itself is an IFF tree (FORM/CAT/LIST) that starts on one page and continues on
a later run of pages. The continuation is found by checking which run makes the whole tree parse, so
a layout this module does not understand raises SongError instead of returning wrong data.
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


def _song_stream(path):
    with open(path, "rb") as f, mmap.mmap(f.fileno(), 0, access=mmap.ACCESS_READ) as m:
        if m[:8] != b"X15_FILE" or _u32(m, 8) != PAGE:
            raise SongError("not a Reason song in the known format")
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
                    # Cheap test first: the chunk that crosses the page border must line up.
                    if _parses(s, d, d + 8 + _u32(s, d + 4)):
                        found.append((s[:size], d))
                        break
            at = m.find(b"X15S", at + 4)
    if not found:
        raise SongError("could not assemble the song data; the format may be newer than this parser")
    return found[-1][0], found[-1][1], len(found)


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
        for t, _, co, ce in _chunks(b, o, e):
            if t == b"DESC":
                d = b[co:ce]
                ident = _u32(d, 6)
                name, p = _pstr(d, 10)
                kind, _ = _pstr(d, p + 9)
                self.devices[ident] = {"id": ident, "name": name, "type": self._type_name(kind), "raw_type": kind}
                return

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
                ident, clips, lanes = None, 0, 0
                for t, k, to, te in _chunks(b, co, ce):
                    if t == b"TRDC":
                        ident = _u32(b, to + 9)
                    elif k == b"LNCT":
                        for _, lk, lo, le in _chunks(b, to, te):
                            if lk == b"LANF":
                                lanes += 1
                                clips += sum(1 for _, ck, cs, cx in _chunks(b, lo, le) if ck == b"LCCT"
                                             for _, x, _, _ in _chunks(b, cs, cx) if x == b"LCFM")
                self.tracks.append({"device_id": ident, "lanes": lanes, "clips": clips})
            elif kind is not None:
                self._read_tracks(b, co, ce)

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
