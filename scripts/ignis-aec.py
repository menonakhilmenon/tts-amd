#!/usr/bin/env python3
"""System echo cancellation: the mic hears the room minus what this PC plays.

PipeWire's echo canceller (module-echo-cancel, WebRTC AEC3) sits between
every app and the real speakers and mic:

    apps ──▶ ignis_aec_sink ──(reference)──▶ the real speakers
    real mic ──▶ AEC (minus the reference) ──▶ ignis_aec_source ──▶ apps

Both virtual devices become the defaults, so the Ignis page (getUserMedia on
the default mic), games, videos and Ignis's own voice all pass through it:
what the PC plays is subtracted from what the mic hears. Measured
2026-11-27 (Blue mic, Bluetooth speakers at max): 25 s of speech played by
the PC went from a word-perfect transcript on the raw mic to ~20-40 dB down
and no recognisable words on the cancelled mic, while speech NOT played by
the PC (a stand-in for the user) still came through. It cannot remove sound
the PC does not play: a TV running its own apps stays audible.

`serve` (the ignis-aec user unit) keeps it that way: it loads the module,
and on every PipeWire change re-checks the plan below. Choosing another
output or mic (KDE, a Bluetooth device connecting) makes that device the
canceller's real end and the virtual pair the defaults again. Streams that
asked for a device explicitly (`target.object`) are left alone.

    scripts/ignis-aec.py serve | on | off | status
    systemctl --user stop ignis-aec     # off: unloads, real devices default

Stdlib only (host python3); talks to pipewire-pulse through `pactl`.
State (the real devices last chosen): ~/.local/state/ignis-aec.json.
"""

import json
import os
import subprocess
import sys
import time

SINK = "ignis_aec_sink"
SOURCE = "ignis_aec_source"
STATE = os.path.join(os.environ.get("XDG_STATE_HOME")
                     or os.path.expanduser("~/.local/state"), "ignis-aec.json")
# WebRTC AEC3 options (pipewire spa-aec-webrtc). Its noise suppression took
# the cancelled residue from -40..-55 to -50..-86 dBFS and the junk VAD
# segments in 25 s of loud PC speech from 4 to 1; gain control stays off
# (it pumps the residue).
AEC_ARGS = os.environ.get(
    "IGNIS_AEC_ARGS",
    "webrtc.gain_control=false webrtc.noise_suppression=true "
    "webrtc.high_pass_filter=true")


def log(msg):
    print("ignis-aec: " + msg, file=sys.stderr, flush=True)


def pactl(*args, check=True):
    r = subprocess.run(["pactl", *args], capture_output=True, text=True,
                       timeout=10)
    if check and r.returncode != 0:
        raise RuntimeError("pactl %s: %s" % (" ".join(args), r.stderr.strip()))
    return r.stdout


def snapshot():
    j = lambda *a: json.loads(pactl("-f", "json", *a) or "null")
    # The JSON module list has no index; the short one does.
    mods = []
    for line in pactl("list", "short", "modules").splitlines():
        f = line.split("\t")
        if len(f) >= 2 and f[0].isdigit():
            mods.append({"index": int(f[0]), "name": f[1],
                         "argument": f[2] if len(f) > 2 else ""})
    return {"info": j("info"), "sinks": j("list", "sinks"),
            "sources": j("list", "sources"), "modules": mods,
            "sink_inputs": j("list", "sink-inputs"),
            "source_outputs": j("list", "source-outputs")}


def load_state():
    try:
        with open(STATE) as f:
            return json.load(f)
    except (OSError, ValueError):
        return {}


def save_state(st):
    os.makedirs(os.path.dirname(STATE), exist_ok=True)
    tmp = STATE + ".tmp"
    with open(tmp, "w") as f:
        json.dump(st, f)
    os.replace(tmp, STATE)


def our_module(snap):
    for m in snap["modules"]:
        if m.get("name") == "module-echo-cancel" and \
                ("sink_name=%s" % SINK) in (m.get("argument") or ""):
            return m["index"]
    return None


def _owned(n, mod):
    # pactl's JSON gives owner_module as a number for devices but a string
    # for streams.
    return mod is not None and str(n.get("owner_module")) == str(mod)


