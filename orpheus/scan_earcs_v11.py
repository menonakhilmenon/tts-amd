#!/usr/bin/env python3
"""Scan every EARC under the FFXV install and index audio entries.

Writes a TSV (archive path, uri, size, flags, key) for every .sax/.sab
entry so the v11 extraction can target exactly the archives that hold
voice audio. Entry tables are tiny, so scanning all ~42k archives is
mostly stat+header reads.
"""

import os
import sys
import csv

sys.path.insert(0, os.path.dirname(os.path.abspath(__file__)))
from earc_extract import parse

ROOT = "/var/mnt/hdd/SteamLibrary/steamapps/common/FINAL FANTASY XV/datas"
OUT = "/var/mnt/hdd/tts-amd/orpheus/training_data_v11/earc_audio_index.tsv"


def main():
    os.makedirs(os.path.dirname(OUT), exist_ok=True)
    n_arc = n_hit = n_err = 0
    with open(OUT, "w", newline="") as f:
        w = csv.writer(f, delimiter="\t")
        w.writerow(["archive", "uri", "size", "flags", "key"])
        for dirpath, _dirs, files in os.walk(ROOT):
            for name in files:
                if not name.endswith(".earc"):
                    continue
                path = os.path.join(dirpath, name)
                n_arc += 1
                try:
                    data, entries = parse(path)
                except Exception as exc:
                    print(f"ERR {path}: {exc}", file=sys.stderr)
                    n_err += 1
                    continue
                for e in entries:
                    u = e.uri.lower()
                    if u.endswith((".sax", ".sab", ".max", ".mab")):
                        w.writerow([path, e.uri, e.size,
                                    f"{e.flags:#x}", e.key])
                        n_hit += 1
                data.close()
                if n_arc % 2000 == 0:
                    print(f"...{n_arc} archives, {n_hit} audio entries")
    print(f"DONE: {n_arc} archives scanned, {n_hit} audio entries, "
          f"{n_err} errors -> {OUT}")


if __name__ == "__main__":
    main()
