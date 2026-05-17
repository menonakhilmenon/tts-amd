#!/usr/bin/env python3
"""Benchmark: Ignis TTS vs Stock Orpheus (Ollama) vs MioTTS (Ollama).

Runs inside the tts-amd distrobox using orpheus/train_venv.

Usage:
  ./scripts/dbox.sh run "unset HSA_OVERRIDE_GFX_VERSION && unset HIP_VISIBLE_DEVICES && \
      CUDA_VISIBLE_DEVICES=0 /var/mnt/hdd/tts-amd/orpheus/train_venv/bin/python \
      /var/mnt/hdd/tts-amd/orpheus/benchmark_tts.py"

Pass --skip-ignis, --skip-orpheus, or --skip-miotts to skip individual benchmarks.
Pass --phrases N to limit phrases (default: all).
"""

import argparse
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
IGNIS_MODEL_PATH = "/var/mnt/hdd/tts-amd/orpheus/ignis_model_merged_v2"
OUTPUT_DIR = "/var/mnt/hdd/tts-amd/orpheus/benchmark_output"
SAMPLE_RATE = 24000

ORPHEUS_MODEL = "hf.co/isaiahbjork/orpheus-3b-0.1-ft-Q4_K_M-GGUF:Q4_K_M"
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

IGNIS_TOKENIZER_LENGTH = 128256
IGNIS_START_OF_SPEECH = 128257
IGNIS_END_OF_SPEECH = 128258
IGNIS_START_OF_HUMAN = 128259
IGNIS_END_OF_HUMAN = 128260
IGNIS_START_OF_AI = 128261
IGNIS_END_OF_TEXT = 128009
IGNIS_CUSTOM_TOKEN_OFFSET = IGNIS_TOKENIZER_LENGTH + 10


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
    codes = [
        torch.tensor([cb0], dtype=torch.long, device="cuda"),
        torch.tensor([cb1], dtype=torch.long, device="cuda"),
        torch.tensor([cb2], dtype=torch.long, device="cuda"),
    ]
    with torch.no_grad():
        audio = snac_model.decode(codes)
    return audio.squeeze().cpu().numpy(), num_frames


# ── Ignis TTS (Direct PyTorch) ──────────────────────────────────────────────