def _real(nodes, mod, own, monitor_ok=True):
    out = []
    for n in nodes:
        p = n.get("properties") or {}
        if n["name"] == own or _owned(n, mod):
            continue
        if not monitor_ok and (n["name"].endswith(".monitor")
                               or p.get("device.class") == "monitor"):
            continue
        out.append(n)
    return out


def _pick(default, real, remembered, current):
    """The real device the canceller should use: the user's latest choice
    (a real default), else what it uses now, else the remembered one, else
    the highest-priority device."""
    names = {n["name"] for n in real}
    for cand in (default, current, remembered):
        if cand in names:
            return cand
    if not real:
        return None
    return max(real, key=lambda n: int((n.get("properties") or {})
                                       .get("priority.session") or 0))["name"]


def plan(snap, state, settling=False):
    """Snapshot + state -> (actions, new state). An action is the argv of
    one pactl call. Pure, so validate-ignis can test it on fixtures.
    `settling`: the module was loaded moments ago, so its streams may not
    exist yet; wait for them instead of reloading."""
    mod = our_module(snap)
    info = snap["info"]
    sinks = _real(snap["sinks"], mod, SINK)
    sources = _real(snap["sources"], mod, SOURCE, monitor_ok=False)
    # A sink and its .monitor source share an index: keep them apart.
    sink_at = {n["index"]: n["name"] for n in snap["sinks"]}
    src_at = {n["index"]: n["name"] for n in snap["sources"]}
    play = next((s for s in snap["sink_inputs"] if _owned(s, mod)), None)
    cap = next((s for s in snap["source_outputs"] if _owned(s, mod)), None)
    want_sink = _pick(info.get("default_sink_name"), sinks, state.get("sink"),
                      sink_at.get(play["sink"]) if play else None)
    want_src = _pick(info.get("default_source_name"), sources,
                     state.get("source"),
                     src_at.get(cap["source"]) if cap else None)
    new_state = dict(state)
    if want_sink:
        new_state["sink"] = want_sink
    if want_src:
        new_state["source"] = want_src
    if not want_sink or not want_src:
        return [], new_state                 # no speakers or no mic: wait
    if mod is None:
        return [["load-module", "module-echo-cancel", "aec_method=webrtc",
                 "source_name=" + SOURCE, "sink_name=" + SINK,
                 "source_master=" + want_src, "sink_master=" + want_sink,
                 'aec_args="%s"' % AEC_ARGS,
                 'source_properties=device.description="Ignis echo-cancelled mic"',
                 'sink_properties=device.description="Ignis echo-cancelled output"']], new_state
    if play is None or cap is None:          # half torn down: start over
        return ([] if settling else [["unload-module", str(mod)]]), new_state
    acts = []
    sink_idx = {v: k for k, v in sink_at.items()}
    src_idx = {v: k for k, v in src_at.items()}
    if sink_at.get(play["sink"]) != want_sink or \
            src_at.get(cap["source"]) != want_src:
        # Another real device was chosen. Moving the module's own streams
        # does not hold: they carry target.object = the device they were
        # loaded with, and WirePlumber re-links them there on the next
        # default change. Reload on the new devices (~1 s gap).
        return [["unload-module", str(mod)]], new_state
    if info.get("default_sink_name") != SINK:
        acts.append(["set-default-sink", SINK])
    if info.get("default_source_name") != SOURCE:
        acts.append(["set-default-source", SOURCE])
    # Streams that follow the default but sit on the real device (opened
    # before the switch, or restored there): move them through the canceller.
    for s in snap["sink_inputs"]:
        if s is not play and s["sink"] == sink_idx.get(want_sink) and \
                "target.object" not in (s.get("properties") or {}):
            acts.append(["move-sink-input", str(s["index"]), SINK])
    for s in snap["source_outputs"]:
        if s is not cap and s["source"] == src_idx.get(want_src) and \
                "target.object" not in (s.get("properties") or {}):
            acts.append(["move-source-output", str(s["index"]), SOURCE])
    return acts, new_state


_loaded_at = 0.0


