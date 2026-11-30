#!/usr/bin/env bash
set -euo pipefail

if [[ $EUID -ne 0 || -z ${DISPLAY:-} ]]; then
    echo 'Run as root in an SSH session with X11 forwarding enabled.' >&2
    exit 1
fi

browser_user=margarine-browser
browser_home=/home/margarine-browser
runtime_dir="/run/user/$(id -u "$browser_user")"
cookie=$(xauth nlist "$DISPLAY")
if [[ -z $cookie ]]; then
    echo 'The SSH session has no X11 authorization record.' >&2
    exit 1
fi

runuser -u "$browser_user" -- mkdir -p "$browser_home/snap/chromium/common"
authority=$(runuser -u "$browser_user" -- mktemp "$browser_home/snap/chromium/common/Xauthority-youtube.XXXXXX")
trap 'rm -f "$authority"' EXIT
printf '%s\n' "$cookie" | runuser -u "$browser_user" -- xauth -f "$authority" nmerge -
systemd-run --quiet --wait --pipe --collect --uid="$browser_user" --property=PAMName=login \
    --setenv="HOME=$browser_home" --setenv="DISPLAY=$DISPLAY" --setenv="XAUTHORITY=$authority" \
    --setenv="XDG_RUNTIME_DIR=$runtime_dir" --setenv="DBUS_SESSION_BUS_ADDRESS=unix:path=$runtime_dir/bus" \
    /snap/bin/chromium --ozone-platform=x11 --disable-gpu --no-first-run https://www.youtube.com/