def benchmark_ignis(phrases):
    print("\n" + "=" * 70)
    print("BENCHMARK: Ignis TTS (Direct PyTorch, bf16)")
    print("=" * 70)

    from transformers import AutoModelForCausalLM, AutoTokenizer

    results = []

    print("\nLoading tokenizer...")
    tokenizer = AutoTokenizer.from_pretrained(IGNIS_MODEL_PATH)
    tokenizer.pad_token = tokenizer.eos_token

    print("Loading Ignis model...")
    t0 = time.time()
    model = AutoModelForCausalLM.from_pretrained(
        IGNIS_MODEL_PATH, torch_dtype=torch.bfloat16, device_map="cuda:0"
    )
    model.eval()
    load_time = time.time() - t0
    mem_after_load = get_gpu_mem()
    print(f"Model loaded in {load_time:.1f}s | VRAM: {mem_after_load['reserved_gb']:.1f} GB reserved")

    print("Loading SNAC...")
    t0 = time.time()
    snac_model = SNAC.from_pretrained("hubertsiuzdak/snac_24khz").to("cuda")
    snac_load = time.time() - t0
    mem_after_snac = get_gpu_mem()
    print(f"SNAC loaded in {snac_load:.1f}s | VRAM: {mem_after_snac['reserved_gb']:.1f} GB reserved")

    os.makedirs(os.path.join(OUTPUT_DIR, "ignis"), exist_ok=True)

    warmup_text = "ignis: Testing."
    warmup_ids = tokenizer.encode(warmup_text, add_special_tokens=True)
    warmup_input = torch.tensor(
        [[IGNIS_START_OF_HUMAN] + warmup_ids + [IGNIS_END_OF_TEXT, IGNIS_END_OF_HUMAN, IGNIS_START_OF_AI, IGNIS_START_OF_SPEECH]],
        dtype=torch.long, device="cuda"
    )
    with torch.no_grad():
        model.generate(warmup_input, max_new_tokens=512, temperature=0.6, top_p=0.9, do_sample=True, repetition_penalty=1.1, eos_token_id=[IGNIS_END_OF_TEXT, IGNIS_END_OF_SPEECH])
    torch.cuda.empty_cache()
    print("Warmup done.\n")

    for idx, text in enumerate(phrases):
        prompt = f"ignis: {text}"
        prompt_tokens = tokenizer.encode(prompt, add_special_tokens=True)
        input_ids = torch.tensor(
            [[IGNIS_START_OF_HUMAN] + prompt_tokens + [IGNIS_END_OF_TEXT, IGNIS_END_OF_HUMAN, IGNIS_START_OF_AI, IGNIS_START_OF_SPEECH]],
            dtype=torch.long, device="cuda"
        )
        input_length = input_ids.shape[1]

        t_gen_start = time.time()
        with torch.no_grad():
            output_ids = model.generate(
                input_ids,
                max_new_tokens=2048,
                temperature=0.6,
                top_p=0.9,
                do_sample=True,
                repetition_penalty=1.1,
                eos_token_id=[IGNIS_END_OF_TEXT, IGNIS_END_OF_SPEECH],
            )
        t_gen_end = time.time()
        gen_time = t_gen_end - t_gen_start

        generated = output_ids[0, input_length:].tolist()
        min_audio = IGNIS_CUSTOM_TOKEN_OFFSET
        max_audio = IGNIS_CUSTOM_TOKEN_OFFSET + 7 * CODEBOOK_SIZE
        audio_tokens = [t for t in generated if min_audio <= t < max_audio]

        t_decode_start = time.time()
        audio_np, frames = snac_decode(snac_model, audio_tokens)
        t_decode_end = time.time()
        decode_time = t_decode_end - t_decode_start if audio_np is not None else 0.0

        if audio_np is not None:
            duration = save_wav(audio_np, os.path.join(OUTPUT_DIR, "ignis", f"bench_{idx:02d}.wav"))
        else:
            duration = 0.0

        total_time = gen_time + decode_time
        rtf = total_time / duration if duration > 0 else 0.0

        result = {
            "phrase_idx": idx,
            "text": text[:50],
            "gen_sec": round(gen_time, 3),
            "decode_sec": round(decode_time, 3),
            "total_sec": round(total_time, 3),
            "audio_duration_sec": round(duration, 3),
            "audio_tokens": len(audio_tokens),
            "rtf": round(rtf, 3),
        }
        results.append(result)
        print(f"  [{idx+1}/{len(phrases)}] gen={gen_time:.2f}s decode={decode_time:.2f}s audio={duration:.2f}s rtf={rtf:.2f}x | \"{text[:40]}...\"")

        torch.cuda.empty_cache()

    del model, tokenizer, snac_model
    gc.collect()
    torch.cuda.empty_cache()

    return {
        "system": "Ignis TTS (Direct PyTorch bf16)",
        "model": "ignis_model_merged_v2 (3B params, bf16)",
        "load_time_sec": round(load_time, 2),
        "snac_load_sec": round(snac_load, 2),
        "vram_reserved_gb": mem_after_snac["reserved_gb"],
        "results": results,
    }


# ── Stock Orpheus (Ollama GGUF) ─────────────────────────────────────────────

