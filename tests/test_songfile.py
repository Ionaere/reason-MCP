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


def build(tmp_path, gap):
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
    f = tmp_path / "t.reason"
    f.write_bytes((b"X15_FILE" + struct.pack(">I", S.PAGE)).ljust(S.HEADER, b"\0") + b"".join(order))
    return f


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
