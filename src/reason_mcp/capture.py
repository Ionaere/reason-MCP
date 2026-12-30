"""Record the sound of one macOS application (ScreenCaptureKit, macOS 13+). Runs as its own process.

    python -m reason_mcp.capture OUT.wav [bundle id]

Prints READY once sound is being recorded, records until a line (or EOF) arrives on stdin or
MAX_SECONDS pass, writes a float WAV and prints one JSON line. No audio driver is needed and
the application's own output is not touched. Needs the Screen & System Audio Recording permission
of the app that started the MCP server.
"""

import json
import struct
import sys
import threading
import time

MAX_SECONDS = 900
RATE = 48000


def fail(text):
    print(json.dumps({"error": text}), flush=True)
    raise SystemExit(1)


def write_wav(path, data, rate):
    """data: float32 array (frames, channels)."""
    raw = data.astype("<f4").tobytes()
    ch = data.shape[1]
    with open(path, "wb") as f:
        f.write(b"RIFF" + struct.pack("<I", 36 + len(raw)) + b"WAVEfmt ")
        f.write(struct.pack("<IHHIIHH", 16, 3, ch, rate, rate * ch * 4, ch * 4, 32))
        f.write(b"data" + struct.pack("<I", len(raw)) + raw)


def main():
    out = sys.argv[1]
    bundle = sys.argv[2] if len(sys.argv) > 2 else "se.propellerheads.reason"

    import AppKit
    import CoreMedia as CM
    import numpy as np
    import objc
    import ScreenCaptureKit as SCK
    from Foundation import NSDate, NSObject, NSRunLoop

    # Opens the window server connection ScreenCaptureKit relies on; 2 = no Dock icon.
    AppKit.NSApplication.sharedApplication().setActivationPolicy_(2)
    loop = NSRunLoop.currentRunLoop()

    def spin(until, timeout):
        end = time.monotonic() + timeout
        while not until() and time.monotonic() < end:
            loop.runUntilDate_(NSDate.dateWithTimeIntervalSinceNow_(0.02))
        return until()

    got = {}

    def on_content(content, error):
        got["content"], got["error"] = content, error
        got["done"] = True

    SCK.SCShareableContent.getShareableContentExcludingDesktopWindows_onScreenWindowsOnly_completionHandler_(
        False, False, on_content)
    if not spin(lambda: got.get("done"), 10):
        fail("macOS did not answer the capture request (a permission dialog may be waiting on screen)")
    if got["content"] is None:
        fail(f"macOS refused: {got['error']}. Allow the app that runs this server in "
             "System Settings > Privacy & Security > Screen & System Audio Recording.")
    content = got["content"]
    apps = [a for a in content.applications() if a.bundleIdentifier() == bundle]
    if not apps:
        fail(f"{bundle} is not running")

    chunks, info = [], {}

    def handle(sample):
        n = CM.CMSampleBufferGetNumSamples(sample)
        block = CM.CMSampleBufferGetDataBuffer(sample)
        if not n or block is None:
            return
        size = CM.CMBlockBufferGetDataLength(block)
        status, data = CM.CMBlockBufferCopyDataBytes(block, 0, size, None)
        if status:
            info["copy_status"] = status
            return
        if "t0" not in info:
            info["t0"] = time.monotonic() - n / RATE
        chunks.append((n, bytes(data)))

    class Output(NSObject):
        def stream_didOutputSampleBuffer_ofType_(self, stream, sample, kind):
            if kind == 1:  # audio
                try:
                    handle(sample)
                except Exception as e:  # an exception must not cross into the framework
                    info["callback_error"] = repr(e)

        def stream_didStopWithError_(self, stream, error):
            info["stopped"] = str(error)

    config = SCK.SCStreamConfiguration.alloc().init()
    config.setCapturesAudio_(True)
    config.setSampleRate_(RATE)
    config.setChannelCount_(2)
    config.setWidth_(16)
    config.setHeight_(16)
    content_filter = SCK.SCContentFilter.alloc().initWithDisplay_includingApplications_exceptingWindows_(
        content.displays()[0], apps, [])
    output = Output.alloc().init()
    stream = SCK.SCStream.alloc().initWithFilter_configuration_delegate_(content_filter, config, output)
    ok, error = stream.addStreamOutput_type_sampleHandlerQueue_error_(output, 1, None, None)
    if not ok:
        fail(f"cannot attach to the sound: {error}")
    started = {}

    def on_start(error):
        started["error"], started["done"] = error, True

    stream.startCaptureWithCompletionHandler_(on_start)
    if not spin(lambda: started.get("done"), 10) or started["error"] is not None:
        fail(f"recording did not start: {started.get('error')}")
    spin(lambda: chunks, 3)
    print("READY", flush=True)

    stop = threading.Event()
    threading.Thread(target=lambda: (sys.stdin.readline(), stop.set()), daemon=True).start()
    spin(lambda: stop.is_set() or "stopped" in info, MAX_SECONDS)

    stopped = {}
    stream.stopCaptureWithCompletionHandler_(lambda error: stopped.update(done=True))
    spin(lambda: stopped.get("done"), 5)
    if not chunks:
        fail(f"no sound data arrived {info}")
    parts = []
    for n, raw in chunks:
        a = np.frombuffer(raw, dtype="<f4")
        ch = max(1, len(a) // n)
        a = a[: n * ch].reshape(ch, n).T  # ScreenCaptureKit delivers one channel after the other
        parts.append(a if ch == 2 else np.repeat(a[:, :1], 2, axis=1))
    data = np.concatenate(parts)
    write_wav(out, data, RATE)
    print(json.dumps({"file": out, "seconds": round(len(data) / RATE, 2), "t0": info["t0"],
                      **{k: v for k, v in info.items() if k != "t0"}}), flush=True)


if __name__ == "__main__":
    main()
