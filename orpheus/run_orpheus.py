#!/usr/bin/env python3
"""Orpheus TTS inference script — GPU only (ROCm/CUDA)."""

import argparse
import re
import sys
import time
import wave

import requests
import torch
from snac import SNAC

TOKEN_BASE = 128256
START_TOKENS = {TOKEN_BASE + 4, TOKEN_BASE + 5, TOKEN_BASE + 1}
END_TOKENS = {TOKEN_BASE + 2, TOKEN_BASE + 6, TOKEN_BASE + 3, 128009}
TOKEN_RE = re.compile(r"custom_token_(\d+)")
CUSTOM_TOKEN_OFFSET = 128266
CODEBOOK_SIZE = 4096
POS_OFFSETS = [CUSTOM_TOKEN_OFFSET + p * CODEBOOK_SIZE for p in range(7)]

VOICES = ("tara", "leah", "jess", "leo", "dan", "mia", "zac", "zoe", "julia", "ignis")
SAMPLE_RATE = 24000


def check_gpu():
    if not torch.cuda.is_available():
        print("ERROR: No GPU detected. This script requires a GPU (ROCm/CUDA).", file=sys.stderr)
        sys.exit(1)
    device_name = torch.cuda.get_device_name(0)
    print(f"GPU: {device_name}")


def load_snac_model() -> SNAC:
    print("Loading SNAC model...")
    t0 = time.time()
    model = SNAC.from_pretrained("hubertsiuzdak/snac_24khz").to("cuda")
    elapsed = time.time() - t0
    print(f"SNAC loaded in {elapsed:.2f}s")
    return model


def generate_tokens(text: str, voice: str, ollama_url: str, model: str = "hf.co/isaiahbjork/orpheus-3b-0.1-ft-Q4_K_M-GGUF:Q4_K_M") -> list[int]:
    print(f"Generating speech tokens for: \"{text[:80]}{'...' if len(text) > 80 else ''}\"")
    print(f"Voice: {voice}")
    t0 = time.time()

    prompt = f"{voice}: {text}"

    url = f"{ollama_url}/api/chat"
    payload = {
        "model": model,
        "messages": [{"role": "user", "content": prompt}],
        "stream": True,
    }

    tokens: list[int] = []
    past_start = False

    with requests.post(url, json=payload, stream=True, timeout=300) as resp:
        resp.raise_for_status()
        for line in resp.iter_lines(decode_unicode=True):
            if not line:
                continue
            import json
            try:
                chunk = json.loads(line)
            except json.JSONDecodeError:
                continue

            content = ""
            if "message" in chunk and "content" in chunk["message"]:
                content = chunk["message"]["content"]
            elif chunk.get("done"):
                break

            for match in TOKEN_RE.finditer(content):
                token_id = int(match.group(1)) + TOKEN_BASE
                if token_id in START_TOKENS:
                    past_start = True
                    continue
                if not past_start:
                    continue
                if token_id in END_TOKENS:
                    elapsed = time.time() - t0
                    print(f"Token generation done: {len(tokens)} tokens in {elapsed:.2f}s")
                    return tokens
                tokens.append(token_id)

    elapsed = time.time() - t0
    print(f"Token generation done (stream ended): {len(tokens)} tokens in {elapsed:.2f}s")
    return tokens


def group_tokens_to_codebooks(tokens: list[int]) -> list[torch.Tensor]:
    if len(tokens) % 7 != 0:
        print(f"WARNING: Token count ({len(tokens)}) not divisible by 7, truncating")
        tokens = tokens[: len(tokens) - (len(tokens) % 7)]

    if len(tokens) == 0:
        print("ERROR: No tokens to decode", file=sys.stderr)
        sys.exit(1)

    num_frames = len(tokens) // 7

    cb0 = []
    cb1 = []
    cb2 = []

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

    print(f"Codebook sizes: cb0={len(cb0)}, cb1={len(cb1)}, cb2={len(cb2)} ({num_frames} frames)")
    return codes


def decode_audio(snac_model: SNAC, codes: list[torch.Tensor]) -> torch.Tensor:
    print("Decoding audio with SNAC...")
    t0 = time.time()
    with torch.no_grad():
        audio = snac_model.decode(codes)
    elapsed = time.time() - t0
    print(f"SNAC decode: {elapsed:.2f}s")
    return audio


def save_wav(audio: torch.Tensor, path: str):
    audio_np = audio.squeeze().cpu().numpy()
    audio_int16 = (audio_np * 32767).clip(-32768, 32767).astype("<i2")

    with wave.open(path, "wb") as wf:
        wf.setnchannels(1)
        wf.setsampwidth(2)
        wf.setframerate(SAMPLE_RATE)
        wf.writeframes(audio_int16.tobytes())

    duration = len(audio_int16) / SAMPLE_RATE
    print(f"Saved: {path} ({duration:.2f}s, {SAMPLE_RATE}Hz, 16-bit mono)")


def main():
    parser = argparse.ArgumentParser(description="Orpheus TTS — GPU-only inference")
    parser.add_argument("--text", required=True, help="Text to synthesize")
    parser.add_argument("--voice", default="tara", choices=VOICES, help="Voice name")
    parser.add_argument("--output", default="orpheus_output.wav", help="Output WAV path")
    parser.add_argument("--ollama-url", default="http://localhost:8000", help="Ollama API URL")
    parser.add_argument("--model", default="hf.co/isaiahbjork/orpheus-3b-0.1-ft-Q4_K_M-GGUF:Q4_K_M", help="Ollama model name")
    args = parser.parse_args()

    t_total = time.time()

    check_gpu()
    snac_model = load_snac_model()

    tokens = generate_tokens(args.text, args.voice, args.ollama_url, args.model)
    if not tokens:
        print("ERROR: No speech tokens generated", file=sys.stderr)
        sys.exit(1)

    codes = group_tokens_to_codebooks(tokens)
    audio = decode_audio(snac_model, codes)
    save_wav(audio, args.output)

    print(f"Total time: {time.time() - t_total:.2f}s")


if __name__ == "__main__":
    main()
