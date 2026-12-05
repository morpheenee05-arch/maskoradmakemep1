"""
SipAudioManager — drop-in replacement for audio.audio_io.AudioManager
used when the call leg is our SIP/WebRTC stack instead of OS audio devices.

Same public surface the ScriptedCallHandler touches:
    initialize / get_output_rate / prepare_streams / start / stop
    set_audio_callback / set_recorder / clear_recorder
    register_sound / play_sound_by_key / play_raw / play_tts / flush_output

Instead of capture/playback subprocesses it talks to the active
telephony.sip.media.SipMediaSession of the owning SipPhoneClient:
  remote opus  → 48k float32 → resample to 24k → int16 → callback + recorder
  play_raw     → 48k float32 → SipMediaSession.push_pcm (opus → SRTP)

The handler works at 24kHz on capture (Deepgram rate) and at the device
output rate on playback; we fix the output rate at 48kHz (native opus).
"""
from __future__ import annotations

import threading
from typing import Callable, Optional

import numpy as np
from loguru import logger

from audio.engine import resample

CAPTURE_RATE = 24000       # what the handler/STT/DTMF expects
OUTPUT_RATE = 48000        # native WebRTC rate


class SipAudioManager:
    def __init__(self, client=None):
        self._client = client            # SipPhoneClient; binds per call
        self._session = None             # active SipMediaSession
        self._send_callback: Optional[Callable[[bytes], None]] = None
        self._recorder = None
        self._output_rate = OUTPUT_RATE
        self._initialized = False
        self._running = False
        self._sounds: dict[str, bytes] = {}
        self._dtmf_callback: Optional[Callable[[str], None]] = None
        self._id_lock = threading.Lock()
        self._playback_id = 0
        self._logged_first_audio = False
        self._logged_voice = False
        self._audio_chunks = 0
        self._audio_max_rms = 0.0

    # ── session binding (per call) ──

    def bind_session(self, session):
        """Attach the active call's media session."""
        self.detach_session()
        self._session = session
        # Audio chunks are processed right on this call's media thread —
        # forwarding every 20ms chunk to the main loop saturated it under
        # load (see SipMediaSession.audio_direct). The handler's capture
        # path is thread-safe: STT queue is a queue.Queue, DTMF feeding is
        # per-session, _set_result hops loops with call_soon_threadsafe,
        # and the recorder serializes with its own lock.
        session.audio_direct = True
        session.on_audio = self._on_remote_audio
        try:
            session.on_dtmf = self._on_dtmf_event
        except Exception:
            pass
        try:
            session.set_on_frame_sent(self._on_frame_sent)
        except Exception:
            pass

    def detach_session(self):
        if self._session is not None:
            try:
                self._session.on_audio = None
                self._session.on_dtmf = None
                self._session.set_on_frame_sent(None)
            except Exception:
                pass
        self._session = None

    def set_dtmf_callback(self, callback: Optional[Callable[[str], None]]):
        """RFC 4733 out-of-band DTMF → handler (bypasses the audio path)."""
        self._dtmf_callback = callback

    def _on_dtmf_event(self, key: str):
        cb = self._dtmf_callback
        if cb is not None:
            try:
                cb(key)
            except Exception:
                pass

    # ── remote audio (from SIP media) ──

    def _on_remote_audio(self, pcm48: bytes):
        """float32 48k mono from the SIP stack → int16 24k for the handler."""
        if not self._running:
            return
        arr = np.frombuffer(pcm48, dtype=np.float32)
        dg = resample(arr, OUTPUT_RATE, CAPTURE_RATE)
        # Handler (STT linear16 / DTMF) and CallRecorder both expect int16.
        data = (np.clip(dg, -1.0, 1.0) * 32767.0).astype(np.int16).tobytes()
        rms = float(np.sqrt(np.mean(dg * dg))) if dg.size else 0.0
        self._audio_chunks += 1
        if rms > self._audio_max_rms:
            self._audio_max_rms = rms
        if not self._logged_first_audio:
            self._logged_first_audio = True
            logger.info(f"sip bridge: first remote audio → handler (rms={rms:.4f})")
        if rms > 0.005 and not self._logged_voice:
            self._logged_voice = True
            logger.info(
                f"sip bridge: far end AUDIBLE (rms={rms:.4f}) — remote voice reaching handler")
        if self._audio_chunks % 100 == 0:
            logger.info(
                f"sip bridge: remote audio chunks={self._audio_chunks} "
                f"max_rms={self._audio_max_rms:.4f}")
        if self._recorder is not None:
            try:
                self._recorder.append_remote(data)
            except Exception:
                pass
        cb = self._send_callback
        if cb is not None:
            try:
                cb(data)
            except Exception:
                pass

    def _on_frame_sent(self, pcm48: bytes):
        """float32 48k mono frame at the moment it goes on the wire → recorder.

        Recording per transmitted frame (instead of the whole clip up front)
        keeps the right channel at the call's real length when playback is
        interrupted (voicemail / hangup / flush).
        """
        rec = self._recorder
        if rec is None:
            return
        try:
            rec.append_playback_float32(pcm48, OUTPUT_RATE)
        except Exception:
            pass

    # ── AudioManager-compatible API ──

    async def initialize(self) -> bool:
        self._initialized = True
        return True

    def get_output_rate(self) -> int:
        return self._output_rate

    def prepare_streams(self) -> bool:
        return True

    def set_audio_callback(self, callback: Callable[[bytes], None]):
        self._send_callback = callback

    def start(self):
        self._running = True
        self._logged_first_audio = False
        self._logged_voice = False
        self._audio_chunks = 0
        self._audio_max_rms = 0.0

    def set_recorder(self, recorder) -> None:
        self._recorder = recorder
        try:
            recorder.set_output_rate(self._output_rate)
        except Exception:
            pass

    def clear_recorder(self, retain: bool = False):
        rec = self._recorder
        self._recorder = None
        if rec is None:
            return None
        try:
            paths = rec.finalize()
        except Exception:
            return None
        if not retain and paths:
            try:
                from audio.call_recorder import CallRecorder
                CallRecorder.delete_paths(paths)
            except Exception:
                pass
            return None
        return paths

    # ── playback ──

    def register_sound(self, key: str, audio_bytes: bytes):
        self._sounds[key] = audio_bytes

    def play_sound_by_key(self, key: str):
        audio = self._sounds.get(key)
        if not audio:
            logger.error(f"Sound clip not found: {key}")
            return
        self.play_raw(audio)

    def play_raw(self, raw_bytes: bytes):
        """float32 at output rate (48k) → opus → SRTP (via media session)."""
        with self._id_lock:
            self._playback_id += 1
            current_id = self._playback_id
        audio = np.frombuffer(raw_bytes, dtype=np.float32)
        audio = np.clip(audio, -1.0, 1.0)
        # NOTE: no recorder tap here — recording happens per transmitted
        # frame in _on_frame_sent, so interrupted clips don't inflate the wav.
        session = self._session
        if session is None:
            return
        CHUNK = 960 * 4  # 20 ms frames
        data = audio.tobytes()
        for off in range(0, len(data), CHUNK):
            with self._id_lock:
                if current_id != self._playback_id:
                    break
            session.push_pcm(data[off:off + CHUNK])

    def flush_output(self):
        with self._id_lock:
            self._playback_id += 1
        session = self._session
        if session is not None:
            try:
                session.flush_playback()
            except Exception:
                pass

    def play_tts(self, audio_bytes: bytes):
        """INT16 24kHz TTS → float32 48k playback."""
        audio = np.frombuffer(audio_bytes, dtype=np.int16).astype(np.float32) / 32768.0
        audio = resample(audio, CAPTURE_RATE, self._output_rate)
        audio = np.clip(audio, -1.0, 1.0)
        self.play_raw(audio.tobytes())

    def stop(self):
        if self._running and self._audio_chunks:
            logger.info(
                f"sip bridge: call audio summary chunks={self._audio_chunks} "
                f"max_rms={self._audio_max_rms:.4f} voice_heard={self._logged_voice}")
        self._running = False
        self.detach_session()
