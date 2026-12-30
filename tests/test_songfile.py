import struct

import pytest

pytest.importorskip("mcp")
from reason_mcp import songfile as S  # noqa: E402


def ch(tag, data, kind=b""):
    body = kind + data
    return tag + struct.pack(">I", len(body)) + body + b"\0" * (len(body) & 1)


def ps(t):
    return struct.pack(">I", len(t)) + t.encode()


def dev(i, name, kind, pad=0):
    return ch(b"FORM", ch(b"DESC", b"\xbc\x02\x05\0\0\xff" + struct.pack(">I", i) + ps(name) + b"\0" * 9 + ps(kind) + b"\0" * 12)
              + ch(b"BODY", b"\x55" * pad), b"DEVI")


def build(tmp_path, gap, index=False):
    devices = dev(0, "Hardware Interface", S.HARDWARE) + dev(4078, "Master Section", S.MASTER) + dev(1, "KICK", S.MIX) \
        + dev(2, "Loop", "Dr.REX Loop Player", 300_001) + dev(3, "Echo", "The Echo", 300_000) + dev(4, "Spare", "RV7000 Reverb")
    cn = lambda a, ap, b, bp: ch(b"CNCT", b"\xbc\x02\x01\0\0\0" + struct.pack(">5I", b, bp, a, ap, 1))
    sovr = ch(b"SOVR", b"\xbc\x03\0\0\0" + ps("MIDI Mix") + ps("m") + ps("x") + ps("Ch1-CC 48") + b"\0\0\0\0\xff\0\0\0\0"
              + struct.pack(">I", 2) + ps("Filter Freq"))
    trk = ch(b"FORM", ch(b"TRDC", b"\xbc\x05\x01\0\0\0\0\0\0" + struct.pack(">I", 2) + b"\0" * 14), b"TRFM")
    body = b"RS1300" + b"\0" * 58 + ch(b"CAT ", devices, b"DEVL") + ch(b"CAT ", cn(2, 0, 3, 0) + cn(3, 0, 1, 4), b"CCTL") \
        + ch(b"FORM", ch(b"PLNC", b"\xbc\x01\0\0\0" + struct.pack(">2I", 1, 4078)), b"PLCL") + ch(b"LIST", sovr, b"SOVL") \
        + ch(b"CAT ", ch(b"CAT ", trk, b"TTCT"), b"SQCT")
    song = ch(b"FORM", ch(b"CAT ", ch(b"FORM", ch(b"WWID", b"\xbc\x01\0\0\0\0" + ps("SONGTEMPO")) + ch(b"BODY", ps("126000")), b"WWWI"), b"WWWI")
              + ch(b"BODY", body), b"X15S")
    pages = [song[i:i + S.PAGE].ljust(S.PAGE, b"\0") for i in range(0, len(song), S.PAGE)]
    junk = [bytes([200 + i]) * S.PAGE for i in range(3)]
    order = junk + pages[:1] + (junk if gap else []) + pages[1:]
    head = b"X15_FILE" + struct.pack(">I", S.PAGE)
    if index:  # pages scattered over the file, an outdated copy in front, and the list that names the right ones
        old = pages[0].replace(b"KICK", b"PAST")
        order = [old] + junk[:1] + pages[::-1] + junk[1:]
        where = [len(order) - 3 - i for i in range(len(pages))]
        lists = [[0] + where[1:], where]
        root = lambda chain: (b"\xff" * 8 + struct.pack(f">IIQQ{len(chain)}Q", 1, 1, len(song), len(chain), *chain) + b"\xc0\xca\xc0\x1a").ljust(S.PAGE, b"\xfe")
        order += [root(c) for c in lists]
        head += struct.pack(">IQQHQQH", 36, 6, len(order) - 1, 0, 5, len(order) - 2, 0)
    f = tmp_path / "t.reason"
    f.write_bytes(head.ljust(S.HEADER, b"\0") + b"".join(order))
    return f


def test_page_index_names_the_last_save(tmp_path):
    song = S.Song(build(tmp_path, False, index=True))
    assert song.copies == 1 and song.devices[1]["name"] == "KICK" and len(song.tracks) == 1 and len(song.cables) == 2


@pytest.mark.parametrize("gap", [False, True])
def test_structure(tmp_path, gap):
    from reason_mcp import server
    f = build(tmp_path, gap)
    song = S.Song(f)
    assert len(song.devices) == 6 and song.info["SONGTEMPO"] == "126000"
    assert song.upstream(1) == [3, 2] and song.parents == {1: 4078}
    assert song.unused() == [4] and song.no_output() == []
    assert song.mappings == [{"surface": "MIDI Mix", "control": "Ch1-CC 48", "device_id": 2, "parameter": "Filter Freq"}]
    assert [t["device_id"] for t in song.tracks] == [2]
    for view in ("overview", "devices", "tracks", "cables", "controllers"):
        assert server.song_structure(view=view, path=str(f))["file"] == str(f)
    chain = server.song_structure(view="chain", device="kick", path=str(f))
    assert len(chain["cables"]) == 2 and chain["goes_to"].startswith("Master")
    assert "Filter Freq" in server.song_structure(view="device", device="#2", path=str(f))["mappings"][0]


def test_rejects_other_files(tmp_path):
    f = tmp_path / "x.reason"
    f.write_bytes(b"X15_FILE" + struct.pack(">I", S.PAGE) + b"\0" * (S.PAGE * 2))
    with pytest.raises(S.SongError):
        S.Song(f)


def parm(small, big=()):
    return b"\xbc\x01\x01\0\0" + bytes([len(small)]) + b"".join(bytes(x) for x in small) \
        + bytes([len(big)]) + b"".join(bytes([i]) + struct.pack(">I", v) for i, v in big)


def test_scan_reads_knobs_and_loops(tmp_path):
    from reason_mcp import scan, server
    eq = parm([(2, 0), (5, 1), (6, 33), (7, 0), (8, 0), (11, 0)], [(1, 291)])
    device = {"raw_type": "MClass High Definition Equalizer", "data": {"patch PARM": eq, "PARM": parm([(0, 2)])}}
    ks = scan.knobs(device)
    assert ks["Power"] == "off" and ks["Param 1"] == "on" and ks["Param 1 Freq"] == "240 Hz" and ks["Param 1 Gain"] == "+9.4 dB"
    slot = lambda name, tail: b"REX \xff\xff\xff\xff\0\0\0\0\xbc\x01\0\0\0" + ps(name) + b"\0\x01" + tail
    loaded = b"\x01\xbc\x04\x01\0\0\x01" + struct.pack(">2I", 94, 82)
    assert scan._files({"patch BODY": slot("Kit 10", loaded) + slot("Other", b"\0" * 14)}) == ["Kit 10 (82 slices)", "empty"]
    rack = {"raw_type": "x", "data": {"patch BODY": b'<?xml version="1.0"?><Value property="Dry-Wet"  type="number" >\r\n 0.25\r\n </Value>'}}
    assert scan.knobs(rack) == {"Dry-Wet": "0.25"}
    assert scan.fader_db(733) == "≈ 0.0 dB" and scan.fader_db(0) == "silent"

    f = build(tmp_path, True)
    text = server.scan_song(path=str(f))
    assert "126 BPM" in text and "Loop [Dr.REX] #2" in text and "Spare #4" in text
    assert "Filter Freq ← MIDI Mix" in server.scan_song(device="kick", path=str(f))
    assert "Echo" in server.scan_song(device="all", path=str(f))
    with pytest.raises(ValueError):
        server.scan_song(device="nothing", path=str(f))
