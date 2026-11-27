#!/usr/bin/env python3
"""VAD segmentation, extracted from `ignis-handsfree.py`'s `Listener`
(lines 396-498) so the web front-end can drive it with chunks pushed over
a WebSocket instead of pulling them from a `parecord` subprocess.

This module owns exactly the hysteresis/preroll/min-segment state machine.
It knows nothing about mics, sockets, AEC, or barge-in policy — the caller
(`scripts/ignis-web.py`) feeds it audio and reacts to the events it emits.
See docs/web-protocol.md section 4 for the interface contract this
implements, and section 7 for how `speech_start` drives barge-in.

The constants below are copied verbatim from ignis-handsfree.py — they are
production-tuned (see the comments on each) and must not drift between the
two call sites.
"""

import numpy as np

SR = 16000
CHUNK = 512                      # samples per VAD frame (32 ms)
VAD_WINDOW = 8                   # frames of context per VAD call (256 ms)
SPEECH_ON = 0.60                 # prob to open a segment
SPEECH_OFF = 0.35                # prob below which silence accumulates
MIN_SEG_S = 0.35
PREROLL_FRAMES = 16              # 512 ms kept from before speech onset


class Segmenter:
    """Silero-VAD hysteresis segmenter, driven by pushed chunks.

    Mirrors `Listener.capture_segment` exactly, minus the parts that only
    make sense for a pulled/blocking mic loop (armed_s idle timeout, the
    tts_active()/AEC barge-in decision, mic-death backoff). Those are
    server-side policy now — this class just turns a stream of int16
    chunks into speech_start/segment events.
    """

    def __init__(self, sil_ms: int = 1400, max_s: float = 25.0, vad=None):
        if vad is None:
            # Lazy import: only the web server (or a caller that didn't
            # already have a model) pays the load cost, and only once.
            from faster_whisper.vad import get_vad_model
            vad = get_vad_model()
        self.vad = vad
        self.sil_ms = sil_ms
        self.max_s = max_s
        # Same formula as capture_segment: frames of silence needed to
        # close a segment, at least 1 so sil_ms=0 can't spin forever.
        self._sil_needed = max(1, int(sil_ms / 1000 * SR / CHUNK))
        # The original capture_segment measured max_s against the wall clock,
        # which was equivalent there because parecord delivered in real time.
        # Here the chunks are pushed, so a test harness replaying a WAV at
        # full speed would never trip the cap. Counting frames is exact,
        # deterministic, and identical under live audio.
        self._max_frames = max(1, int(max_s * SR / CHUNK))

        self._window = np.zeros(CHUNK * VAD_WINDOW, dtype=np.float32)
        self._in_speech = False
        self._frames = []      # chunks captured since onset (this segment)
        self._pre = []         # rolling preroll buffer while not in speech
        self._sil_frames = 0

    @property
    def in_speech(self) -> bool:
        return self._in_speech

    def current(self):
        """The open segment so far (preroll included) as int16, or None
        outside speech. Read-only: the voice-checked barge-in peeks at the
        first second of an utterance without disturbing the state machine."""
        if not self._in_speech or not self._frames:
            return None
        return np.concatenate(self._frames)

    def reset(self) -> None:
        """Drop all buffered/rolling state (e.g. on a fresh WS session or
        after a barge-in flush) without reloading the VAD model."""
        self._window[:] = 0.0
        self._in_speech = False
        self._frames = []
        self._pre = []
        self._sil_frames = 0

    def _prob(self, chunk):
        f = chunk.astype(np.float32) / 32768.0
        self._window = np.concatenate([self._window[CHUNK:], f])
        return float(self.vad(self._window)[-1])

    def feed(self, chunk) -> list:
        """Advance the state machine by one CHUNK-sample int16 frame.

        Returns zero or more events, in order:
          {"event": "speech_start"}
          {"event": "segment", "samples": <int16 ndarray>, "duration": float}
        """
        events = []
        p = self._prob(chunk)

        if not self._in_speech:
            self._pre.append(chunk)
            if len(self._pre) > PREROLL_FRAMES:
                self._pre.pop(0)
            if p >= SPEECH_ON:
                # Onset: open the segment, seed it with the preroll we've
                # been rolling, and fire speech_start on THIS frame (not
                # when the segment eventually closes) — barge-in needs to
                # react immediately.
                self._in_speech = True
                self._frames = list(self._pre)
                self._sil_frames = 0
                events.append({"event": "speech_start"})
        else:
            self._frames.append(chunk)
            self._sil_frames = self._sil_frames + 1 if p < SPEECH_OFF else 0
            # Frames since onset, minus the preroll seeded at onset.
            elapsed_frames = len(self._frames) - PREROLL_FRAMES
            if (self._sil_frames >= self._sil_needed
                    or elapsed_frames >= self._max_frames):
                seg = np.concatenate(self._frames)
                if len(seg) / SR < MIN_SEG_S:
                    # Too short to be real speech (VAD blip). Keep the
                    # tail as fresh preroll instead of clearing it —
                    # clearing meant speech resuming within 512ms lost
                    # its lead-in (clipped first syllable on retry).
                    self._in_speech = False
                    self._pre = self._frames[-PREROLL_FRAMES:]
                    self._frames = []
                else:
                    events.append({
                        "event": "segment",
                        "samples": seg,
                        "duration": len(seg) / SR,
                    })
                    self._in_speech = False
                    self._frames = []
                    self._pre = []

        return events
