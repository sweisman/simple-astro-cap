#!/usr/bin/env bash
#
# install-udev-rules.sh — generate and install udev rules for the supported cameras.
#
# Cameras are USB devices: without rules they are root-only, and QHY cameras additionally
# need firmware uploaded over USB every time they are plugged in. This script writes rules
# carrying this checkout's real absolute paths, so there is no "/path/to/..." to edit.
#
# The QHY rules are generated from QHYCCD's own 85-qhyccd.rules (shipped in their SDK and
# unpacked by fetch-deps.sh), which covers every QHY model rather than a hand-kept subset.
# Only the fxload path, the firmware path, and — if needed — the fxload argument syntax
# are rewritten.
#
# Usage:
#   sudo ./scripts/install-udev-rules.sh
#   ./scripts/install-udev-rules.sh --dry-run    # print the rules, install nothing
#   ./scripts/install-udev-rules.sh --build-fxload

set -euo pipefail

REPO_ROOT="$(cd "$(dirname "${BASH_SOURCE[0]}")/.." && pwd)"
CACHE_DIR="$REPO_ROOT/vendor-cache"
FIRMWARE_DIR="$REPO_ROOT/firmware/qhy"
BIN_DIR="$REPO_ROOT/bin"
RULES_DIR="/etc/udev/rules.d"

DRY_RUN=0
BUILD_FXLOAD=0

log()  { printf '\033[1;34m==>\033[0m %s\n' "$*" >&2; }
warn() { printf '\033[1;33m warn:\033[0m %s\n' "$*" >&2; }
die()  { printf '\033[1;31merror:\033[0m %s\n' "$*" >&2; exit 1; }

# udev splits the RUN+="..." command on whitespace and has no way to quote an argument,
# so a checkout path containing a space would silently become two arguments and firmware
# would never load. Catch that here rather than shipping rules that quietly never fire.
# '%' and '$' start udev's own substitutions (%k, $env{...}); in a path they make udev
# reject the whole RUN value as an "invalid substitution type" and ignore the rule.
case "$REPO_ROOT" in
    *[[:space:]]*|*'"'*|*'\'*|*'%'*|*'$'*)
        die "This checkout is at a path udev cannot express in a RUN+= command:
  $REPO_ROOT
It contains whitespace, a double quote, a backslash, '%' or '\$'. udev has no argument
quoting, so the generated firmware-load rules would silently never fire.
Move the checkout to a path without those characters and re-run."
        ;;
esac

# Escape a string for safe use as a sed replacement (delimiter '|', plus \ and &).
sed_escape_replacement() {
    printf '%s' "$1" | sed -e 's/[\\|&]/\\&/g'
}

while [[ $# -gt 0 ]]; do
    case "$1" in
        --dry-run)      DRY_RUN=1 ;;
        --build-fxload) BUILD_FXLOAD=1 ;;
        -h|--help)  # the leading comment block, and nothing after it
            awk 'NR == 1 { next } !/^#/ { exit } { sub(/^# ?/, ""); print }' "${BASH_SOURCE[0]}"
            exit 0 ;;
        *) die "Unknown option: $1 (try --help)" ;;
    esac
    shift
done

# ---------------------------------------------------------------------------
# Locate the QHY SDK unpacked by fetch-deps.sh
# ---------------------------------------------------------------------------
# Guarded: under pipefail, find on a missing vendor-cache/ (never fetched, or removed by
# fetch-deps.sh --clean-cache) would abort the script here without a word.
SDK_DIR=""
if [[ -d "$CACHE_DIR" ]]; then
    SDK_DIR="$(find "$CACHE_DIR" -maxdepth 1 -type d -name 'sdk_linux64_*' | sort -V | tail -1)"
fi

QHY_RULES_TEMPLATE=""
if [[ -n "$SDK_DIR" && -f "$SDK_DIR/etc/udev/rules.d/85-qhyccd.rules" ]]; then
    QHY_RULES_TEMPLATE="$SDK_DIR/etc/udev/rules.d/85-qhyccd.rules"
fi

# ---------------------------------------------------------------------------
# fxload discovery
#
# Two incompatible programs are both called "fxload":
#
#   ezusb  — David Brownell's original (GPLv2). Talks to usbfs directly.
#            Syntax: -t fx3 -I <firmware> -D $env{DEVNAME}
#            This is what QHY's own rules are written against, and what QHY ships
#            (with full source) in usr/local/fx3load/ of their SDK.
#
#   libusb — the modern libusb fork, packaged by most distros as "fxload" 1.x.
#            Syntax: -t fx3 -i <firmware> -p <bus>,<addr>   (there is no -D)
#
# Both support FX3. We detect which one we have and emit matching arguments.
# ---------------------------------------------------------------------------

# Echoes "ezusb" or "libusb" on stdout, or nothing if unusable.
classify_fxload() {
    local prog="$1" out
    out="$(LC_ALL=C "$prog" -h 2>&1 || true)"

    grep -q 'fx3' <<<"$out" || return 0          # no FX3 support — unusable for QHY5III

    if grep -qE '\-D[ ]+devpath|\[-D devpath\]' <<<"$out"; then
        echo ezusb
    elif grep -qE '\-p[ ]+<?bus' <<<"$out"; then
        echo libusb
    fi
}

