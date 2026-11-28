# Deploying for unattended use

The target is a systemd Linux machine (written against the Debian/Ubuntu family)
with a webcam and microphone, usually a laptop left open and plugged in. Once
you leave, nobody can press a key or a power button, so everything below aims
for one outcome: after any failure, the machine comes back on its own and tells
you.

## 1. Install

```bash
git clone <this repo> && cd apartment-monitor
cp config.example.toml config.toml   # then edit: Telegram, heartbeat, tuning
deploy/install.sh
```

`install.sh` is safe to rerun (after `git pull`, or after editing the deploy
files). Run it as the user the monitor will run as; it uses sudo for the
system parts. `deploy/install.sh --skip-system` only reinstalls the service.

What it changes:

| Change | Why |
| --- | --- |
| Installs `ffmpeg`, `libportaudio2` | Encoding and microphone capture |
| Adds you to the `video` and `audio` groups | Camera and microphone access without an active desktop session |
| Masks `sleep`, `suspend`, `hibernate`, `hybrid-sleep` targets | Nothing can put the machine to sleep |
| `/etc/systemd/logind.conf.d/apartment-monitor.conf` | Ignore the lid switch and idle |
| `/etc/systemd/journald.conf.d/apartment-monitor.conf` | Keep logs across reboots, capped at 500 MB |
| `network-watchdog.timer` (root) | Restart the network after 5 min offline; reboot after 30 min (at most every 6 h) |
| `loginctl enable-linger` | User services run at boot, without a login |
| `~/.config/systemd/user/apartment-monitor.service` | The monitor itself |
| `~/.config/apartment-monitor/env` (mode 600) | Optional place for `TELEGRAM_BOT_TOKEN=...` |

The monitor runs as a *user* service so it can use your PipeWire or PulseAudio
session for the microphone. systemd restarts it 10 s after any exit, forever,
and kills and restarts it if the main loop stops responding for 2 minutes
(`WatchdogSec`). Tune the network watchdog in `/etc/default/network-watchdog`
(`RESTART_AFTER`, `REBOOT_AFTER`, `REBOOT_MIN_GAP`, `CHECK_HOSTS`).

## 2. Manual steps

These cannot be scripted reliably, and each one closes a way the machine could
stay down until someone visits.

- **Power on after power loss.** In the BIOS/UEFI setup, set "AC power recovery"
  (also called "restore on AC power loss" or "auto power on") to *On*. Without
  it, a power cut longer than the battery lasts leaves the machine off.
- **Boot without a prompt.** No BIOS password, no disk encryption passphrase at
  boot, and the bootloader should not wait on a menu.
- **Automatic desktop login.** Enable it in your desktop's user settings. Many
  systems only give the logged-in seat access to the microphone (and sometimes
  the camera), and some audio setups only start for an active session.
- **Battery care.** If the BIOS offers a charge limit (e.g. "primarily AC use"
  or a 60–80 % cap), enable it: a battery held at 100 % for weeks wears faster.
- **Screen.** Let the screen blank (desktop power settings, or `consoleblank=60`
  on the kernel command line without a desktop). Blanking is not suspending.
- **Updates.** Security updates are fine, but turn off automatic reboots
  (`Unattended-Upgrade::Automatic-Reboot "false";` with unattended-upgrades) and
  avoid kernel or driver upgrades while you are away; a new kernel is where a
  camera or Wi-Fi driver is most likely to break.
- **Clock.** Check `timedatectl` shows "System clock synchronized: yes". Clip
  names and alert times come from it.
- **Wi-Fi.** Prefer a wired connection. On Wi-Fi, make sure the connection is
  saved as available to all users and connects automatically, so it comes up
  at boot before anyone logs in.
- **Heartbeat.** Create a check on a push monitor (healthchecks.io has a free
  tier), put its ping URL in `[health] heartbeat_url`, and set its period to the
  heartbeat interval (5 min) with a grace period of 10 min or more. Have it
  alert you somewhere other than Telegram, such as email.

## 3. Verify before leaving

Do this with the machine where it will stay, at least a day before you go.

```bash
systemctl --user status apartment-monitor   # active (running)
journalctl --user -u apartment-monitor -f   # stats lines every minute
apartment-monitor -c config.toml check      # from the repo: camera, mic, heartbeat, power
```

Then make each failure happen once and confirm the alert reaches your phone:

1. Walk in front of the camera: photo, then clip.
2. Send `/status` and `/snapshot`.
3. Unplug the charger: "Power lost". Plug it back in: "Power restored".
4. Disconnect the network for ~5 minutes, trigger an event, reconnect: a
   "Connection restored" message, then the delayed alert.
5. `systemctl --user kill -s KILL apartment-monitor`: a new "Monitor started"
   within ~10 s.
6. Reboot (`sudo reboot`) and do not log in: "Monitor started" after boot.
7. Cut the power at the wall with the battery removed, or until the battery
   runs out, then restore it: the machine boots on its own (BIOS setting).
8. Pause the heartbeat check for 15 minutes (or stop the service): the push
   monitor alerts you.

## Troubleshooting

| Symptom | Look at |
| --- | --- |
| Service keeps restarting | `journalctl --user -u apartment-monitor -n 100` |
| "watchdog timeout" in the journal | The main loop hung; usually the camera driver. Check `dmesg` for USB/uvcvideo errors |
| No microphone | `apartment-monitor check`; is a desktop session logged in? `wpctl status` |
| Camera busy | Another program has `/dev/video0` open: `fuser /dev/video0` |
| Network watchdog actions | `journalctl -t network-watchdog` |
| Disk filling | `[retention]` settings; recordings are deleted oldest first |