def benchmark_orpheus_ollama(phrases):
    print("\n" + "=" * 70)
    print("BENCHMARK: Stock Orpheus (Ollama GGUF Q4_K_M)")
    print("=" * 70)

    results = []

    print("Loading SNAC...")
    t0 = time.time()
    snac_model = SNAC.from_pretrained("hubertsiuzdak/snac_24khz").to("cuda")
    snac_load = time.time() - t0
    mem = get_gpu_mem()
    print(f"SNAC loaded in {snac_load:.1f}s | VRAM: {mem['reserved_gb']:.1f} GB reserved")

    voice = "tara"
    prompt_text = f"{voice}: Testing audio generation."
    _ollama_generate(prompt_text, ORPHEUS_MODEL)
    print("Warmup done.\n")

    os.makedirs(os.path.join(OUTPUT_DIR, "orpheus"), exist_ok=True)

    for idx, text in enumerate(phrases):
        prompt = f"{voice}: {text}"
        t_gen_start = time.time()
        audio_tokens = _ollama_generate(prompt, ORPHEUS_MODEL)
        t_gen_end = time.time()
        gen_time = t_gen_end - t_gen_start

        t_decode_start = time.time()
        audio_np, frames = snac_decode(snac_model, audio_tokens)
        t_decode_end = time.time()
        decode_time = t_decode_end - t_decode_start if audio_np is not None else 0.0

        if audio_np is not None:
            duration = save_wav(audio_np, os.path.join(OUTPUT_DIR, "orpheus", f"bench_{idx:02d}.wav"))
        else:
            duration = 0.0

        total_time = gen_time + decode_time
        rtf = total_time / duration if duration > 0 else 0.0

        result = {
            "phrase_idx": idx,
            "text": text[:50],
            "gen_sec": round(gen_time, 3),
            "decode_sec": round(decode_time, 3),
            "total_sec": round(total_time, 3),
            "audio_duration_sec": round(duration, 3),
            "audio_tokens": len(audio_tokens),
            "rtf": round(rtf, 3),
        }
        results.append(result)
        print(f"  [{idx+1}/{len(phrases)}] gen={gen_time:.2f}s decode={decode_time:.2f}s audio={duration:.2f}s rtf={rtf:.2f}x | \"{text[:40]}...\"")

        torch.cuda.empty_cache()

    del snac_model
    gc.collect()
    torch.cuda.empty_cache()

    return {
        "system": "Stock Orpheus (Ollama GGUF Q4_K_M)",
        "model": ORPHEUS_MODEL,
        "snac_load_sec": round(snac_load, 2),
        "vram_reserved_gb": mem["reserved_gb"],
        "results": results,
    }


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


# ── MioTTS (via API server) ─────────────────────────────────────────────────

def benchmark_miotts(phrases):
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
        t0 = time.time()
        resp = _miotts_tts_call(text, preset_id)
        t1 = time.time()
        wall_time = t1 - t0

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
        sample_rate = resp.get("sample_rate", 44100)

        audio_b64 = resp.get("audio", "")
        audio_bytes = None
        if audio_b64:
            if "base64," in audio_b64:
                audio_b64 = audio_b64.split("base64,", 1)[1]
            import base64
            audio_bytes = base64.b64decode(audio_b64)

        duration = 0.0
        if audio_bytes:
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


# ── Results Summary ──────────────────────────────────────────────────────────

