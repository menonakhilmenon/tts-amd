#!/usr/bin/env python3
"""Extractor for FFXV Luminous EARC archives ("CRAF" magic).

Format reverse-engineered by the Flagrum project (Kizari/Flagrum,
Flagrum.Core/Archive/*) — this is a minimal read-only Python port
covering what the v11 dataset build needs: protected-archive header
dekeying, per-entry XOR keys, and chunked-zlib decompression. AES-
encrypted entries (rare; modmeta etc.) are skipped with a warning.

Usage:
  earc_extract.py list <archive.earc>
  earc_extract.py extract <archive.earc> <outdir> [--ext sax,sab] [--flat]
"""

import os
import sys
import mmap
import zlib
import struct

MASK64 = 0xFFFFFFFFFFFFFFFF

HEADER_HASH = 14695981039346656037
COPYGUARD_HASH = 10026789885951819402
PROTECT_BIT = 0x80000000
KEY_MULT = 1103515245
KEY_ADD = 12345
CHUNK = 128 * 1024

F_COMPRESSED = 2
F_ENCRYPTED = 64
F_MASK_PROTECTED = 128
F_LZ4 = 1342177280  # 0x50000000

A_COPYGUARD = 8


def merge_hashes(h1, h2):
    return ((h1 * 1099511628211) ^ h2) & MASK64


def read_cstr(data, off):
    end = data.find(b"\x00", off)
    return data[off:end].decode("utf-8", "replace")


class EarcEntry:
    __slots__ = ("id", "size", "processed_size", "flags", "uri_offset",
                 "data_offset", "rel_path_offset", "loc_type", "locale",
                 "key", "uri", "rel_path")


def parse(path):
    f = open(path, "rb")
    data = mmap.mmap(f.fileno(), 0, access=mmap.ACCESS_READ)

    (magic, version, file_count, _block_size, headers_off, _uri_list_off,
     _path_list_off, _data_off, arc_flags, _chunk_size,
     arc_hash) = struct.unpack_from("<IIIIIIIIIIQ", data, 0)
    if magic != 0x46415243:  # "CRAF"
        raise ValueError(f"{path}: not an EARC (magic {magic:#x})")

    protected = bool(version & PROTECT_BIT)
    rolling = (HEADER_HASH ^ arc_hash) & MASK64
    if arc_flags & A_COPYGUARD:
        rolling ^= COPYGUARD_HASH

    entries = []
    for i in range(file_count):
        off = headers_off + i * 40
        (eid, size, psize, flags, uri_off, doff, rel_off, loc_type,
         locale, key) = struct.unpack_from("<QIIiIQIBBH", data, off)
        flags &= 0xFFFFFFFF
        if flags & 256:
            flags |= F_COMPRESSED

        if protected and not (flags & F_MASK_PROTECTED):
            sub = merge_hashes(rolling, eid)
            size ^= (sub >> 32) & 0xFFFFFFFF
            psize ^= sub & 0xFFFFFFFF
            rolling = merge_hashes(sub, (~eid) & MASK64)
            doff ^= rolling

        e = EarcEntry()
        e.id, e.size, e.processed_size, e.flags = eid, size, psize, flags
        e.uri_offset, e.data_offset, e.rel_path_offset = uri_off, doff, rel_off
        e.loc_type, e.locale, e.key = loc_type, locale, key
        e.uri = read_cstr(data, uri_off)
        e.rel_path = read_cstr(data, rel_off)
        entries.append(e)

    return data, entries


def decompress_chunked_zlib(buf, out_size):
    chunks = out_size // CHUNK + (1 if out_size % CHUNK else 0)
    out = bytearray()
    pos = 0
    for i in range(chunks):
        if i > 0:
            pad = 4 - (pos % 4)
            if pad <= 3:
                pos += pad
        csize, dsize = struct.unpack_from("<II", buf, pos)
        pos += 8
        out += zlib.decompress(buf[pos:pos + csize], bufsize=dsize)
        pos += csize
    return bytes(out)


def read_entry(data, e):
    buf = bytearray(data[e.data_offset:e.data_offset + e.processed_size])
    if len(buf) != e.processed_size:
        raise ValueError(f"{e.uri}: truncated data")

    if e.key > 0:
        k = (e.key * KEY_MULT + KEY_ADD) & MASK64
        k = (k * KEY_MULT + KEY_ADD) & MASK64
        a, b = struct.unpack_from("<II", buf, 0)
        struct.pack_into("<II", buf, 0,
                         a ^ ((k >> 32) & 0xFFFFFFFF), b ^ (k & 0xFFFFFFFF))

    if e.flags & F_COMPRESSED:
        if (e.flags & F_LZ4) == F_LZ4:
            import lz4.frame
            buf = lz4.frame.decompress(bytes(buf))
        else:
            buf = decompress_chunked_zlib(bytes(buf), e.size)
    elif e.flags & F_ENCRYPTED:
        raise NotImplementedError(f"{e.uri}: AES-encrypted entry")

    if e.processed_size > e.size:
        buf = buf[:e.size]
    return bytes(buf)


def main():
    if len(sys.argv) < 3:
        print(__doc__)
        sys.exit(1)
    cmd, archive = sys.argv[1], sys.argv[2]
    data, entries = parse(archive)

    if cmd == "list":
        for e in entries:
            print(f"{e.size:>10} {e.flags:#010x} key={e.key:<5} {e.uri}")
        return

    if cmd != "extract":
        print(__doc__)
        sys.exit(1)

    outdir = sys.argv[3]
    exts = None
    flat = "--flat" in sys.argv
    for arg in sys.argv[4:]:
        if arg.startswith("--ext"):
            exts = tuple("." + x.lstrip(".")
                         for x in arg.split("=", 1)[1].split(","))

    n_ok = n_skip = 0
    for e in entries:
        if exts and not e.uri.lower().endswith(exts):
            continue
        # Reference entries point at data stored in another archive.
        if e.flags & 4 or e.processed_size == 0:
            n_skip += 1
            continue
        try:
            blob = read_entry(data, e)
        except Exception as exc:
            print(f"  SKIP {e.uri}: {exc}", file=sys.stderr)
            n_skip += 1
            continue
        rel = e.uri.replace("data://", "")
        if flat:
            rel = rel.replace("/", "_")
        dest = os.path.join(outdir, rel)
        os.makedirs(os.path.dirname(dest), exist_ok=True)
        with open(dest, "wb") as f:
            f.write(blob)
        n_ok += 1
    print(f"{archive}: extracted {n_ok}, skipped {n_skip}")


if __name__ == "__main__":
    main()
