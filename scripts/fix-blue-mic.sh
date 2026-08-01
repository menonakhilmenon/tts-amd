#!/usr/bin/env bash
# Revive the Blue USB microphone without physically replugging it.
#
# The mic (046d:0ab7) enumerates cleanly at cold boot but its ADC delivers
# pure digital zeros until the device is re-enumerated. This script tries
# reset methods from gentlest to strongest, verifying live capture after
# each, and reports the first one that works.
#
#   sudo scripts/fix-blue-mic.sh          # try methods in order, stop at first success
#   sudo scripts/fix-blue-mic.sh <method> # one of: longcycle | portcycle | uhubctl |
#                                         #   rebind | authorized | ioctl | reenumerate
set -uo pipefail
export PATH="$PATH:/home/linuxbrew/.linuxbrew/bin"

VID="046d"
PID="0ab7"
# Whose PipeWire session to verify capture against. sudo sets SUDO_USER; if this
# was invoked some other way, name the desktop user explicitly:
#   DESKTOP_USER=alice scripts/fix-blue-mic.sh
DESKTOP_USER="${DESKTOP_USER:-${SUDO_USER:-}}"
if [ -z "$DESKTOP_USER" ]; then
    echo "error: cannot tell which desktop user to test capture as." >&2
    echo "       run this with sudo, or set DESKTOP_USER=<your-username>." >&2
    exit 1
fi
DESKTOP_UID="$(id -u "$DESKTOP_USER")"

if [ "$(id -u)" -ne 0 ]; then
    echo "Run with sudo." >&2
    exit 1
fi

# Never exit leaving a hub port disabled.
DISABLED_PORT_FILE=""
trap '[ -n "$DISABLED_PORT_FILE" ] && echo 0 > "$DISABLED_PORT_FILE" 2>/dev/null' EXIT

find_dev() {
    for d in /sys/bus/usb/devices/*/; do
        [ -f "$d/idVendor" ] || continue
        if [ "$(cat "$d/idVendor")" = "$VID" ] && [ "$(cat "$d/idProduct")" = "$PID" ]; then
            basename "$d"
            return 0
        fi
    done
    return 1
}

# Capture 2s from the mic as the desktop user and print the peak sample value.
capture_peak() {
    local tmp="/tmp/blue-mic-test-$$.wav"
    runuser -u "$DESKTOP_USER" -- env XDG_RUNTIME_DIR="/run/user/${DESKTOP_UID}" bash -c '
        MIC_ID=$(wpctl inspect @DEFAULT_AUDIO_SOURCE@ 2>/dev/null | sed -n "s/^id \([0-9]*\),.*/\1/p")
        [ -n "$MIC_ID" ] || exit 1
        timeout 3 pw-record --target "$MIC_ID" --rate 16000 --channels 1 '"$tmp"' 2>/dev/null
        exit 0'
    python3 - "$tmp" <<'EOF'
import sys, wave, struct
try:
    w = wave.open(sys.argv[1]); n = w.getnframes()
    s = struct.unpack(f"<{n}h", w.readframes(n)) if n else []
    print(max((abs(x) for x in s), default=0))
except Exception:
    print(-1)
EOF
    rm -f "$tmp"
}

wait_for_source() {
    # Wait until wireplumber re-exposes the Blue mic as a source.
    for _ in $(seq 1 20); do
        if runuser -u "$DESKTOP_USER" -- env XDG_RUNTIME_DIR="/run/user/${DESKTOP_UID}" \
            pactl list sources short 2>/dev/null | grep -q "Blue_Microphones"; then
            sleep 1
            return 0
        fi
        sleep 0.5
    done
    return 1
}

method_rebind() {
    # Gentlest: unbind/rebind just the snd-usb-audio interfaces.
    local dev="$1" iface bound=0
    for iface in /sys/bus/usb/drivers/snd-usb-audio/${dev}:*; do
        [ -e "$iface" ] || continue
        bound=1
        basename "$iface" > /sys/bus/usb/drivers/snd-usb-audio/unbind
    done
    [ "$bound" -eq 1 ] || return 1
    sleep 1
    for iface in "/sys/bus/usb/devices/${dev}/"${dev}:*/; do
        local name
        name="$(basename "$iface")"
        if grep -q "^01$" "${iface}bInterfaceClass" 2>/dev/null; then
            echo "$name" > /sys/bus/usb/drivers/snd-usb-audio/bind 2>/dev/null
        fi
    done
    sleep 1
}

method_authorized() {
    local dev="$1"
    echo 0 > "/sys/bus/usb/devices/${dev}/authorized"
    sleep 1
    echo 1 > "/sys/bus/usb/devices/${dev}/authorized"
}