def reconcile(state):
    global _loaded_at
    for _ in range(4):                        # load, then place, then settle
        acts, state = plan(snapshot(), state,
                           settling=time.time() - _loaded_at < 5)
        if not acts:
            break
        for a in acts:
            if a[0] == "load-module":
                _loaded_at = time.time()
            log(" ".join(a[:3]) if a[0] == "load-module" else " ".join(a))
            try:
                pactl(*a)
            except (RuntimeError, subprocess.TimeoutExpired) as e:
                log("failed: %s" % e)
        time.sleep(1.0 if acts[0][0] == "load-module" else 0.3)
    if state != load_state():
        save_state(state)
    return state


def off():
    try:
        snap = snapshot()
    except (RuntimeError, OSError, subprocess.TimeoutExpired, ValueError):
        return                                # pipewire-pulse is gone too
    st = load_state()
    mod = our_module(snap)
    if mod is not None:
        pactl("unload-module", str(mod), check=False)
    time.sleep(0.3)
    snap = snapshot()
    names = {n["name"] for n in snap["sinks"] + snap["sources"]}
    for key, cmd in (("sink", "set-default-sink"), ("source", "set-default-source")):
        if st.get(key) in names:
            pactl(cmd, st[key], check=False)
    log("off: echo cancellation unloaded; defaults %s / %s"
        % (st.get("sink"), st.get("source")))


def status():
    snap = snapshot()
    mod = our_module(snap)
    sink_at = {n["index"]: n["name"] for n in snap["sinks"]}
    src_at = {n["index"]: n["name"] for n in snap["sources"]}
    print("module:  %s" % (mod if mod is not None else "not loaded"))
    for s in snap["sink_inputs"]:
        if _owned(s, mod):
            print("speakers: %s" % sink_at.get(s["sink"]))
    for s in snap["source_outputs"]:
        if _owned(s, mod):
            print("mic:      %s" % src_at.get(s["source"]))
    print("default: %s / %s" % (snap["info"].get("default_sink_name"),
                                snap["info"].get("default_source_name")))
    acts, _ = plan(snap, load_state())
    print("pending: %s" % ("; ".join(" ".join(a[:2]) for a in acts) or "none"))
    return 0 if mod is not None and not acts else 1


def serve():
    state = reconcile(load_state())
    log("on: speakers %s, mic %s" % (state.get("sink"), state.get("source")))
    sub = subprocess.Popen(["pactl", "subscribe"], stdout=subprocess.PIPE,
                           text=True)
    os.set_blocking(sub.stdout.fileno(), False)
    last = time.time()
    dirty = False
    recent = []
    try:
        while True:
            line = sub.stdout.readline()
            if line:
                # "Event 'new' on sink-input #12": a device, stream or
                # module coming or going, or a change of the server
                # (defaults) or a device. Not clients (every pactl call,
                # ours included, is one) and not stream changes (volume,
                # ducking, corking).
                ev = line.split("'")
                kind = ev[1] if len(ev) > 2 else ""
                on = ev[2].split()[1] if len(ev) > 2 and len(ev[2].split()) > 1 else ""
                if (kind in ("new", "remove") and on in (
                        "sink", "source", "sink-input", "source-output", "module")) \
                        or (kind == "change" and on in ("server", "sink", "source")):
                    dirty = True
                continue
            if sub.poll() is not None:
                raise SystemExit("pactl subscribe ended (pipewire-pulse restart?)")
            time.sleep(0.25)
            if dirty or time.time() - last > 30:
                now = time.time()
                recent = [t for t in recent if now - t < 10] + [now]
                if len(recent) > 20:          # something fights us: back off
                    log("more than 20 re-checks in 10 s; pausing 10 s")
                    time.sleep(10)
                dirty = False
                last = now
                state = reconcile(state)
    finally:
        sub.terminate()


def main():
    cmd = sys.argv[1] if len(sys.argv) > 1 else "status"
    if cmd == "serve":
        serve()
    elif cmd == "on":
        reconcile(load_state())
        return status()
    elif cmd == "off":
        off()
    elif cmd == "status":
        return status()
    else:
        print(__doc__)
        return 2
    return 0


if __name__ == "__main__":
    sys.exit(main())
