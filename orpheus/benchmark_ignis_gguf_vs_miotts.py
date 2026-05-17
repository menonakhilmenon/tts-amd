#!/usr/bin/env python3
"""Benchmark: Ignis Orpheus GGUF (Ollama) vs MioTTS (Ollama).

Compares the fine-tuned Ignis voice running as a GGUF model through Ollama
against MioTTS running on the same Ollama instance.

Usage:
  ./scripts/dbox.sh run "unset HSA_OVERRIDE_GFX_VERSION && unset HIP_VISIBLE_DEVICES && \
      CUDA_VISIBLE_DEVICES=0 /var/mnt/hdd/tts-amd/MioTTS-Inference/.venv/bin/python \
      /var/mnt/hdd/tts-amd/orpheus/benchmark_ignis_gguf_vs_miotts.py"

Pass --skip-ignis or --skip-miotts to skip individual benchmarks.
Pass --phrases N to limit phrases (default: all 10).
Pass --retries N to retry failed generations (default: 2).
"""

import argparse
import base64
import gc
import json
import os
import re
import subprocess
import sys
import time
import wave

os.environ.pop("HSA_OVERRIDE_GFX_VERSION", None)
os.environ.pop("HIP_VISIBLE_DEVICES", None)
os.environ["CUDA_VISIBLE_DEVICES"] = "0"

import requests
import torch
from snac import SNAC

OLLAMA_URL = os.environ.get("OLLAMA_URL", "http://localhost:8000")
MIOTTS_URL = os.environ.get("MIOTTS_URL", "http://localhost:8001")
OUTPUT_DIR = "/var/mnt/hdd/tts-amd/orpheus/benchmark_output_ignis_gguf"
SAMPLE_RATE = 24000

IGNIS_GGUF_MODEL = "ignis-orpheus"
MIOTTS_MODEL = "hf.co/Aratako/MioTTS-GGUF:MioTTS-1.2B-BF16.gguf"

BENCHMARK_PHRASES = [
    "The quick brown fox jumps over the lazy dog.",
    "I propose an immediate diversion.",
    "That is indeed a fine strategy.",
    "Perhaps we should reconsider our approach.",
    "I didn't expect that outcome!",
    "What on earth is that?",
    "It's been a long day of travel.",
    "We should keep our voices down.",
    "I've just discovered a remarkable combination of flavors!",
    "Leave this to me.",
]

ORPHEUS_TOKEN_BASE = 128256
ORPHEUS_START_TOKENS = {ORPHEUS_TOKEN_BASE + 4, ORPHEUS_TOKEN_BASE + 5, ORPHEUS_TOKEN_BASE + 1}
ORPHEUS_END_TOKENS = {ORPHEUS_TOKEN_BASE + 2, ORPHEUS_TOKEN_BASE + 6, ORPHEUS_TOKEN_BASE + 3, 128009}
ORPHEUS_TOKEN_RE = re.compile(r"custom_token_(\d+)")
ORPHEUS_CUSTOM_TOKEN_OFFSET = 128266
CODEBOOK_SIZE = 4096
POS_OFFSETS = [ORPHEUS_CUSTOM_TOKEN_OFFSET + p * CODEBOOK_SIZE for p in range(7)]


def get_gpu_mem():
    if torch.cuda.is_available():
        alloc = torch.cuda.memory_allocated() / 1e9
        reserved = torch.cuda.memory_reserved() / 1e9
        total = torch.cuda.get_device_properties(0).total_memory / 1e9
        return {"allocated_gb": round(alloc, 2), "reserved_gb": round(reserved, 2), "total_gb": round(total, 2)}
    return {}


def save_wav(audio_np, path, sr=SAMPLE_RATE):
    audio_int16 = (audio_np * 32767).clip(-32768, 32767).astype("<i2")
    with wave.open(path, "wb") as wf:
        wf.setnchannels(1)
        wf.setsampwidth(2)
        wf.setframerate(sr)
        wf.writeframes(audio_int16.tobytes())
    return len(audio_int16) / sr


