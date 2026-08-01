#!/usr/bin/env python3
"""Extract English voice audio from FFXV earcs and decode to wav.

Reads earc_audio_index.tsv (from scan_earcs_v11.py), selects .sax/.sab
voice entries, extracts them with earc_extract, then decodes to wav via
vgmstream-cli (SAB banks, CRI HCA inside). Multi-subsong banks are fully
expanded (-S 0). Emits decode_manifest.tsv mapping wav -> source uri +
vgmstream stream name.

Usage: extract_v11_audio.py [--filter SUBSTR] [--limit N]
"""

import os
import sys
import csv
import shutil
import subprocess

sys.path.insert(0, os.path.dirname(os.path.abspath(__file__)))
from earc_extract import parse, read_entry

BASE = "/var/mnt/hdd/tts-amd/orpheus/training_data_v11"
INDEX = os.path.join(BASE, "earc_audio_index.tsv")
RAW_DIR = os.path.join(BASE, "raw_banks")
WAV_DIR = os.path.join(BASE, "wav")
MANIFEST = os.path.join(BASE, "decode_manifest.tsv")
# Point this at your own vgmstream-cli build: either put it on $PATH or set
# VGMSTREAM_CLI. It is not vendored here — build it from
# https://github.com/vgmstream/vgmstream, or install your distribution's package.
VGMSTREAM = os.environ.get("VGMSTREAM_CLI") or shutil.which("vgmstream-cli") or "vgmstream-cli"

LANG_DIRS = {"jp", "de", "fr", "ru", "es", "it", "br", "mx", "ko", "tc",
             "sc", "sl", "tl", "cn", "hk"}


def is_english_voice(uri):
    u = uri.lower()
    if not u.endswith((".sax", ".sab")):
        return False  # skip .max/.mab music banks
    parts = u.replace("data://", "").split("/")
    if "us" in parts:
        return True
    # unlocalized banks (battle voice etc.) have no language dir at all
    return not any(p in LANG_DIRS for p in parts)


def main():
    filt = None
    limit = None
    args = sys.argv[1:]
    while args:
        a = args.pop(0)
        if a == "--filter":
            filt = args.pop(0).lower()
        elif a == "--limit":
            limit = int(args.pop(0))

    by_archive = {}
    with open(INDEX, newline="") as f:
        for row in csv.DictReader(f, delimiter="\t"):
            uri = row["uri"]
            if not is_english_voice(uri):
                continue
            if filt and filt not in uri.lower() and filt not in row["archive"].lower():
                continue
            by_archive.setdefault(row["archive"], set()).add(uri)

    os.makedirs(RAW_DIR, exist_ok=True)
    os.makedirs(WAV_DIR, exist_ok=True)

    total = sum(len(v) for v in by_archive.values())
    print(f"{total} entries across {len(by_archive)} archives")

    seen_uris = set()
    n_done = n_fail = 0
    man = open(MANIFEST, "w", newline="")
    manw = csv.writer(man, delimiter="\t")
    manw.writerow(["wav", "uri", "archive", "stream_name"])

    for archive in sorted(by_archive):
        wanted = by_archive[archive]
        try:
            data, entries = parse(archive)
        except Exception as exc:
            print(f"ERR parse {archive}: {exc}", file=sys.stderr)
            continue
        for e in entries:
            if e.uri not in wanted or e.uri in seen_uris:
                continue
            if e.flags & 4 or e.processed_size == 0:  # reference entry
                continue
            seen_uris.add(e.uri)
            rel = e.uri.replace("data://", "").replace("/", "__")
            if not rel.endswith(".sab"):
                rel = rel.rsplit(".", 1)[0] + ".sab"  # vgmstream needs .sab
            bank_path = os.path.join(RAW_DIR, rel)
            try:
                blob = read_entry(data, e)
                with open(bank_path, "wb") as f:
                    f.write(blob)
            except Exception as exc:
                print(f"ERR extract {e.uri}: {exc}", file=sys.stderr)
                n_fail += 1
                continue

            base = rel[:-4]
            out_tpl = os.path.join(WAV_DIR, base + "__?03s.wav")
            r = subprocess.run(
                [VGMSTREAM, "-S", "0", "-i", "-o", out_tpl, bank_path],
                capture_output=True, text=True)
            if r.returncode != 0:
                print(f"ERR decode {e.uri}: {r.stderr.strip()[:200]}",
                      file=sys.stderr)
                n_fail += 1
                os.unlink(bank_path)
                continue
            # map produced wavs to stream names from vgmstream output
            stream_names = [ln.split("stream name:", 1)[1].strip()
                            for ln in r.stdout.splitlines()
                            if "stream name:" in ln] or [""]
            for i, name in enumerate(stream_names):
                w = f"{base}__{i + 1:03d}.wav"
                if os.path.exists(os.path.join(WAV_DIR, w)):
                    manw.writerow([w, e.uri, archive, name])
            os.unlink(bank_path)
            n_done += 1
            if n_done % 200 == 0:
                print(f"...{n_done}/{total} banks decoded")
                man.flush()
            if limit and n_done >= limit:
                print("limit reached")
                man.close()
                return
        data.close()

    man.close()
    print(f"DONE: {n_done} banks decoded, {n_fail} failed -> {WAV_DIR}")


if __name__ == "__main__":
    main()
