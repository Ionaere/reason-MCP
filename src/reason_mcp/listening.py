"""Play a stretch of the song, record Reason's own sound and measure it.

Reloaded by the server on every call, so it can be changed without restarting anything.
"""

import json
import os
import re
import subprocess
import sys
import time
from pathlib import Path


def folder():
    home = Path.home() / "reason-mcp"
    path = Path(os.environ.get("REASON_MCP_RECORDINGS") or (home if home.is_dir() else Path.home() / "Music") / "recordings")
    path.mkdir(parents=True, exist_ok=True)
    return path


def _bar(server, link):
    item = link.find("Bar Position")
    return int(server._number(item.text) or 0) if item else 0


def _playing(link):
    item = link.find("Play")
    return bool(item and (item.value or item.text == "1"))


def _press(server, link, name):
    """Press at once. The tools first wait for a quiet surface, which never comes while the song plays."""
    server._press(link, server._require(link, name))


def record(server, job, wav, from_bar, to_bar, seconds, capture_cmd=None):
    """Runs in a thread; fills job with 'result' or 'error'."""
    link = server._surface("main")
    cmd = capture_cmd or [sys.executable, "-m", "reason_mcp.capture", str(wav)]
    proc = subprocess.Popen(cmd, stdin=subprocess.PIPE, stdout=subprocess.PIPE, stderr=subprocess.PIPE, text=True)
    started_here = False
    try:
        line = proc.stdout.readline().strip()
        if line != "READY":
            err = line or proc.stderr.read()[-1500:]
            job["error"] = json.loads(line).get("error", line) if line.startswith("{") else f"recorder failed: {err}"
            return
        marks = []
        if from_bar is not None:
            if _playing(link):
                _press(server, link, "Stop")
                time.sleep(0.3)
            server.locate(from_bar)
            link.wait_idle(timeout=5)
            marks.append((time.monotonic(), from_bar))
            _press(server, link, "Play")
            started_here = True
        t0 = time.monotonic()
        last = from_bar
        while proc.poll() is None:
            time.sleep(0.01)
            now = time.monotonic()
            job["elapsed"] = round(now - t0, 1)
            if from_bar is None:
                if now - t0 >= seconds:
                    break
                continue
            bar = _bar(server, link)
            job["bar"] = bar
            if bar != last:
                if bar < last or bar >= to_bar:  # the end, or a loop jumped back
                    break
                marks.append((now, bar))
                last = bar
            elif now - t0 > 3 and not _playing(link):
                break  # stopped by the user
            if now - t0 > 850:
                break
        if started_here:
            _press(server, link, "Stop")
        out, err = proc.communicate("stop\n", timeout=60)
        lines = [s for s in out.splitlines() if s.startswith("{")]
        info = json.loads(lines[-1]) if lines else {"error": f"recorder failed: {err[-1500:]}"}
        if "error" in info:
            job["error"] = info["error"]
            return
        meta = {"bars": [[t - info["t0"], b] for t, b in marks], "title": job["title"]}
        png = str(wav)[:-4] + ".png"
        done = subprocess.run([sys.executable, "-m", "reason_mcp.analyze", str(wav), png, json.dumps(meta)],
                              capture_output=True, text=True, timeout=120)
        if done.returncode:
            job["error"] = f"analysis failed: {done.stderr[-1500:]}"
            return
        job["result"] = {"what": job["title"], "file": str(wav), **json.loads(done.stdout.splitlines()[-1])}
        extra = {k: v for k, v in info.items() if k not in ("file", "seconds", "t0")}
        if extra:
            job["result"]["recorder_notes"] = extra
    except Exception as e:
        job["error"] = f"{type(e).__name__}: {e}"
        if started_here:
            try:
                _press(server, link, "Stop")
            except Exception:
                pass
    finally:
        if proc.poll() is None:
            proc.kill()
        job["done"] = True


def start(server, job, from_bar, to_bar, seconds, name, capture_cmd=None):
    if (from_bar is None) != (to_bar is None):
        raise ValueError("give both from_bar and to_bar, or neither")
    if from_bar is not None and to_bar <= from_bar:
        raise ValueError("to_bar must be greater than from_bar (it is where listening stops)")
    safe = re.sub(r"[^\w .-]", "", name).strip() or "listen"
    job["title"] = f"bars {from_bar}-{to_bar}" if from_bar is not None else f"{seconds:g} s as it plays"
    if name:
        job["title"] = f"{safe}: {job['title']}"
    wav = folder() / f"{safe}.wav"
    record(server, job, wav, from_bar, to_bar, seconds, capture_cmd)
