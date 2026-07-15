#!/usr/bin/env python3
"""Batch synthetic audio generation using Orpheus TTS via Ollama."""

import argparse
import csv
import json
import os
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

SAMPLE_RATE = 24000
MODEL_NAME = "ignis-orpheus"
DEFAULT_OLLAMA_URL = "http://localhost:8000"

SENTENCES_CSV = os.path.join(os.path.dirname(os.path.abspath(__file__)), "training_data_v8", "sentences.csv")
OUTPUT_DIR = os.path.join(os.path.dirname(os.path.abspath(__file__)), "training_data_v8", "synthetic")
METADATA_CSV = os.path.join(os.path.dirname(os.path.abspath(__file__)), "training_data_v8", "synthetic_metadata.csv")


def load_snac_model() -> SNAC:
    print("Loading SNAC model...", end=" ", flush=True)
    t0 = time.time()
    model = SNAC.from_pretrained("hubertsiuzdak/snac_24khz").to("cuda")
    print(f"done ({time.time() - t0:.1f}s)")
    return model


def generate_tokens(text: str, ollama_url: str, model: str, timeout: int = 300,
                    bare: bool = False) -> list[int]:
    # v7_2 was TRAINED on "__ignis__: {text}" but deployed inference sends
    # bare text — a mismatch suspected of causing mangling/loops. The
    # --bare flag exists to A/B the two prompt formats empirically.
    prompt = text if bare else f"__ignis__: {text}"
    url = f"{ollama_url}/api/chat"
    payload = {
        "model": model,
        "messages": [{"role": "user", "content": prompt}],
        "stream": True,
    }

    tokens: list[int] = []
    past_start = False

    try:
        with requests.post(url, json=payload, stream=True, timeout=timeout) as resp:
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

                for match in TOKEN_RE.finditer(content):
                    token_id = int(match.group(1)) + TOKEN_BASE
                    if token_id in START_TOKENS:
                        past_start = True
                        continue
                    if not past_start:
                        continue
                    if token_id in END_TOKENS:
                        return tokens
                    tokens.append(token_id)
    except requests.ConnectionError:
        print(f"  ERROR: Cannot connect to Ollama at {ollama_url}", file=sys.stderr)
        return []
    except requests.Timeout:
        print(f"  ERROR: Ollama request timed out after {timeout}s", file=sys.stderr)
        return []
    except requests.RequestException as e:
        print(f"  ERROR: Ollama request failed: {e}", file=sys.stderr)
        return []

    return tokens


def tokens_to_codebooks(tokens: list[int]) -> list[torch.Tensor] | None:
    if len(tokens) % 7 != 0:
        tokens = tokens[: len(tokens) - (len(tokens) % 7)]
    if not tokens:
        return None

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

    return [
        torch.tensor([cb0], dtype=torch.long, device="cuda"),
        torch.tensor([cb1], dtype=torch.long, device="cuda"),
        torch.tensor([cb2], dtype=torch.long, device="cuda"),
    ]


def decode_audio(snac_model: SNAC, tokens: list[int]) -> torch.Tensor | None:
    codes = tokens_to_codebooks(tokens)
    if codes is None:
        return None
    with torch.no_grad():
        return snac_model.decode(codes)


def save_wav(audio: torch.Tensor, path: str):
    audio_np = audio.squeeze().cpu().numpy()
    audio_int16 = (audio_np * 32767).clip(-32768, 32767).astype("<i2")
    with wave.open(path, "wb") as wf:
        wf.setnchannels(1)
        wf.setsampwidth(2)
        wf.setframerate(SAMPLE_RATE)
        wf.writeframes(audio_int16.tobytes())


def load_sentences(path: str) -> list[tuple[str, str]]:
    sentences = []
    with open(path, newline="", encoding="utf-8") as f:
        reader = csv.DictReader(f)
        for row in reader:
            sentences.append((row["id"], row["text"]))
    return sentences


def load_existing_metadata(path: str) -> dict[str, str]:
    existing = {}
    if not os.path.exists(path):
        return existing
    with open(path, newline="", encoding="utf-8") as f:
        reader = csv.DictReader(f)
        for row in reader:
            if row.get("status") == "ok":
                existing[row["filename"]] = row["status"]
    return existing


def write_metadata(path: str, records: list[dict]):
    with open(path, "w", newline="", encoding="utf-8") as f:
        writer = csv.DictWriter(f, fieldnames=["filename", "text", "status"])
        writer.writeheader()
        writer.writerows(records)