def snac_decode(snac_model, tokens):
    if len(tokens) % 7 != 0:
        tokens = tokens[: len(tokens) - (len(tokens) % 7)]
    if not tokens:
        return None, 0.0
    num_frames = len(tokens) // 7
    cb0, cb1, cb2 = [], [], []
    for i in range(num_frames):
        base = i * 7
        cb0.append(tokens[base + 0] - POS_OFFSETS[0])
        cb1.append(tokens[base + 1] - POS_OFFSETS[1])
        cb2.append(tokens[base + 2] - POS_OFFSETS[2])
        cb2.append(tokens[base + 3] - POS_OFFSETS[3])
        cb1.append(tokens[base + 4] - POS_OFFSETS[4])
        cb2.append(tokens[base + 5] - POS_OFFSETS[5])
        cb2.append(tokens[base + 6] - POS_OFFSETS[6])
    device = next(snac_model.parameters()).device
    codes = [
        torch.tensor([cb0], dtype=torch.long, device=device),
        torch.tensor([cb1], dtype=torch.long, device=device),
        torch.tensor([cb2], dtype=torch.long, device=device),
    ]
    with torch.no_grad():
        audio = snac_model.decode(codes)
    return audio.squeeze().cpu().numpy(), num_frames


def _ollama_generate(prompt, model_name):
    url = f"{OLLAMA_URL}/api/chat"
    payload = {
        "model": model_name,
        "messages": [{"role": "user", "content": prompt}],
        "stream": True,
    }
    tokens = []
    past_start = False
    with requests.post(url, json=payload, stream=True, timeout=300) as resp:
        resp.raise_for_status()
        for line in resp.iter_lines(decode_unicode=True):
            if not line:
                continue
            try:
                chunk = json.loads(line)
            except json.JSONDecodeError:
                continue
            content = ""
            if "message" in chunk and "content" in chunk["message"]:
                content = chunk["message"]["content"]
            elif chunk.get("done"):
                break
            for match in ORPHEUS_TOKEN_RE.finditer(content):
                token_id = int(match.group(1)) + ORPHEUS_TOKEN_BASE
                if token_id in ORPHEUS_START_TOKENS:
                    past_start = True
                    continue
                if not past_start:
                    continue
                if token_id in ORPHEUS_END_TOKENS:
                    return tokens
                tokens.append(token_id)
    return tokens


def _miotts_tts_call(text, preset_id):
    payload = {
        "text": text,
        "reference": {"type": "preset", "preset_id": preset_id},
        "output": {"format": "base64"},
    }
    try:
        resp = requests.post(f"{MIOTTS_URL}/v1/tts", json=payload, timeout=120)
        resp.raise_for_status()
        return resp.json()
    except Exception as e:
        print(f"  MioTTS API error: {e}")
        return None


def _start_miotts_server():
    env = os.environ.copy()
    env["MIOTTS_LLM_BASE_URL"] = f"{OLLAMA_URL}/v1"
    env["MIOTTS_LLM_MODEL"] = MIOTTS_MODEL
    env["MIOTTS_PRESETS_DIR"] = "/var/mnt/hdd/tts-amd/MioTTS-Inference/presets"
    env.pop("HSA_OVERRIDE_GFX_VERSION", None)
    env.pop("HIP_VISIBLE_DEVICES", None)

    venv_python = "/var/mnt/hdd/tts-amd/MioTTS-Inference/.venv/bin/python"
    server_script = "/var/mnt/hdd/tts-amd/MioTTS-Inference/run_server.py"

    proc = subprocess.Popen(
        [venv_python, server_script],
        env=env,
        stdout=subprocess.PIPE,
        stderr=subprocess.PIPE,
        cwd="/var/mnt/hdd/tts-amd/MioTTS-Inference",
    )

    print("Waiting for MioTTS server to be healthy...")
    for i in range(60):
        time.sleep(2)
        try:
            r = requests.get(f"{MIOTTS_URL}/health", timeout=2)
            if r.status_code == 200:
                print(f"MioTTS server ready after {(i+1)*2}s")
                return True
        except Exception:
            pass
        if proc.poll() is not None:
            print(f"MioTTS server exited with code {proc.returncode}")
            stderr = proc.stderr.read().decode() if proc.stderr else ""
            print(f"stderr: {stderr[:500]}")
            return False

    print("Timeout waiting for MioTTS server.")
    return False