build_fxload_from_sdk() {
    [[ -n "$SDK_DIR" && -f "$SDK_DIR/usr/local/fx3load/main.c" ]] \
        || die "No fx3load source in vendor-cache. Run ./scripts/fetch-deps.sh --qhy first."
    command -v cc >/dev/null || command -v gcc >/dev/null \
        || die "No C compiler found; install base-devel / build-essential."

    log "Building fxload from the QHY SDK's GPLv2 source (vendor-cache/.../fx3load)"
    local build="$CACHE_DIR/fx3load-build"
    rm -rf "$build"
    cp -a "$SDK_DIR/usr/local/fx3load" "$build"
    make -C "$build" clean >/dev/null 2>&1 || true
    make -C "$build" all >/dev/null || die "fxload build failed; run 'make -C $build' to see why."

    mkdir -p "$BIN_DIR"
    cp -a "$build/fxload" "$BIN_DIR/fxload"
    cp -a "$build/COPYING" "$BIN_DIR/fxload.COPYING"
    cp -a "$build/main.c" "$build/ezusb.c" "$build/ezusb.h" "$build/Makefile" "$BIN_DIR/" 2>/dev/null || true
    log "Built $BIN_DIR/fxload (source kept alongside it to satisfy GPLv2 §3)"
}

FXLOAD=""
FXLOAD_KIND=""

pick_fxload() {
    local candidates=("$BIN_DIR/fxload" /usr/sbin/fxload /sbin/fxload /usr/bin/fxload)
    local resolved
    resolved="$(command -v fxload 2>/dev/null || true)"
    [[ -n "$resolved" ]] && candidates+=("$resolved")

    # Prefer the ezusb variant: it is what QHY's rules target, and it needs no libusb
    # rescan inside a udev add event.
    local kind prog
    for want in ezusb libusb; do
        for prog in "${candidates[@]}"; do
            [[ -x "$prog" ]] || continue
            kind="$(classify_fxload "$prog")"
            if [[ "$kind" == "$want" ]]; then
                FXLOAD="$prog"; FXLOAD_KIND="$kind"; return 0
            fi
        done
    done
    return 1
}

if [[ $BUILD_FXLOAD -eq 1 ]]; then
    build_fxload_from_sdk
fi

if ! pick_fxload; then
    warn "No usable fxload found (need one that lists 'fx3' as a target type)."
    warn "Options:"
    warn "  1. Install your distro's package:  sudo pacman -S fxload   |   sudo apt install fxload"
    warn "  2. Build QHY's own copy:           ./scripts/install-udev-rules.sh --build-fxload"
    die "fxload is required for QHY cameras."
fi

log "Using fxload: $FXLOAD  (${FXLOAD_KIND} variant)"
if [[ "$FXLOAD_KIND" == "libusb" ]]; then
    warn "This is the libusb fxload, not the ezusb one QHY's rules assume."
    warn "Arguments will be rewritten (-I -> -i, -D \$env{DEVNAME} -> -p \$env{BUSNUM},\$env{DEVNUM})."
    warn "If firmware upload proves unreliable, re-run with --build-fxload."
fi

# ---------------------------------------------------------------------------
# Rule generation
# ---------------------------------------------------------------------------
STAGE="$(mktemp -d)"
trap 'rm -rf "$STAGE"' EXIT

HEADER="# Generated by simple-astro-cap scripts/install-udev-rules.sh
# Source checkout: $REPO_ROOT
# Do not edit by hand — re-run the script instead.
"

