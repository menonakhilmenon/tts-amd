/* worklet-capture.js — mic float32 -> 512-sample int16 frames.
 *
 * Contract: docs/web-protocol.md §1
 *   browser -> server = PCM s16le, mono, 16000 Hz, 512 samples (1024 bytes)
 *   per binary WS frame. 512 is the segmenter's CHUNK (docs §4), so a frame
 *   maps 1:1 onto one silero VAD call server-side. Emitting anything else
 *   would force the server to re-buffer and would blur the speech-onset
 *   timestamp that barge-in depends on.
 *
 * Rate arithmetic (why the numbers below are what they are):
 *   The capture AudioContext is constructed at 16000 Hz, so the browser's
 *   own resampler has already taken the 48k device down to 16k with a real
 *   anti-alias filter — we never touch a resampler here (docs §5.3).
 *   A render quantum is 128 frames, fixed by the Web Audio spec, so:
 *     process() runs 16000 / 128   = 125 times/sec   (one call per 8 ms)
 *     512 samples                  = 4 quanta exactly (no partial frames,
 *                                    but the fill loop below does not rely
 *                                    on that — see the comment on `n`)
 *     one WS frame per             = 32 ms          -> 31.25 frames/sec
 *     wire rate                    = 31.25 * 1024   = 32000 B/s = 32 kB/s
 *   which is the 32 kB/s figure the migration doc quotes for loopback.
 *
 * This processor also computes the level for the UI meter. That is not
 * decoration: this box has a USB mic with a firmware wedge that makes it
 * stream *digital* silence (exact 0.0 samples) after an xHCI reset. Peak==0
 * over a sustained window is the definitive tell, and it is only cheap to
 * detect here, where we are already touching every sample.
 */

const FRAME = 512; // samples per emitted WS frame == segmenter CHUNK
const EXPECT_RATE = 16000;

class CaptureProcessor extends AudioWorkletProcessor {
  constructor() {
    super();

    // Fill buffer for the frame currently being assembled. `n` is the write
    // cursor; we drain the input quantum sample-by-sample rather than doing
    // block copies because a quantum is only guaranteed to be 128 frames
    // *today* — the spec reserves the right to make it variable, and a
    // cursor-based fill is correct for any quantum size, including one that
    // does not divide 512.
    this.buf = new Int16Array(FRAME);
    this.n = 0;

    // Level accumulators, reset once per emitted frame so the meter updates
    // at 31.25 Hz — fast enough to look live, slow enough that the main
    // thread is not spammed.
    this.peak = 0;
    this.sumSq = 0;

    // Monotonic frame counter. app.js uses it as its clock (heartbeat,
    // silence watchdog) because the audio thread is *not* subject to the
    // background-tab timer throttling that would stretch setInterval to a
    // minute or more (migration doc §5.10).
    this.seq = 0;

    this.warned = false;

    this.port.onmessage = (e) => {
      const m = e.data;
      if (!m) return;
      if (m.type === 'reset') {
        // Drop a half-assembled frame (e.g. after a PTT release) so the next
        // transmitted frame starts on a clean boundary instead of splicing
        // audio from before and after the gap.
        this.n = 0;
        this.peak = 0;
        this.sumSq = 0;
      }
    };
  }

  process(inputs) {
    const ch = inputs[0] && inputs[0][0];

    if (!ch) {
      // No connected input this quantum (track ended, device yanked, graph
      // mid-rewire). Return true — killing the processor here would mean
      // rebuilding the whole graph, and a rebuild re-prompts nothing but
      // does drop the meter. Staying alive lets recovery be a reconnect of
      // the source node only.
      return true;
    }

    for (let i = 0; i < ch.length; i++) {
      let s = ch[i];
      // Clamp before scaling. Without this, a sample above 1.0 (browsers do
      // not guarantee the [-1,1] range on the capture side) would wrap to a
      // large negative int16 and produce an audible tick in the STT input.
      if (s > 1) s = 1;
      else if (s < -1) s = -1;

      const a = s < 0 ? -s : s;
      if (a > this.peak) this.peak = a;
      this.sumSq += s * s;

      // float32 -> int16, asymmetric scale on purpose:
      //   s = -1.0 -> -1.0 * 0x8000 = -32768  (int16 min, exact)
      //   s = +1.0 -> +1.0 * 0x7FFF = +32767  (int16 max, exact)
      // Using 0x8000 for both signs would let +1.0 become +32768, which
      // wraps to -32768 on store — a full-scale polarity flip, i.e. the
      // loudest possible click, exactly when the user is loudest.
      // Math.round (not truncation) avoids a half-LSB bias toward zero,
      // and cannot push the value out of range because the products above
      // are already at the exact int16 endpoints.
      this.buf[this.n++] = Math.round(s < 0 ? s * 0x8000 : s * 0x7fff);

      if (this.n === FRAME) {
        // Hand the frame off and start a fresh one. This allocates 1 KiB
        // every 32 ms (~31 KiB/s) on the audio thread; that is well inside
        // the budget and buys us a zero-copy transfer, which matters more:
        // without the transfer the structured clone would copy the same
        // 1 KiB anyway *and* keep both alive until GC.
        const out = this.buf;
        this.buf = new Int16Array(FRAME);
        this.n = 0;

        const rms = Math.sqrt(this.sumSq / FRAME);
        const peak = this.peak;
        this.peak = 0;
        this.sumSq = 0;

        this.port.postMessage(
          { type: 'frame', pcm: out, peak, rms, seq: this.seq++ },
          [out.buffer]
        );
      }
    }

    if (!this.warned && sampleRate !== EXPECT_RATE) {
      // The context was requested at 16 kHz but the browser gave us
      // something else (some Linux/PipeWire combinations refuse the rate).
      // Everything downstream — segment durations, the VAD's notion of
      // 32 ms, whisper itself — silently misbehaves if this happens, so say
      // so loudly exactly once.
      this.warned = true;
      this.port.postMessage({ type: 'rate-mismatch', sampleRate });
    }

    return true;
  }
}

registerProcessor('ignis-capture', CaptureProcessor);
