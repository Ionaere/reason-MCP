"""listen(): transport, recorder protocol and measurements, with a fake recorder instead of macOS."""

import json
import sys
import time

import numpy as np
import pytest

from reason_mcp import analyze, capture, listening, server

FAKE = '''
import sys, time, json, numpy as np
from reason_mcp.capture import write_wav
print("READY", flush=True); t0 = time.monotonic()
sys.stdin.readline(); n = int((time.monotonic() - t0) * 48000)
t = np.arange(n) / 48000
x = 0.5 * np.sin(2 * np.pi * 55 * t) + 0.01 * np.sin(2 * np.pi * 9000 * t)
write_wav(sys.argv[1], np.stack([x, x], 1), 48000)
print(json.dumps({"file": sys.argv[1], "seconds": n / 48000, "t0": t0}))
'''


class _Song:
    """A song whose bar lasts 0.25 s while playing."""

    def __init__(self):
        self.start, self.first, self.calls = None, 1, []

    def find(self, name):
        from types import SimpleNamespace as NS
        if name == "Play":
            return NS(value=int(self.start is not None), text="")
        bar = self.first + (int((time.monotonic() - self.start) / 0.25) if self.start else 0)
        return NS(text=str(bar), value=0)

    def wait_idle(self, timeout=0):
        return True

    def press(self, link, item):
        self.calls.append(item)
        self.start = time.monotonic() if item == "Play" else None

    def locate(self, bar):
        self.first = bar


@pytest.fixture()
def song(monkeypatch, tmp_path):
    s = _Song()
    monkeypatch.setattr(server, "_surface", lambda name: s)
    monkeypatch.setattr(server, "_press", s.press)
    monkeypatch.setattr(server, "_require", lambda link, name: name)
    monkeypatch.setattr(server, "locate", s.locate)
    monkeypatch.setenv("REASON_MCP_RECORDINGS", str(tmp_path))
    s.cmd = [sys.executable, "-c", FAKE, str(tmp_path / "listen.wav")]
    return s


def test_listen_bars(song, tmp_path):
    job = {}
    listening.start(server, job, 40, 46, 0, "", song.cmd)
    r = job["result"]
    assert song.calls == ["Play", "Stop"]
    assert 1.3 < r["seconds"] < 1.8
    assert [b["bar"] for b in r["per_bar_db"]] == [40, 41, 42, 43, 44, 45]
    assert r["low_end_peaks"][0]["note"] == "A1"
    assert abs(r["peak_dbfs"] + 6) < 0.3 and r["flat_topped_peaks"] == 0
    assert (tmp_path / "listen.png").exists()


def test_listen_reports_recorder_errors(song):
    job = {}
    listening.start(server, job, 1, 3, 0, "", [sys.executable, "-c", "print('{\"error\": \"no permission\"}')"])
    assert job["error"] == "no permission" and song.calls == []


def test_answer_has_text_and_picture(song, monkeypatch):
    job = {}
    listening.start(server, job, None, None, 0.6, "kick solo", song.cmd[:-1] + [song.cmd[-1]])
    # recorded under listen.wav by the fake; the name only labels the job
    assert "kick solo" in job["title"] and song.calls == []


def test_flat_tops_and_silence(tmp_path):
    t = np.arange(48000) / 48000
    x = np.clip(1.6 * np.sin(2 * np.pi * 50 * t), -1, 1)
    capture.write_wav(tmp_path / "a.wav", np.stack([x, x], 1), 48000)
    assert analyze.analyze(tmp_path / "a.wav")["flat_topped_peaks"] >= 190
    capture.write_wav(tmp_path / "b.wav", np.zeros((48000, 2)), 48000)
    assert analyze.analyze(tmp_path / "b.wav")["silent"]


def test_tool_returns_picture(song, monkeypatch):
    import asyncio
    real = listening.start
    monkeypatch.setattr(server.importlib, "reload", lambda m: m)
    monkeypatch.setattr(listening, "start", lambda *a: real(*a, song.cmd))
    out = asyncio.run(server.mcp.call_tool("listen", {"from_bar": 5, "to_bar": 7}))
    kinds = [c.type for c in (out[0] if isinstance(out, tuple) else out)]
    assert kinds == ["text", "image"]