generate_qhy() {
    local out="$STAGE/85-qhyccd.rules"

    if [[ -z "$QHY_RULES_TEMPLATE" ]]; then
        warn "QHY SDK rules not found in vendor-cache — run ./scripts/fetch-deps.sh --qhy"
        warn "Skipping QHY rules."
        return 1
    fi
    [[ -d "$FIRMWARE_DIR" ]] \
        || die "No firmware at $FIRMWARE_DIR. Run ./scripts/fetch-deps.sh --qhy first."

    printf '%s\n' "$HEADER" > "$out"
    printf '%s\n\n' "# Derived from QHYCCD's own 85-qhyccd.rules (SDK $(basename "$SDK_DIR"))." >> "$out"

    # Rewrite the vendor's absolute paths to this checkout's. Both replacements are
    # escaped: a path containing & or | would otherwise corrupt the substitution.
    local fxload_esc firmware_esc
    fxload_esc="$(sed_escape_replacement "$FXLOAD")"
    firmware_esc="$(sed_escape_replacement "$FIRMWARE_DIR")"

    sed -e "s|/sbin/fxload|$fxload_esc|g" \
        -e "s|/lib/firmware/qhy|$firmware_esc|g" \
        "$QHY_RULES_TEMPLATE" >> "$out"

    if [[ "$FXLOAD_KIND" == "libusb" ]]; then
        # -I/-s take the same meaning but lowercase -i; -D has no equivalent, so address
        # the device by libusb bus/address, which udev provides as BUSNUM/DEVNUM.
        sed -i -e 's| -I | -i |g' \
               -e 's|-D \$env{DEVNAME}|-p $env{BUSNUM},$env{DEVNUM}|g' "$out"
    fi

    # Give QHY the same usbfs buffer bump the ASI rules get; QHY5III cameras at full
    # frame rate hit the 16 MB default just as hard.
    cat >> "$out" <<'EOF'

# ---- usbfs buffer (large frames at high frame rates) ----
ACTION=="add", ATTR{idVendor}=="1618", RUN+="/bin/sh -c '/bin/echo 200 >/sys/module/usbcore/parameters/usbfs_memory_mb'"
EOF

    # Sanity: every firmware the rules reference must actually exist.
    #
    # Pull the filename out of the fxload arguments themselves (the token after -i/-I for
    # the image, after -s for the second-stage loader) rather than grepping for the
    # firmware directory. Matching on the directory would treat the checkout path as a
    # regex, so a path containing '+', '(' or '[' silently matched nothing and this whole
    # check quietly passed. Argument position has no such trap.
    local missing=0 checked=0 fw
    while read -r fw; do
        checked=$((checked + 1))
        [[ -f "$fw" ]] || { warn "rule references missing firmware: $(basename "$fw")"; missing=$((missing + 1)); }
    done < <(awk '
        /fxload/ {
            for (i = 1; i < NF; i++)
                if ($i == "-i" || $i == "-I" || $i == "-s") {
                    f = $(i + 1); sub(/"$/, "", f); print f
                }
        }' "$out" | sort -u)

    [[ $checked -gt 0 ]] \
        || die "Could not extract any firmware path from the generated rules — refusing to
install rules that may be malformed. Please report this with your checkout path."
    [[ $missing -eq 0 ]] \
        || warn "$missing of $checked firmware file(s) referenced but not present (harmless if you don't own those models)"

    local n
    n="$(grep -c 'fxload' "$out")"
    log "QHY: $n firmware rules covering QHYCCD's full supported model list"
}

# TAG+="uaccess" grants the logged-in local user access via an ACL; it must be
# set before systemd's 73-seat-late.rules, hence the 70- prefix. MODE 0660
# keeps the device closed to other (e.g. remote/service) accounts.
generate_others() {
    printf '%s\n' "$HEADER" > "$STAGE/70-asi.rules"
    cat >> "$STAGE/70-asi.rules" <<'EOF'
ACTION=="add", ATTR{idVendor}=="03c3", RUN+="/bin/sh -c '/bin/echo 200 >/sys/module/usbcore/parameters/usbfs_memory_mb'"
SUBSYSTEMS=="usb", ATTR{idVendor}=="03c3", MODE="0660", TAG+="uaccess"
EOF

    printf '%s\n' "$HEADER" > "$STAGE/70-playerone.rules"
    cat >> "$STAGE/70-playerone.rules" <<'EOF'
ACTION=="add", ATTR{idVendor}=="a0a0", RUN+="/bin/sh -c '/bin/echo 200 >/sys/module/usbcore/parameters/usbfs_memory_mb'"
SUBSYSTEMS=="usb", ATTR{idVendor}=="a0a0", MODE="0660", TAG+="uaccess"
EOF

    # Touptek OEMs under many brands (Altair, Omegon, Bresser, Celestron, ...);
    # they all present the same vendor IDs.
    printf '%s\n' "$HEADER" > "$STAGE/70-touptek.rules"
    cat >> "$STAGE/70-touptek.rules" <<'EOF'
SUBSYSTEMS=="usb", ATTR{idVendor}=="0547", MODE="0660", TAG+="uaccess"
SUBSYSTEMS=="usb", ATTR{idVendor}=="04b4", MODE="0660", TAG+="uaccess"
EOF

    log "ASI / Player One / Touptek: permission rules generated"
}

generate_qhy || true
generate_others

# ---------------------------------------------------------------------------
# Install
# ---------------------------------------------------------------------------
if [[ $DRY_RUN -eq 1 ]]; then
    for f in "$STAGE"/*.rules; do
        printf '\n\033[1;32m----- %s -----\033[0m\n' "$(basename "$f")"
        cat "$f"
    done
    echo
    log "Dry run — nothing installed. Re-run with sudo to install into $RULES_DIR"
    exit 0
fi

[[ $EUID -eq 0 ]] || die "Installing into $RULES_DIR needs root. Re-run with sudo (or use --dry-run)."

for f in "$STAGE"/*.rules; do
    install -m 0644 "$f" "$RULES_DIR/$(basename "$f")"
    log "Installed $RULES_DIR/$(basename "$f")"
done

# Earlier versions installed world-writable (0666) rules as 99-*.rules.
for old in 99-asi.rules 99-playerone.rules 99-touptek.rules; do
    if [[ -f "$RULES_DIR/$old" ]]; then
        rm -f "$RULES_DIR/$old"
        log "Removed superseded $RULES_DIR/$old"
    fi
done

udevadm control --reload-rules
udevadm trigger

log "Done. Unplug and replug the camera, then: python run.py"
