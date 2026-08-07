/* worklet-playback.js — ring buffer that plays streamed TTS PCM and can be
 * emptied instantly.
 *
 * Contract: docs/web-protocol.md §1, §3, §7
 *   server -> browser = PCM s16le, mono, 24000 Hz, binary WS frames of
 *   arbitrary length. The playback AudioContext is constructed at 24000 Hz —
 *   SNAC's native rate (orpheus/speak.py:33) — so there is *no* conversion
 *   anywhere on this path except int16 -> float32. No resampler, no
 *   AudioBuffer scheduling, no drift correction.
 *
 * Quantum arithmetic:
 *   A render quantum is 128 frames, so at 24000 Hz:
 *     process() runs 24000 / 128 = 187.5 times/sec (one call per 5.333 ms)
 *   That 5.333 ms is the *hard floor* on flush latency: a flush cannot take
 *   effect sooner than the next process() call. It is also the granularity
 *   of every number below.
 *
 *   The ~150 ms buffer target from the protocol is 0.150 * 24000 = 3600
 *   samples = 28.125 quanta of audio in flight. The server is what enforces
 *   the target (it paces sends at roughly realtime); this worklet only
 *   *reports* its fill so a mis-paced server is visible in the UI instead of
 *   being discovered as a sluggish barge-in.
 *
 * Why the ring is 2 seconds and not 150 ms:
 *   Capacity is a safety ceiling, not the operating point. SNAC generates
 *   faster than realtime and a WS burst (or a scheduler hiccup on this box,
 *   which has form) can deliver several hundred ms at once. Sizing the ring
 *   at the target would turn every burst into a dropped-sample glitch.
 *   Sizing it at seconds and letting the server pace keeps the *steady
 *   state* near 150 ms while surviving bursts. Overflow is counted and
 *   reported rather than silently swallowed, because a persistently full
 *   ring means the server is dumping whole utterances and barge-in has
 *   quietly stopped working (migration doc §5.5).
 *
 * Why flush is atomic without any locking:
 *   `port.onmessage` for an AudioWorkletProcessor is dispatched on the audio
 *   rendering thread, between process() calls — never concurrently with one.
 *   So the read cursor, write cursor and count are single-threaded state:
 *   clearing them is three plain assignments that no process() call can
 *   observe half-done. There is no torn read to defend against, hence no
 *   SharedArrayBuffer, no Atomics, and no need for cross-origin isolation.
 *   The flush lands on the very next process() call, i.e. within one render
 *   quantum, which is what docs §7 step 3 requires.
 */

const RING_SECONDS = 2;
const DECLICK = 32; // samples of ramp-to-zero (~1.3 ms @ 24 kHz)
const STATUS_EVERY = 16; // quanta between status posts (~85 ms)

class PlaybackProcessor extends AudioWorkletProcessor {
  constructor() {
    super();

    this.cap = Math.round(sampleRate * RING_SECONDS);
    this.ring = new Float32Array(this.cap);
    this.r = 0; // read cursor
    this.w = 0; // write cursor
    this.avail = 0; // samples readable; the single source of truth for fill

    // Last sample actually emitted. Kept so that any discontinuity — a
    // flush, an underrun, the end of an utterance — can be ramped to zero
    // instead of stepping to zero. A step from a mid-amplitude sample to
    // silence is a broadband click, and barge-in produces one every single
    // time the user interrupts, which would make interruption feel broken
    // even though it is working perfectly.
    this.last = 0;

    this.active = false; // true between first PCM and drain
    this.ended = false; // server said audio_end; drain means really finished

    // Latch so one dry spell counts as one underrun. Without it, an
    // utterance that ends without an `end` marker (a dropped socket, a
    // flush that raced the marker) would tick the counter 187 times a
    // second forever and the number would stop meaning anything.
    this.starved = false;

    this.underruns = 0;
    this.overflows = 0;
    this.sinceStatus = 0;

    this.port.onmessage = (e) => {
      const m = e.data;
      if (!m) return;

      switch (m.type) {
        case 'pcm':
          this.push(m.pcm);
          break;

        case 'flush':
          // Barge-in. Everything queued is speech the user has decided not
          // to hear; dropping it is the whole point. `last` is deliberately
          // NOT cleared so the next process() ramps the residual down.
          this.r = 0;
          this.w = 0;
          this.avail = 0;
          this.ended = false;
          this.active = false;
          this.starved = false;
          this.port.postMessage({ type: 'flushed' });
          break;

        case 'end':
          // The server finished streaming, but audio already handed to us is
          // still queued. "Speaking" ends when the ring drains, not here.
          this.ended = true;
          break;

        default:
          break;
      }
    };
  }

  /* int16 -> float32 into the ring.
   * Divisor is 32768, not 32767: it maps -32768 -> exactly -1.0 and
   * 32767 -> 0.99997. Dividing by 32767 would map -32768 to -1.00003, which
   * is outside the nominal range and gets clipped by the output stage — a
   * tiny distortion on exactly the loudest samples. The 1-LSB asymmetry at
   * the positive end is inaudible; out-of-range clipping is not.
   * Note this is the exact inverse of the capture worklet's *encode* only in
   * spirit, not in constant: encode must avoid wrapping +1.0, decode must
   * avoid exceeding -1.0. Different hazards, different constants.
   */
  push(pcm) {
    const n = pcm.length;
    const room = this.cap - this.avail;
    const m = n < room ? n : room;

    if (m < n) this.overflows += n - m;

    let w = this.w;
    for (let i = 0; i < m; i++) {
      this.ring[w] = pcm[i] / 32768;
      w++;
      if (w === this.cap) w = 0;
    }
    this.w = w;
    this.avail += m;
    this.active = true;
    this.starved = false;
  }

  process(_inputs, outputs) {
    const out = outputs[0][0];
    if (!out) return true;

    const n = out.length;
    let i = 0;

    const take = this.avail < n ? this.avail : n;
    let r = this.r;
    for (; i < take; i++) {
      const v = this.ring[r];
      r++;
      if (r === this.cap) r = 0;
      out[i] = v;
    }
    this.r = r;
    this.avail -= take;
    if (take > 0) this.last = out[take - 1];

    if (i < n) {
      // Short block: either we are idle, or we ran dry mid-utterance.
      // Distinguishing the two matters — an underrun while active means the
      // server is pacing too tightly for this machine, and the counter is
      // how that becomes visible instead of just "his voice sounds choppy".
      if (this.active && !this.ended && !this.starved) {
        this.underruns++;
        this.starved = true;
      }

      if (this.last !== 0) {
        const ramp = Math.min(n - i, DECLICK);
        for (let k = 1; k <= ramp; k++, i++) {
          out[i] = this.last * (1 - k / ramp);
        }
        this.last = 0;
      }
      for (; i < n; i++) out[i] = 0;

      if (this.ended && this.avail === 0) {
        // Genuinely finished: streamed to the end and played it all out.
        // Not gated on `active` because audio_end can legitimately arrive
        // for an utterance that produced no audio at all (empty reply, or a
        // flush that beat the end marker), and the UI still has to leave the
        // "speaking" state. Clearing `ended` makes this fire exactly once.
        this.active = false;
        this.ended = false;
        this.port.postMessage({ type: 'drained' });
      }
    }

    if (++this.sinceStatus >= STATUS_EVERY) {
      this.sinceStatus = 0;
      this.port.postMessage({
        type: 'status',
        ms: (this.avail / sampleRate) * 1000,
        active: this.active,
        underruns: this.underruns,
        overflows: this.overflows,
      });
    }

    return true;
  }
}

registerProcessor('ignis-playback', PlaybackProcessor);
