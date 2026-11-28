#!/usr/bin/env bash
# Network watchdog, run every minute by network-watchdog.timer (as root).
#
# Offline for RESTART_AFTER seconds: restart the network service (repeated at
# most every RESTART_AFTER). Offline for REBOOT_AFTER: reboot, but only if the
# machine has been up an hour and has not rebooted for this in REBOOT_MIN_GAP,
# so a network outage that no reboot can fix does not become a reboot loop.
#
# It never reboots a machine with an encrypted (LUKS) disk, which would wait at
# the passphrase prompt with nobody there to type it. Set
# ALLOW_ENCRYPTED_REBOOT=1 if the disk unlocks itself (e.g. with a TPM).
#
# Override any setting in /etc/default/network-watchdog.
set -u

RESTART_AFTER=${RESTART_AFTER:-300}
REBOOT_AFTER=${REBOOT_AFTER:-1800}
REBOOT_MIN_GAP=${REBOOT_MIN_GAP:-21600}
MIN_UPTIME=${MIN_UPTIME:-3600}
CHECK_HOSTS=${CHECK_HOSTS:-"1.1.1.1 8.8.8.8 9.9.9.9"}
ALLOW_ENCRYPTED_REBOOT=${ALLOW_ENCRYPTED_REBOOT:-0}

RUN_DIR=/run/network-watchdog          # cleared on boot
STATE_DIR=/var/lib/network-watchdog    # survives reboots
mkdir -p "$RUN_DIR" "$STATE_DIR"

log() { logger -t network-watchdog -- "$*"; echo "$*"; }

online() {
    local host
    for host in $CHECK_HOSTS; do
        ping -c 1 -W 5 "$host" >/dev/null 2>&1 && return 0
        # Some networks block ICMP; a TCP connection to port 443 also counts.
        timeout 5 bash -c "exec 3<>/dev/tcp/$host/443" 2>/dev/null && return 0
    done
    return 1
}

now=$(date +%s)
if online; then
    if [[ -f $RUN_DIR/down_since ]]; then
        log "back online after $(( now - $(cat "$RUN_DIR/down_since") ))s"
        rm -f "$RUN_DIR/down_since" "$RUN_DIR/last_restart"
    fi
    exit 0
fi

[[ -f $RUN_DIR/down_since ]] || echo "$now" > "$RUN_DIR/down_since"
down=$(( now - $(cat "$RUN_DIR/down_since") ))

encrypted() { lsblk -rno TYPE 2>/dev/null | grep -qx crypt; }

if (( down >= REBOOT_AFTER )) && { (( ALLOW_ENCRYPTED_REBOOT )) || ! encrypted; }; then
    uptime_s=$(cut -d. -f1 /proc/uptime)
    last_reboot=$(cat "$STATE_DIR/last_reboot" 2>/dev/null || echo 0)
    if (( uptime_s >= MIN_UPTIME && now - last_reboot >= REBOOT_MIN_GAP )); then
        log "offline for ${down}s; rebooting"
        echo "$now" > "$STATE_DIR/last_reboot"
        sync
        systemctl reboot
        exit 0
    fi
fi

if (( down >= RESTART_AFTER )); then
    last_restart=$(cat "$RUN_DIR/last_restart" 2>/dev/null || echo 0)
    if (( now - last_restart >= RESTART_AFTER )); then
        echo "$now" > "$RUN_DIR/last_restart"
        for svc in NetworkManager systemd-networkd wpa_supplicant; do
            if systemctl is-active --quiet "$svc"; then
                log "offline for ${down}s; restarting $svc"
                systemctl restart "$svc"
                exit 0
            fi
        done
        log "offline for ${down}s; no known network service to restart"
    fi
fi
exit 0
