"""Ignis clips -> train_with_codes.jsonl (Qwen3-TTS 12 Hz codec codes).
Adapted from QwenLM/Qwen3-TTS finetuning/prepare_data.py (Apache-2.0).

    prep.py <clips dir with metadata.csv (filename,text,...)> <ref.wav> <out.jsonl>
"""
import csv, json, os, sys
import torch
torch.backends.cudnn.enabled = False   # gfx1201: MIOpen re-tunes per shape, then faults
from qwen_tts import Qwen3TTSTokenizer

src, ref, dst = sys.argv[1:4]
rows = list(csv.DictReader(open(os.path.join(src, "metadata.csv"))))
tok = Qwen3TTSTokenizer.from_pretrained("Qwen/Qwen3-TTS-Tokenizer-12Hz", device_map="cuda:0")
B = 16
with open(dst, "w") as out:
    for i in range(0, len(rows), B):
        batch = rows[i:i + B]
        paths = [os.path.join(src, "clips", r["filename"]) for r in batch]
        for p, r, code in zip(paths, batch, tok.encode(paths).audio_codes):
            out.write(json.dumps({"audio": p, "text": r["text"].strip(),
                                  "ref_audio": os.path.abspath(ref),
                                  "audio_codes": code.cpu().tolist()}) + "\n")
        if (i // B) % 20 == 0:
            print(i + len(batch), flush=True)
print("done", len(rows))