method_ioctl() {
    # USBDEVFS_RESET — port-level reset, what the `usbreset` tool does.
    local dev="$1" busnum devnum
    busnum="$(cat "/sys/bus/usb/devices/${dev}/busnum")"
    devnum="$(cat "/sys/bus/usb/devices/${dev}/devnum")"
    python3 - "$(printf '/dev/bus/usb/%03d/%03d' "$busnum" "$devnum")" <<'EOF'
import fcntl, sys
USBDEVFS_RESET = 21780
with open(sys.argv[1], "wb") as f:
    fcntl.ioctl(f, USBDEVFS_RESET, 0)
EOF
}

method_reenumerate() {
    # Detach from the USB core and re-enumerate (no power cycle).
    local dev="$1"
    echo "$dev" > /sys/bus/usb/drivers/usb/unbind
    sleep 2
    echo "$dev" > /sys/bus/usb/drivers/usb/bind
}

# The mic hangs off an ASMedia ASM1074 hub with real per-port power
# switching — these two methods actually remove VBUS, like a replug.

hub_and_port() {
    # For device "5-2.1" -> hub "5-2", port "1"
    local dev="$1"
    HUB="${dev%.*}"
    PORT="${dev##*.}"
}

method_portcycle() {
    local dev="$1"
    hub_and_port "$dev"
    local pdir="/sys/bus/usb/devices/${HUB}:1.0/${HUB}-port${PORT}/disable"
    [ -f "$pdir" ] || { echo "   no sysfs port disable at $pdir"; return 1; }
    DISABLED_PORT_FILE="$pdir"
    echo 1 > "$pdir"
    sleep 3
    echo 0 > "$pdir"
    sleep 3
    # Verify the re-enable actually stuck — a disabled port silently ignores
    # replugs, which is worse than the wedge we're trying to fix.
    if [ "$(cat "$pdir")" != "0" ]; then
        echo "   WARNING: port still disabled after re-enable, retrying"
        echo 0 > "$pdir"
        sleep 2
    fi
    [ "$(cat "$pdir")" = "0" ] && DISABLED_PORT_FILE=""
}

method_uhubctl() {
    local dev="$1"
    command -v uhubctl >/dev/null || { echo "   uhubctl not installed"; return 1; }
    hub_and_port "$dev"
    uhubctl -l "$HUB" -p "$PORT" -a cycle -d 3 || return 1
    sleep 3
}

method_longcycle() {
    # Like a real replug: power off for 15s so device-side capacitors fully
    # discharge and the firmware truly cold-starts.
    local dev="$1"
    command -v uhubctl >/dev/null || { echo "   uhubctl not installed"; return 1; }
    hub_and_port "$dev"
    uhubctl -l "$HUB" -p "$PORT" -a off || return 1
    echo "   power off, waiting 15s for full discharge..."
    sleep 15
    uhubctl -l "$HUB" -p "$PORT" -a on || return 1
    sleep 5
}

try_method() {
    local name="$1" dev
    dev="$(find_dev)" || { echo "Blue mic (${VID}:${PID}) not found on USB"; return 2; }
    echo "-> ${name} (device ${dev})"
    "method_${name}" "$dev" || { echo "   method failed to execute"; return 1; }
    wait_for_source || { echo "   source did not come back"; return 1; }
    local peak
    peak="$(capture_peak)"
    echo "   capture peak after ${name}: ${peak}"
    grep -E "state|hw_ptr" /proc/asound/card*/pcm0c/sub0/status 2>/dev/null \
        | sed 's/^/   alsa: /' | head -4
    [ "${peak:-0}" -gt 5 ]
}

BASELINE="$(capture_peak)"
echo "Baseline capture peak: ${BASELINE}"
if [ "${BASELINE:-0}" -gt 5 ]; then
    echo "Mic is already delivering audio — nothing to fix."
    exit 0
fi

if [ $# -ge 1 ]; then
    try_method "$1" && { echo "SUCCESS: ${1} revived the mic."; exit 0; }
    echo "FAILED: ${1} did not revive the mic."
    exit 1
fi

for m in portcycle uhubctl rebind authorized ioctl reenumerate; do
    if try_method "$m"; then
        echo "SUCCESS: '${m}' revived the mic."
        exit 0
    fi
done

echo "FAILED: no software reset revived the mic (peak still 0)."
echo
echo "Known result on this machine (2026-07, experimentally verified): the mic"
echo "firmware wedges when it is enumerated and then the xHCI controller resets"
echo "underneath it (= the BIOS->kernel handoff at every boot). Once wedged,"
echo "only real power loss clears it — and the ASM1074 hub claims per-port"
echo "power switching but never cuts VBUS, so no software reset works. Fixes:"
echo "  - replug the cable at the MIC end (immediate), or"
echo "  - in the ASUS BIOS: 'ErP Ready (S4+S5)' AND Fast Boot with"
echo "    'USB Support: Disabled' (try 'Partial' first) so the BIOS never"
echo "    enumerates the mic during POST — then the kernel's enumeration is"
echo "    the first one, same as a replug. Warm reboots still wedge it."
exit 1
