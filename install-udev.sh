#!/usr/bin/env bash
# Installs udev rules that give the current user access to the Stream Deck
# and make the CPU RAPL energy counter readable (used for CPU power).
#
# Note: uses GROUP="users" (not uaccess) so it works without a logind seat.
# Usage:  ./install-udev.sh   (requires sudo password)
set -euo pipefail

RULE="/etc/udev/rules.d/40-streamdeck.rules"
RAPL_RULE="/etc/udev/rules.d/99-powercap-read.rules"
GROUP="users"   # device access group (add your user to it if different)

if [ "$(id -u)" -ne 0 ]; then
    echo "Re-running with sudo..."
    exec sudo bash "$0"
fi

TARGET_USER="${SUDO_USER:-}"
if [ -n "$TARGET_USER" ] && ! id -nG "$TARGET_USER" 2>/dev/null | tr ' ' '\n' | grep -qx "$GROUP"; then
    echo "warning: user '$TARGET_USER' is not in group '$GROUP'; add it and re-login:" >&2
    echo "  sudo usermod -aG $GROUP $TARGET_USER" >&2
fi

cat > "$RULE" <<EOF
# Elgato Stream Deck (all models, vid 0fd9) — access via group $GROUP
SUBSYSTEM=="usb", ATTRS{idVendor}=="0fd9", GROUP="$GROUP", MODE="0660"
KERNEL=="hidraw*", SUBSYSTEM=="hidraw", ATTRS{idVendor}=="0fd9", GROUP="$GROUP", MODE="0660"
EOF

# CPU power (RAPL): make the energy counter readable by group $GROUP
# (group-only 0440 read access avoids world-readable PLATYPUS side-channel exposure).
# Domains are discovered, not hardcoded: the package id differs per CPU.
: > "$RAPL_RULE"
for dir in /sys/class/powercap/intel-rapl:*; do
    [ -e "$dir/energy_uj" ] || continue
    name="$(cat "$dir/name" 2>/dev/null || true)"
    case "$name" in
        package*) ;;
        *) continue ;;            # skip sub-domains (core, uncore, dram...)
    esac
    kernel="$(basename "$dir")"
    cat >> "$RAPL_RULE" <<EOF
# $name — readable by group $GROUP (read-only, avoids world-readable PLATYPUS exposure)
ACTION=="add|change", KERNEL=="$kernel", SUBSYSTEM=="powercap", RUN+="/bin/chgrp $GROUP $dir/energy_uj", RUN+="/bin/chmod 440 $dir/energy_uj"
EOF
    chgrp "$GROUP" "$dir/energy_uj" 2>/dev/null || true
    chmod 440 "$dir/energy_uj" 2>/dev/null || true
    echo "RAPL: $dir/energy_uj readable by group $GROUP"
done

udevadm control --reload-rules
udevadm trigger --subsystem-match=usb --subsystem-match=hidraw --subsystem-match=powercap

echo "Rules installed: $RULE, $RAPL_RULE (group: $GROUP)"
echo "Check with:  lsusb -d 0fd9: && ls -l /dev/hidraw*"
echo "If the deck is still not accessible, unplug and replug it."