# ── Ignis GGUF (Ollama) ─────────────────────────────────────────────────────

def benchmark_ignis_gguf(phrases, retries=2):
    print("\n" + "=" * 70)
    print("BENCHMARK: Ignis Orpheus (Ollama GGUF Q4_K_M)")
    print("=" * 70)

    results = []

    print("Loading SNAC...")
    t0 = time.time()
    snac_model = SNAC.from_pretrained("hubertsiuzdak/snac_24khz").to("cpu")
    snac_load = time.time() - t0
    mem = get_gpu_mem()
    print(f"SNAC loaded in {snac_load:.1f}s | VRAM: {mem['reserved_gb']:.1f} GB reserved")

    voice = "ignis"
    warmup_text = f"{voice}: Testing audio generation."
    print("Running warmup...")
    warmup_tokens = _ollama_generate(warmup_text, IGNIS_GGUF_MODEL)
    if not warmup_tokens:
        print("WARNING: Warmup produced no audio tokens, retrying...")
        warmup_tokens = _ollama_generate(warmup_text, IGNIS_GGUF_MODEL)
    print(f"Warmup done ({len(warmup_tokens)} tokens).\n")

    os.makedirs(os.path.join(OUTPUT_DIR, "ignis_gguf"), exist_ok=True)

    for idx, text in enumerate(phrases):
        prompt = f"{voice}: {text}"
        audio_tokens = []
        gen_time = 0.0

        for attempt in range(retries + 1):
            t_gen_start = time.time()
            audio_tokens = _ollama_generate(prompt, IGNIS_GGUF_MODEL)
            t_gen_end = time.time()
            gen_time = t_gen_end - t_gen_start

            if audio_tokens:
                break
            if attempt < retries:
                print(f"  [{idx+1}/{len(phrases)}] Empty output, retry {attempt+1}/{retries}...")

        t_decode_start = time.time()
        audio_np, frames = snac_decode(snac_model, audio_tokens)
        t_decode_end = time.time()
        decode_time = t_decode_end - t_decode_start if audio_np is not None else 0.0

        if audio_np is not None:
            duration = save_wav(audio_np, os.path.join(OUTPUT_DIR, "ignis_gguf", f"bench_{idx:02d}.wav"))
        else:
            duration = 0.0

        total_time = gen_time + decode_time
        rtf = total_time / duration if duration > 0 else 0.0
        failed = len(audio_tokens) == 0

        result = {
            "phrase_idx": idx,
            "text": text[:50],
            "gen_sec": round(gen_time, 3),
            "decode_sec": round(decode_time, 3),
            "total_sec": round(total_time, 3),
            "audio_duration_sec": round(duration, 3),
            "audio_tokens": len(audio_tokens),
            "rtf": round(rtf, 3),
            "retries": attempt if failed or attempt > 0 else 0,
        }
        if failed:
            result["error"] = True
        results.append(result)
        status = "FAILED" if failed else f"gen={gen_time:.2f}s decode={decode_time:.2f}s audio={duration:.2f}s rtf={rtf:.2f}x"
        retry_suffix = f" (retry {attempt})" if attempt > 0 and not failed else ""
        print(f"  [{idx+1}/{len(phrases)}] {status}{retry_suffix} | \"{text[:40]}...\"")

        torch.cuda.empty_cache()

    del snac_model
    gc.collect()
    torch.cuda.empty_cache()

    return {
        "system": "Ignis Orpheus (Ollama GGUF Q4_K_M)",
        "model": IGNIS_GGUF_MODEL,
        "voice": voice,
        "snac_load_sec": round(snac_load, 2),
        "vram_reserved_gb": mem["reserved_gb"],
        "results": results,
    }


# ── MioTTS (via API server) ─────────────────────────────────────────────────