def print_summary(all_results):
    print("\n\n")
    print("=" * 90)
    print("BENCHMARK SUMMARY")
    print("=" * 90)

    for bench in all_results:
        if bench is None:
            continue
        results = bench["results"]
        if not results:
            continue

        gen_times = [r["gen_sec"] for r in results if not r.get("error")]
        decode_times = [r["decode_sec"] for r in results if not r.get("error")]
        total_times = [r["total_sec"] for r in results if not r.get("error")]
        durations = [r["audio_duration_sec"] for r in results if r.get("audio_duration_sec", 0) > 0]
        rtfs = [r["rtf"] for r in results if r.get("rtf", 0) > 0]
        tokens = [r["audio_tokens"] for r in results if not r.get("error")]

        avg_gen = sum(gen_times) / len(gen_times) if gen_times else 0
        avg_decode = sum(decode_times) / len(decode_times) if decode_times else 0
        avg_total = sum(total_times) / len(total_times) if total_times else 0
        avg_duration = sum(durations) / len(durations) if durations else 0
        avg_rtf = sum(rtfs) / len(rtfs) if rtfs else 0
        avg_tokens = sum(tokens) / len(tokens) if tokens else 0

        bench["summary"] = {
            "phrases": len(results),
            "avg_gen_sec": round(avg_gen, 3),
            "avg_decode_sec": round(avg_decode, 3),
            "avg_total_sec": round(avg_total, 3),
            "avg_audio_duration_sec": round(avg_duration, 3),
            "avg_rtf": round(avg_rtf, 3),
            "avg_tokens": round(avg_tokens, 1),
        }

    print()
    hdr = f"{'Metric':<30} {'Ignis (PyTorch)':>18} {'Orpheus (Ollama)':>18} {'MioTTS (Ollama)':>18}"
    print(hdr)
    print("-" * 90)

    def get_summary(bench, key):
        if bench is None or "summary" not in bench:
            return "N/A"
        return f"{bench['summary'][key]:.3f}"

    ignis = next((b for b in all_results if b and "Ignis" in b.get("system", "")), None)
    orpheus = next((b for b in all_results if b and "Stock Orpheus" in b.get("system", "")), None)
    miotts = next((b for b in all_results if b and "MioTTS" in b.get("system", "")), None)

    rows = [
        ("Model", ignis and "3B bf16" or "N/A", orpheus and "3B Q4_K_M GGUF" or "N/A", miotts and "1.2B BF16 GGUF" or "N/A"),
        ("Phrases tested", get_summary(ignis, "phrases"), get_summary(orpheus, "phrases"), get_summary(miotts, "phrases")),
        ("Avg generation (s)", get_summary(ignis, "avg_gen_sec"), get_summary(orpheus, "avg_gen_sec"), get_summary(miotts, "avg_gen_sec")),
        ("Avg audio decode (s)", get_summary(ignis, "avg_decode_sec"), get_summary(orpheus, "avg_decode_sec"), get_summary(miotts, "avg_decode_sec")),
        ("Avg total time (s)", get_summary(ignis, "avg_total_sec"), get_summary(orpheus, "avg_total_sec"), get_summary(miotts, "avg_total_sec")),
        ("Avg audio duration (s)", get_summary(ignis, "avg_audio_duration_sec"), get_summary(orpheus, "avg_audio_duration_sec"), get_summary(miotts, "avg_audio_duration_sec")),
        ("Avg RTF (lower=better)", get_summary(ignis, "avg_rtf"), get_summary(orpheus, "avg_rtf"), get_summary(miotts, "avg_rtf")),
        ("Avg audio tokens", get_summary(ignis, "avg_tokens"), get_summary(orpheus, "avg_tokens"), get_summary(miotts, "avg_tokens")),
        ("Load time (s)", ignis and str(ignis.get("load_time_sec", "N/A")) or "N/A", "0 (Ollama pre-loaded)", "N/A (server)"),
        ("VRAM reserved (GB)", ignis and str(ignis.get("vram_reserved_gb", "N/A")) or "N/A", orpheus and str(orpheus.get("vram_reserved_gb", "N/A")) or "N/A", "N/A (server)"),
    ]

    for label, v1, v2, v3 in rows:
        print(f"{label:<30} {str(v1):>18} {str(v2):>18} {str(v3):>18}")

    print()
    print("RTF = Real-Time Factor (processing_time / audio_duration). < 1.0 = faster than real-time.")
    print(f"Output WAVs saved to: {OUTPUT_DIR}/")

    results_path = os.path.join(OUTPUT_DIR, "benchmark_results.json")
    os.makedirs(OUTPUT_DIR, exist_ok=True)
    with open(results_path, "w") as f:
        json.dump(all_results, f, indent=2, default=str)
    print(f"Full results: {results_path}")


# ── Main ─────────────────────────────────────────────────────────────────────

def main():
    parser = argparse.ArgumentParser(description="Benchmark Ignis TTS vs Orpheus vs MioTTS")
    parser.add_argument("--skip-ignis", action="store_true")
    parser.add_argument("--skip-orpheus", action="store_true")
    parser.add_argument("--skip-miotts", action="store_true")
    parser.add_argument("--phrases", type=int, default=0, help="Limit number of phrases (0=all)")
    args = parser.parse_args()

    phrases = BENCHMARK_PHRASES
    if args.phrases > 0:
        phrases = phrases[: args.phrases]

    print(f"GPU: {torch.cuda.get_device_name(0)}")
    print(f"VRAM: {torch.cuda.get_device_properties(0).total_memory / 1e9:.1f} GB")
    print(f"Phrases: {len(phrases)}")
    print(f"Skip: ignis={args.skip_ignis} orpheus={args.skip_orpheus} miotts={args.skip_miotts}")

    all_results = []

    if not args.skip_ignis:
        r = benchmark_ignis(phrases)
        all_results.append(r)

    if not args.skip_orpheus:
        r = benchmark_orpheus_ollama(phrases)
        all_results.append(r)

    if not args.skip_miotts:
        r = benchmark_miotts(phrases)
        all_results.append(r)

    print_summary(all_results)


if __name__ == "__main__":
    main()
