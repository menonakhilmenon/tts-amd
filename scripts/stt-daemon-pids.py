#!/usr/bin/env python3
"""Print the PIDs of the STT daemon, one per line: processes whose argv is
exactly [python…, <repo>/orpheus/transcribe.py, serve]. Never `pkill -f`: it
matches its own command line and every wrapper (dbox.sh, sh -c) carrying the
text. Used by the validate suites to stop a daemon they started themselves."""
import os
import sys

want = os.path.realpath(os.path.join(os.path.dirname(os.path.abspath(__file__)),
                                     "..", "orpheus", "transcribe.py"))
for e in os.listdir("/proc"):
    if not e.isdigit():
        continue
    try:
        with open("/proc/%s/cmdline" % e, "rb") as f:
            argv = [a.decode("utf-8", "replace") for a in f.read().split(b"\0") if a]
    except OSError:
        continue
    if (len(argv) == 3 and argv[2] == "serve"
            and os.path.basename(argv[0]).startswith("python")
            and os.path.realpath(argv[1]) == want):
        print(e)
sys.exit(0)