def main():
    global SENTENCES_CSV, OUTPUT_DIR, METADATA_CSV
    parser = argparse.ArgumentParser(description="Batch synthetic audio generation with Orpheus TTS")
    parser.add_argument("--start-from", type=int, default=1, help="Start from sentence N (1-indexed)")
    parser.add_argument("--limit", type=int, default=0, help="Only generate N sentences (0 = all)")
    parser.add_argument("--retry-count", type=int, default=3, help="Retry failed generations up to N times")
    parser.add_argument("--timeout", type=int, default=300, help="Per-generation timeout in seconds")
    parser.add_argument("--ollama-url", default=DEFAULT_OLLAMA_URL, help="Ollama API URL")
    parser.add_argument("--model", default=MODEL_NAME, help="Ollama model name")
    parser.add_argument("--bare", action="store_true",
                        help="Send bare text instead of '__ignis__: ' prefix (A/B test)")
    parser.add_argument("--sentences-csv", default=SENTENCES_CSV)
    parser.add_argument("--output-dir", default=OUTPUT_DIR)
    parser.add_argument("--metadata-csv", default=METADATA_CSV)
    args = parser.parse_args()
    SENTENCES_CSV = args.sentences_csv
    OUTPUT_DIR = args.output_dir
    METADATA_CSV = args.metadata_csv

    if not torch.cuda.is_available():
        print("ERROR: No GPU detected. This script requires a GPU (ROCm/CUDA).", file=sys.stderr)
        sys.exit(1)
    print(f"GPU: {torch.cuda.get_device_name(0)}")

    if not os.path.exists(SENTENCES_CSV):
        print(f"ERROR: Sentences file not found: {SENTENCES_CSV}", file=sys.stderr)
        sys.exit(1)

    sentences = load_sentences(SENTENCES_CSV)
    print(f"Loaded {len(sentences)} sentences from {SENTENCES_CSV}")

    os.makedirs(OUTPUT_DIR, exist_ok=True)

    existing_meta = load_existing_metadata(METADATA_CSV)
    metadata_records = []

    if os.path.exists(METADATA_CSV):
        with open(METADATA_CSV, newline="", encoding="utf-8") as f:
            reader = csv.DictReader(f)
            for row in reader:
                metadata_records.append(row)

    start_idx = max(0, args.start_from - 1)
    end_idx = len(sentences) if args.limit == 0 else min(start_idx + args.limit, len(sentences))
    batch = sentences[start_idx:end_idx]
    total = len(batch)

    print(f"Processing {total} sentences (index {start_idx + 1} to {end_idx})")
    print(f"Output dir: {OUTPUT_DIR}")
    print(f"Metadata:   {METADATA_CSV}")
    print()

    snac_model = load_snac_model()

    count_ok = 0
    count_failed = 0
    count_skipped = 0

    for i, (sent_id, text) in enumerate(batch):
        global_idx = start_idx + i + 1
        filename = f"{global_idx:04d}.wav"
        wav_path = os.path.join(OUTPUT_DIR, filename)

        if filename in existing_meta:
            print(f"[{i + 1}/{total}] Skipping (already generated): {text[:50]}...")
            count_skipped += 1
            continue

        print(f"[{i + 1}/{total}] Generating: {text[:50]}{'...' if len(text) > 50 else ''}")

        success = False
        for attempt in range(1, args.retry_count + 1):
            tokens = generate_tokens(text, args.ollama_url, args.model, args.timeout,
                                     bare=args.bare)

            if not tokens or len(tokens) < 7:
                if attempt < args.retry_count:
                    print(f"  Attempt {attempt}/{args.retry_count} failed (no tokens), retrying...")
                    time.sleep(1)
                continue

            if len(tokens) > 7 * 3000:
                if attempt < args.retry_count:
                    print(f"  Attempt {attempt}/{args.retry_count} failed (token sequence too long: {len(tokens)}), retrying...")
                    time.sleep(1)
                continue

            try:
                audio = decode_audio(snac_model, tokens)
            except torch.cuda.OutOfMemoryError:
                print(f"  Attempt {attempt}/{args.retry_count} OOM (tokens={len(tokens)}), clearing cache", file=sys.stderr)
                torch.cuda.empty_cache()
                if attempt < args.retry_count:
                    time.sleep(2)
                continue
            if audio is None:
                if attempt < args.retry_count:
                    print(f"  Attempt {attempt}/{args.retry_count} failed (decode error), retrying...")
                    time.sleep(1)
                continue

            audio_np = audio.squeeze().cpu().numpy()
            duration = len(audio_np) / SAMPLE_RATE
            if duration < 0.1:
                if attempt < args.retry_count:
                    print(f"  Attempt {attempt}/{args.retry_count} failed (audio too short: {duration:.2f}s), retrying...")
                    time.sleep(1)
                continue

            save_wav(audio, wav_path)
            print(f"  OK: {wav_path} ({duration:.2f}s)")
            metadata_records.append({"filename": filename, "text": text, "status": "ok"})
            count_ok += 1
            success = True
            break

        if not success:
            print(f"  FAILED after {args.retry_count} attempts")
            metadata_records.append({"filename": filename, "text": text, "status": "failed"})
            count_failed += 1

        write_metadata(METADATA_CSV, metadata_records)

    print()
    print("=" * 50)
    print(f"Done! Generated: {count_ok}, Failed: {count_failed}, Skipped: {count_skipped}")
    print(f"Total processed: {count_ok + count_failed + count_skipped}/{total}")


if __name__ == "__main__":
    main()
