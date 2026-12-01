"""Loopback test: SipMediaSession outbound audio (tone) -> plain aiortc peer.

Verifies the full outbound chain (PCM queue track -> opus -> SRTP -> decode):
the far end must hear the tone continuously, not silence or a sparse trickle.
Run from update/:  .test_venv/Scripts/python.exe tools/loopback_audio_test.py
"""
import asyncio
import sys
import time

import numpy as np
from aiortc import RTCPeerConnection, RTCSessionDescription

sys.path.insert(0, ".")
from telephony.sip.media import SipMediaSession

DURATION = 2.0


async def main():
    a = SipMediaSession()
    b = RTCPeerConnection()

    received = {"frames": 0, "loud": 0, "rms_sum": 0.0, "first": None, "last": None}
    done = asyncio.Event()

    @b.on("track")
    def on_track(track):
        if track.kind != "audio":
            return

        async def reader():
            while True:
                try:
                    frame = await track.recv()
                except Exception:
                    break
                arr = frame.to_ndarray()
                rms = float(np.sqrt(np.mean(arr.astype(np.float64) ** 2))) / 32768.0
                now = time.time()
                if received["first"] is None:
                    received["first"] = now
                received["last"] = now
                received["frames"] += 1
                received["rms_sum"] += rms
                if rms > 0.02:
                    received["loud"] += 1
                if received["frames"] >= int(DURATION * 50) + 60:
                    done.set()

        asyncio.ensure_future(reader())

    offer = await a.create_offer()
    await b.setRemoteDescription(RTCSessionDescription(sdp=offer, type="offer"))
    answer = await b.createAnswer()
    await b.setLocalDescription(answer)
    await a.accept_answer(b.localDescription.sdp)

    # 440 Hz tone, 2 seconds, float32 48k mono — same shape as TTS playback.
    t = np.arange(int(48000 * DURATION), dtype=np.float32) / 48000.0
    tone = (0.5 * np.sin(2 * np.pi * 440 * t)).astype(np.float32)
    a.push_pcm(tone.tobytes())

    await asyncio.wait_for(done.wait(), timeout=15)

    frames = received["frames"]
    loud = received["loud"]
    span = (received["last"] or 0) - (received["first"] or 0)
    rate = frames / span if span > 0 else 0
    print(f"frames received: {frames} ({rate:.1f}/s)")
    print(f"loud frames:     {loud}")
    print(f"mean RMS:        {received['rms_sum'] / max(frames, 1):.4f}")

    await a.close()
    await b.close()

    assert frames >= int(DURATION * 50), (
        f"too few frames: {frames} (expected ~{int(DURATION * 50)}+)"
    )
    assert loud >= int(DURATION * 50 * 0.9), (
        f"tone mostly missing: only {loud} loud frames of {frames}"
    )
    assert rate > 40, f"packet rate collapsed: {rate:.1f}/s (expected ~50/s)"
    print("PASS: outbound tone arrives continuously at full rate")


asyncio.run(main())