def benchmark_miotts(phrases, retries=2):
    print("\n" + "=" * 70)
    print("BENCHMARK: MioTTS (Ollama GGUF + MioCodec)")
    print("=" * 70)

    health = None
    try:
        r = requests.get(f"{MIOTTS_URL}/health", timeout=2)
        health = r.status_code == 200
    except Exception:
        health = False

    if not health:
        print("MioTTS server not running. Starting it...")
        miotts_started = _start_miotts_server()
        if not miotts_started:
            print("ERROR: Could not start MioTTS server. Skipping.")
            return None
    else:
        print("MioTTS server already running.")

    presets_resp = requests.get(f"{MIOTTS_URL}/v1/presets", timeout=5)
    presets_resp.raise_for_status()
    presets = presets_resp.json().get("presets", [])
    print(f"Available presets: {presets}")
    preset_id = "en_female"
    if preset_id not in presets:
        preset_id = presets[0] if presets else None
    if not preset_id:
        print("ERROR: No presets available. Skipping MioTTS.")
        return None
    print(f"Using preset: {preset_id}")

    os.makedirs(os.path.join(OUTPUT_DIR, "miotts"), exist_ok=True)

    print("Running warmup...")
    _miotts_tts_call("Testing audio generation.", preset_id)
    print("Warmup done.\n")

    results = []
    for idx, text in enumerate(phrases):
        resp = None
        for attempt in range(retries + 1):
            t0 = time.time()
            resp = _miotts_tts_call(text, preset_id)
            t1 = time.time()
            wall_time = t1 - t0

            if resp is not None and resp.get("audio"):
                break
            if attempt < retries:
                print(f"  [{idx+1}/{len(phrases)}] Empty output, retry {attempt+1}/{retries}...")

        if resp is None:
            results.append({
                "phrase_idx": idx,
                "text": text[:50],
                "gen_sec": 0,
                "decode_sec": 0,
                "total_sec": round(wall_time, 3),
                "audio_duration_sec": 0,
                "audio_tokens": 0,
                "rtf": 0,
                "error": True,
            })
            print(f"  [{idx+1}/{len(phrases)}] FAILED | \"{text[:40]}...\"")
            continue

        timings = resp.get("timings", {})
        gen_sec = timings.get("llm_sec", 0) + timings.get("parse_sec", 0)
        decode_sec = timings.get("codec_sec", 0)
        total_sec = timings.get("total_sec", wall_time)
        token_count = resp.get("token_count", 0)

        audio_b64 = resp.get("audio", "")
        duration = 0.0
        if audio_b64:
            if "base64," in audio_b64:
                audio_b64 = audio_b64.split("base64,", 1)[1]
            audio_bytes = base64.b64decode(audio_b64)
            out_path = os.path.join(OUTPUT_DIR, "miotts", f"bench_{idx:02d}.wav")
            with open(out_path, "wb") as f:
                f.write(audio_bytes)
            with wave.open(out_path, "rb") as wf:
                duration = wf.getnframes() / wf.getframerate()

        rtf = total_sec / duration if duration > 0 else 0.0

        result = {
            "phrase_idx": idx,
            "text": text[:50],
            "gen_sec": round(gen_sec, 3),
            "decode_sec": round(decode_sec, 3),
            "total_sec": round(total_sec, 3),
            "audio_duration_sec": round(duration, 3),
            "audio_tokens": token_count,
            "rtf": round(rtf, 3),
        }
        results.append(result)
        print(f"  [{idx+1}/{len(phrases)}] gen={gen_sec:.2f}s decode={decode_sec:.2f}s audio={duration:.2f}s rtf={rtf:.2f}x | \"{text[:40]}...\"")

    return {
        "system": "MioTTS (Ollama GGUF BF16 + MioCodec)",
        "model": MIOTTS_MODEL,
        "preset": preset_id,
        "results": results,
    }


# ── Results Summary ──────────────────────────────────────────────────────────

