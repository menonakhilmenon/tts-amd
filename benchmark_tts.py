#!/usr/bin/env python3
"""Benchmark MioTTS vs Qwen3-TTS for inference speed."""

import base64
import json
import statistics
import sys
import time
import wave
import io

import requests

MIOTTS_URL = "http://localhost:8001/v1/tts"

SENTENCES = [
    ("short", "Hello there."),
    ("medium", "The quick brown fox jumps over the lazy dog near the riverbank."),
    ("long", "Artificial intelligence has transformed the way we interact with technology, enabling machines to understand natural language, recognize images, and even generate creative content that was once thought to be uniquely human."),
]

NUM_RUNS = 3


def benchmark_miotts():
    print("=" * 70)
    print("MioTTS Benchmark (via HTTP API, preset: en_female)")
    print("=" * 70)
    results = {}

    for label, text in SENTENCES:
        times = []
        token_counts = []
        audio_durations = []

        for i in range(NUM_RUNS):
            payload = {
                "text": text,
                "reference": {"type": "preset", "preset_id": "en_female"},
                "output": {"format": "base64"},
            }
            start = time.perf_counter()
            resp = requests.post(MIOTTS_URL, json=payload, timeout=120)
            elapsed = time.perf_counter() - start
            resp.raise_for_status()
            data = resp.json()

            audio_bytes = base64.b64decode(data["audio"])
            with wave.open(io.BytesIO(audio_bytes)) as wf:
                frames = wf.getnframes()
                sr = wf.getframerate()
                duration = frames / sr

            times.append(elapsed)
            token_counts.append(data["token_count"])
            audio_durations.append(duration)

            print(
                f"  [{label}] run {i+1}/{NUM_RUNS}: "
                f"wall={elapsed:.3f}s, server={data['timings']['total_sec']:.3f}s "
                f"(llm={data['timings']['llm_sec']:.3f}s codec={data['timings']['codec_sec']:.3f}s), "
                f"tokens={data['token_count']}, audio={duration:.2f}s"
            )

        rtx = [d / t for t, d in zip(times, audio_durations)]
        results[label] = {
            "text_len": len(text),
            "wall_mean": statistics.mean(times),
            "wall_stdev": statistics.stdev(times) if len(times) > 1 else 0,
            "audio_mean": statistics.mean(audio_durations),
            "tokens_mean": statistics.mean(token_counts),
            "rtx_mean": statistics.mean(rtx),
        }

    print()
    print(f"{'Label':<8} {'Chars':>5} {'Wall(s)':>10} {'Audio(s)':>10} {'RTX':>8} {'Tokens':>7}")
    print("-" * 55)
    for label, r in results.items():
        print(
            f"{label:<8} {r['text_len']:>5} "
            f"{r['wall_mean']:>8.3f}s {r['audio_mean']:>8.2f}s "
            f"{r['rtx_mean']:>7.2f}x {r['tokens_mean']:>7.0f}"
        )
    print()
    return results


def benchmark_qwen():
    print("=" * 70)
    print("Qwen3-TTS Benchmark (direct Python API, CustomVoice: Serena)")
    print("=" * 70)

    import torch
    from qwen_tts import Qwen3TTSModel

    print("Loading Qwen3-TTS-12Hz-1.7B-CustomVoice model...")
    load_start = time.perf_counter()
    model = Qwen3TTSModel.from_pretrained(
        "Qwen/Qwen3-TTS-12Hz-1.7B-CustomVoice",
        device_map="cuda:0",
        dtype=torch.bfloat16,
    )
    load_time = time.perf_counter() - load_start
    print(f"Model loaded in {load_time:.1f}s")

    import soundfile as sf
    import tempfile
    import os

    results = {}

    for label, text in SENTENCES:
        times = []
        audio_durations = []

        for i in range(NUM_RUNS):
            start = time.perf_counter()
            wavs, sr = model.generate_custom_voice(
                text=text,
                language="English",
                speaker="Serena",
            )
            elapsed = time.perf_counter() - start

            duration = len(wavs[0]) / sr
            times.append(elapsed)
            audio_durations.append(duration)

            print(
                f"  [{label}] run {i+1}/{NUM_RUNS}: "
                f"wall={elapsed:.3f}s, audio={duration:.2f}s, sr={sr}"
            )

        rtx = [d / t for t, d in zip(times, audio_durations)]
        results[label] = {
            "text_len": len(text),
            "wall_mean": statistics.mean(times),
            "wall_stdev": statistics.stdev(times) if len(times) > 1 else 0,
            "audio_mean": statistics.mean(audio_durations),
            "rtx_mean": statistics.mean(rtx),
        }

    print()
    print(f"{'Label':<8} {'Chars':>5} {'Wall(s)':>10} {'Audio(s)':>10} {'RTX':>8}")
    print("-" * 50)
    for label, r in results.items():
        print(
            f"{label:<8} {r['text_len']:>5} "
            f"{r['wall_mean']:>8.3f}s {r['audio_mean']:>8.2f}s "
            f"{r['rtx_mean']:>7.2f}x"
        )
    print()
    return results


def main():
    print("TTS Speed Benchmark: MioTTS vs Qwen3-TTS")
    print(f"Sentences: {len(SENTENCES)}, Runs per sentence: {NUM_RUNS}")
    print(f"Texts: {[s[0] for s in SENTENCES]}")
    print()

    miotts_results = benchmark_miotts()
    qwen_results = benchmark_qwen()

    print("=" * 70)
    print("COMPARISON SUMMARY")
    print("=" * 70)
    print()
    print(f"{'Label':<8} {'MioTTS Wall':>14} {'Qwen3-TTS Wall':>16} {'Speedup':>10}")
    print("-" * 55)
    for label, _ in SENTENCES:
        m = miotts_results[label]["wall_mean"]
        q = qwen_results[label]["wall_mean"]
        ratio = m / q if q > 0 else 0
        faster = "Qwen" if ratio < 1 else "MioTTS"
        print(
            f"{label:<8} {m:>12.3f}s {q:>14.3f}s "
            f"{ratio:>7.2f}x ({faster})"
        )


if __name__ == "__main__":
    main()
