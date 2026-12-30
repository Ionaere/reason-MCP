"""Measure a WAV and draw its spectrum so that a model without ears can follow the music.

    python -m reason_mcp.analyze IN.wav OUT.png '{"bars": [[seconds, bar], ...]}'

Prints one JSON line with the measurements.
"""

import json
import struct
import sys

import numpy as np

NAMES = "C C# D D# E F F# G G# A A# B".split()
BANDS = (("sub 20-40", 20, 40), ("kick 40-80", 40, 80), ("bass 80-160", 80, 160), ("low mid 160-500", 160, 500),
         ("mid 500-2k", 500, 2000), ("presence 2-6k", 2000, 6000), ("air 6-16k", 6000, 16000))


def db(x):
    return round(float(20 * np.log10(max(float(x), 1e-7))), 1)


def read_wav(path):
    raw = open(path, "rb").read()
    pos, fmt, data = 12, None, b""
    while pos + 8 <= len(raw):
        tag, size = raw[pos:pos + 4], struct.unpack("<I", raw[pos + 4:pos + 8])[0]
        body = raw[pos + 8:pos + 8 + size]
        if tag == b"fmt ":
            fmt = struct.unpack("<HHIIHH", body[:16])
        elif tag == b"data":
            data = body
        pos += 8 + size + (size & 1)
    kind, ch, rate, bits = fmt[0], fmt[1], fmt[2], fmt[5]
    if kind == 3:
        x = np.frombuffer(data, "<f4").astype("f8")
    elif bits == 16:
        x = np.frombuffer(data, "<i2") / 32768.0
    elif bits == 24:
        b = np.frombuffer(data[: len(data) // 3 * 3], "u1").reshape(-1, 3).astype("i4")
        x = ((b[:, 0] << 8 | b[:, 1] << 16 | b[:, 2] << 24) >> 8) / 8388608.0
    else:
        raise ValueError(f"unsupported WAV: format {kind}, {bits} bit")
    x = x[: len(x) // ch * ch].reshape(-1, ch)
    return (np.repeat(x, 2, axis=1) if ch == 1 else x[:, :2]), rate


def loudness(x, sr):
    """Integrated loudness (BS.1770 gating; K weighting applied as a magnitude response)."""
    def biquad(f, b, a):
        z = np.exp(-2j * np.pi * f / 48000)
        return np.abs((b[0] + b[1] * z + b[2] * z * z) / (1 + a[0] * z + a[1] * z * z))

    n = len(x)
    f = np.minimum(np.fft.rfftfreq(n, 1 / sr), 23999)
    k = biquad(f, (1.53512485958697, -2.69169618940638, 1.19839281085285), (-1.69065929318241, 0.73248077421585))
    k = k * biquad(f, (1, -2, 1), (-1.99004745483398, 0.99007225036621))
    y = np.fft.irfft(np.fft.rfft(x, axis=0) * k[:, None], n, axis=0)
    size, hop = int(0.4 * sr), int(0.1 * sr)
    if n < size:
        return None
    c = np.vstack([[0, 0], np.cumsum(y * y, axis=0)])
    starts = np.arange(0, n - size + 1, hop)
    p = ((c[starts + size] - c[starts]) / size).sum(axis=1) + 1e-12
    p = p[-0.691 + 10 * np.log10(p) > -70]
    if not len(p):
        return None
    p = p[p > p.mean() / 10]
    return round(float(-0.691 + 10 * np.log10(p.mean())), 1)


def key_guess(mag, f):
    major = np.array([6.35, 2.23, 3.48, 2.33, 4.38, 4.09, 2.52, 5.19, 2.39, 3.66, 2.29, 2.88])
    minor = np.array([6.33, 2.68, 3.52, 5.38, 2.60, 3.53, 2.54, 4.75, 3.98, 2.69, 3.34, 3.17])
    sel = (f >= 150) & (f < 3000)
    pc = np.round(69 + 12 * np.log2(f[sel] / 440)).astype(int) % 12
    s = np.log1p(3 * mag[:, sel]).mean(axis=0)
    chroma = np.array([s[pc == k].mean() if (pc == k).any() else 0 for k in range(12)])
    if chroma.std() == 0:
        return []
    r = [(np.corrcoef(chroma, np.roll(t, k))[0, 1], f"{NAMES[k]} {label}")
         for k in range(12) for t, label in ((major, "major"), (minor, "minor"))]
    return [{"key": n, "fit": round(float(v), 2)} for v, n in sorted(r, reverse=True)[:3]]


def low_peaks(mono, sr):
    n = min(len(mono), 1 << 17)
    n = 1 << int(np.log2(max(n, 2)))
    p = sum(np.abs(np.fft.rfft(mono[i:i + n] * np.hanning(n))) ** 2 for i in range(0, len(mono) - n + 1, n))
    f = np.fft.rfftfreq(n, 1 / sr)
    p, f = p[(f > 20) & (f < 250)], f[(f > 20) & (f < 250)]
    if len(p) < 9 or p.max() <= 0:
        return []
    w = max(2, int(2 / (f[1] - f[0])))
    hits = [i for i in range(len(p)) if p[i] == p[max(0, i - w):i + w + 1].max()]
    out = []
    for i in sorted(hits, key=lambda i: -p[i])[:6]:
        note = 69 + 12 * np.log2(f[i] / 440)
        out.append({"hz": round(float(f[i]), 1), "note": f"{NAMES[round(note) % 12]}{round(note) // 12 - 1}",
                    "db": round(float(10 * np.log10(p[i] / p.max())), 1)})
    return out


def clipping(x):
    """Flat tops: 3 or more equal samples in a row at the very top of the signal."""
    peak = np.abs(x).max()
    if peak <= 0:
        return 0
    count = 0
    for c in range(x.shape[1]):
        hot = np.concatenate([[0], (np.abs(x[:, c]) >= peak * 0.9999).astype(int), [0]])
        d = np.diff(hot)
        count += int(((np.where(d == -1)[0] - np.where(d == 1)[0]) >= 3).sum())
    return count


def at_ceiling(x):
    """How often the signal runs into 0 dBFS (stays above 98.5 % of full scale for 3+ samples)."""
    count = 0
    for c in range(x.shape[1]):
        d = np.diff(np.concatenate([[0], (np.abs(x[:, c]) >= 0.985).astype(int), [0]]))
        count += int(((np.where(d == -1)[0] - np.where(d == 1)[0]) >= 3).sum())
    return count


def picture(path, mag, f, seconds, bars, title):
    from PIL import Image, ImageDraw, ImageFont

    w, h, left, top, bottom = 1300, 520, 56, 26, 40
    edges = np.geomspace(25, 16000, 131)
    rows = []
    for a, b in zip(edges[:-1], edges[1:]):
        sel = (f >= a) & (f < b)
        rows.append(mag[:, sel].max(axis=1) if sel.any() else mag[:, np.argmin(np.abs(f - (a * b) ** 0.5))])
    level = 20 * np.log10(np.array(rows) + 1e-9)
    level = np.clip((level - level.max() + 75) / 75, 0, 1)[::-1]
    stops = np.array([[0, 0, 4], [60, 15, 112], [140, 41, 129], [222, 73, 104], [254, 159, 109], [252, 253, 191]], float)
    pos = level * (len(stops) - 1)
    i = np.minimum(pos.astype(int), len(stops) - 2)
    rgb = stops[i] + (stops[i + 1] - stops[i]) * (pos - i)[..., None]
    plot = Image.fromarray(rgb.astype("u1")).resize((w - left - 10, h - top - bottom), Image.BILINEAR)
    img = Image.new("RGB", (w, h), "white")
    img.paste(plot, (left, top))
    d, font = ImageDraw.Draw(img), ImageFont.load_default(13)
    d.text((left, 5), title, fill="black", font=font)
    ph, pw = plot.height, plot.width
    for hz in (30, 50, 100, 200, 500, 1000, 2000, 5000, 10000):
        y = top + ph * (1 - np.log(hz / 25) / np.log(16000 / 25))
        d.text((8, y - 8), f"{hz // 1000}k" if hz >= 1000 else str(hz), fill="black", font=font)
        d.line((left - 5, y, left, y), fill="black")
    marks = [(t, f"bar {b}") for t, b in bars if 0 <= t < seconds]
    if not marks:
        step = max(1, round(seconds / 12))
        marks = [(t, f"{t}s") for t in range(0, int(seconds) + 1, step)]
    last = -99
    for t, label in marks:
        x = left + pw * t / seconds
        d.line((x, top + ph, x, top + ph + 5), fill="black")
        if x - last > 52:
            if bars:
                d.line((x, top, x, top + ph), fill=(255, 255, 255))
            d.text((x + 2, top + ph + 8), label, fill="black", font=font)
            last = x
    img.save(path)


def analyze(wav, png=None, bars=(), title=""):
    x, sr = read_wav(wav)
    # Leading silence is the time before playback started.
    loud = np.where(np.abs(x).max(axis=1) > 1e-4)[0]
    seconds = len(x) / sr
    if not len(loud):
        return {"seconds": round(seconds, 1), "silent": True}
    cut = max(0, loud[0] - int(0.05 * sr))
    x = x[cut:loud[-1] + 1]
    bars = [[t - cut / sr, b] for t, b in bars]
    seconds = len(x) / sr
    mono = x.mean(axis=1)
    n, hop = 8192, max(512, len(x) // 1200)
    if len(mono) < n:
        mono = np.pad(mono, (0, n - len(mono)))
    win = np.hanning(n)
    f = np.fft.rfftfreq(n, 1 / sr)
    mag = np.array([np.abs(np.fft.rfft(mono[i:i + n] * win)) for i in range(0, len(mono) - n + 1, hop)]) / (n / 4)
    power = (mag ** 2).mean(axis=0)
    total = power.sum() + 1e-20
    out = {
        "seconds": round(seconds, 1), "peak_dbfs": db(np.abs(x).max()), "rms_dbfs": db(np.sqrt((x ** 2).mean())),
        "loudness_lufs": loudness(x, sr), "flat_topped_peaks": clipping(x), "hits_0_dbfs": at_ceiling(x),
        "bands_db_of_total": {name: round(float(10 * np.log10(power[(f >= a) & (f < b)].sum() / total + 1e-12)), 1)
                              for name, a, b in BANDS},
        "low_end_peaks": low_peaks(mono, sr), "key_guess": key_guess(mag, f),
        "stereo_correlation": round(float(np.corrcoef(x.T)[0, 1]), 2) if x.std(axis=0).min() > 0 else 1.0,
    }
    inside = [(t, b) for t, b in bars if t < seconds]
    if len(inside) > 1:
        rows = []
        for k, (t, b) in enumerate(inside):
            end = inside[k + 1][0] if k + 1 < len(inside) else seconds
            seg = mag[int(max(t, 0) * sr / hop):max(int(end * sr / hop), int(max(t, 0) * sr / hop) + 1)]
            if end - t < 0.1 or not len(seg):
                continue
            p = (seg ** 2).mean(axis=0)
            level = lambda a, c: round(float(10 * np.log10(p[(f >= a) & (f < c)].sum() + 1e-12)))
            rows.append({"bar": b, "low": level(20, 160), "mid": level(160, 2000), "high": level(2000, 16000)})
        out["per_bar_db"] = rows
    if png:
        picture(png, mag, f, seconds, inside, title)
        out["picture"] = png
    return out


if __name__ == "__main__":
    meta = json.loads(sys.argv[3]) if len(sys.argv) > 3 else {}
    print(json.dumps(analyze(sys.argv[1], sys.argv[2] or None, meta.get("bars", []), meta.get("title", ""))))