def print_summary(all_results):
    print("\n\n")
    print("=" * 90)
    print("BENCHMARK SUMMARY: Ignis GGUF vs MioTTS")
    print("=" * 90)

    for bench in all_results:
        if bench is None:
            continue
        results = bench["results"]
        if not results:
            continue

        ok = [r for r in results if not r.get("error")]
        failed = [r for r in results if r.get("error")]

        gen_times = [r["gen_sec"] for r in ok]
        decode_times = [r["decode_sec"] for r in ok]
        total_times = [r["total_sec"] for r in ok]
        durations = [r["audio_duration_sec"] for r in ok if r.get("audio_duration_sec", 0) > 0]
        rtfs = [r["rtf"] for r in ok if r.get("rtf", 0) > 0]
        tokens = [r["audio_tokens"] for r in ok]

        def avg(lst):
            return sum(lst) / len(lst) if lst else 0

        bench["summary"] = {
            "phrases": len(results),
            "successes": len(ok),
            "failures": len(failed),
            "avg_gen_sec": round(avg(gen_times), 3),
            "avg_decode_sec": round(avg(decode_times), 3),
            "avg_total_sec": round(avg(total_times), 3),
            "avg_audio_duration_sec": round(avg(durations), 3),
            "avg_rtf": round(avg(rtfs), 3),
            "avg_tokens": round(avg(tokens), 1),
            "min_rtf": round(min(rtfs), 3) if rtfs else 0,
            "max_rtf": round(max(rtfs), 3) if rtfs else 0,
        }

    ignis = next((b for b in all_results if b and "Ignis" in b.get("system", "")), None)
    miotts = next((b for b in all_results if b and "MioTTS" in b.get("system", "")), None)

    def gs(bench, key):
        if bench is None or "summary" not in bench:
            return "N/A"
        v = bench["summary"][key]
        return f"{v:.3f}" if isinstance(v, float) else str(v)

    print()
    hdr = f"{'Metric':<35} {'Ignis GGUF':>20} {'MioTTS':>20}"
    print(hdr)
    print("-" * 80)

    rows = [
        ("Model", ignis and "ignis-orpheus (3B Q4_K_M)" or "N/A", miotts and "MioTTS 1.2B (BF16 GGUF)" or "N/A"),
        ("Phrases tested", gs(ignis, "phrases"), gs(miotts, "phrases")),
        ("Successes / Failures", f"{gs(ignis, 'successes')} / {gs(ignis, 'failures')}", f"{gs(miotts, 'successes')} / {gs(miotts, 'failures')}"),
        ("Avg LLM generation (s)", gs(ignis, "avg_gen_sec"), gs(miotts, "avg_gen_sec")),
        ("Avg audio decode (s)", gs(ignis, "avg_decode_sec"), gs(miotts, "avg_decode_sec")),
        ("Avg total time (s)", gs(ignis, "avg_total_sec"), gs(miotts, "avg_total_sec")),
        ("Avg audio duration (s)", gs(ignis, "avg_audio_duration_sec"), gs(miotts, "avg_audio_duration_sec")),
        ("Avg RTF (lower=better)", gs(ignis, "avg_rtf"), gs(miotts, "avg_rtf")),
        ("Min RTF", gs(ignis, "min_rtf"), gs(miotts, "min_rtf")),
        ("Max RTF", gs(ignis, "max_rtf"), gs(miotts, "max_rtf")),
        ("Avg audio tokens", gs(ignis, "avg_tokens"), gs(miotts, "avg_tokens")),
        ("Codec", "SNAC (24 kHz)", "MioCodec (44.1 kHz)"),
    ]

    for label, v1, v2 in rows:
        print(f"{label:<35} {str(v1):>20} {str(v2):>20}")

    print()

    if ignis and miotts and "summary" in ignis and "summary" in miotts:
        ignis_rtf = ignis["summary"]["avg_rtf"]
        miotts_rtf = miotts["summary"]["avg_rtf"]
        if ignis_rtf > 0 and miotts_rtf > 0:
            ratio = ignis_rtf / miotts_rtf
            faster = "MioTTS" if ratio > 1 else "Ignis GGUF"
            print(f"Speed ratio: Ignis GGUF / MioTTS = {ratio:.2f}x ({faster} is faster)")
            ignis_total = ignis["summary"]["avg_total_sec"]
            miotts_total = miotts["summary"]["avg_total_sec"]
            if ignis_total > 0 and miotts_total > 0:
                print(f"Avg latency: Ignis GGUF = {ignis_total:.2f}s, MioTTS = {miotts_total:.2f}s (delta = {abs(ignis_total - miotts_total):.2f}s)")

    print()
    print("RTF = Real-Time Factor (processing_time / audio_duration). < 1.0 = faster than real-time.")
    print(f"Output WAVs saved to: {OUTPUT_DIR}/")

    results_path = os.path.join(OUTPUT_DIR, "benchmark_results.json")
    os.makedirs(OUTPUT_DIR, exist_ok=True)
    with open(results_path, "w") as f:
        json.dump(all_results, f, indent=2, default=str)
    print(f"Full results: {results_path}")


# ── Per-phrase comparison table ──────────────────────────────────────────────

def print_per_phrase(all_results):
    print("\n")
    print("=" * 100)
    print("PER-PHRASE COMPARISON")
    print("=" * 100)

    ignis = next((b for b in all_results if b and "Ignis" in b.get("system", "")), None)
    miotts = next((b for b in all_results if b and "MioTTS" in b.get("system", "")), None)

    if not ignis or not miotts:
        print("Missing results for one or both systems.")
        return

    ignis_by_idx = {r["phrase_idx"]: r for r in ignis["results"]}
    miotts_by_idx = {r["phrase_idx"]: r for r in miotts["results"]}

    print()
    print(f"{'#':<3} {'Phrase':<42} {'Ignis total':>12} {'MioTTS total':>13} {'Ignis RTF':>10} {'MioTTS RTF':>11} {'Winner':>8}")
    print("-" * 100)

    for idx in range(len(BENCHMARK_PHRASES)):
        ir = ignis_by_idx.get(idx, {})
        mr = miotts_by_idx.get(idx, {})
        text = BENCHMARK_PHRASES[idx][:40]

        it = ir.get("total_sec", 0)
        mt = mr.get("total_sec", 0)
        irtf = ir.get("rtf", 0)
        mrtf = mr.get("rtf", 0)

        i_err = "FAIL" if ir.get("error") else ""
        m_err = "FAIL" if mr.get("error") else ""

        if i_err:
            winner = "MioTTS"
        elif m_err:
            winner = "Ignis"
        elif it < mt:
            winner = "Ignis"
        elif mt < it:
            winner = "MioTTS"
        else:
            winner = "Tie"

        it_str = f"{it:.2f}s {i_err}" if it else i_err or "0.00s"
        mt_str = f"{mt:.2f}s {m_err}" if mt else m_err or "0.00s"
        irtf_str = f"{irtf:.2f}x" if irtf else "-"
        mrtf_str = f"{mrtf:.2f}x" if mrtf else "-"

        print(f"{idx+1:<3} {text:<42} {it_str:>12} {mt_str:>13} {irtf_str:>10} {mrtf_str:>11} {winner:>8}")


# ── Main ─────────────────────────────────────────────────────────────────────

def main():
    parser = argparse.ArgumentParser(description="Benchmark Ignis GGUF vs MioTTS")
    parser.add_argument("--skip-ignis", action="store_true")
    parser.add_argument("--skip-miotts", action="store_true")
    parser.add_argument("--phrases", type=int, default=0, help="Limit phrases (0=all)")
    parser.add_argument("--retries", type=int, default=2, help="Retries for failed generations")
    args = parser.parse_args()

    phrases = BENCHMARK_PHRASES
    if args.phrases > 0:
        phrases = phrases[: args.phrases]

    print(f"GPU: {torch.cuda.get_device_name(0)}")
    print(f"VRAM: {torch.cuda.get_device_properties(0).total_memory / 1e9:.1f} GB")
    print(f"Phrases: {len(phrases)}")
    print(f"Retries per phrase: {args.retries}")
    print(f"Skip: ignis={args.skip_ignis} miotts={args.skip_miotts}")

    all_results = []

    if not args.skip_ignis:
        r = benchmark_ignis_gguf(phrases, retries=args.retries)
        all_results.append(r)

    if not args.skip_miotts:
        r = benchmark_miotts(phrases, retries=args.retries)
        all_results.append(r)

    print_summary(all_results)
    print_per_phrase(all_results)


if __name__ == "__main__":
    main()
