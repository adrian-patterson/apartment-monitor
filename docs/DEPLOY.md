# Deploying for unattended use

The target is Pop!_OS (22.04 or 24.04) on a machine with a webcam and
microphone, usually a laptop left open and plugged in. Other Ubuntu/Debian-based
systemd distros should work with the same steps, minus the Pop!_OS-specific
notes. Once
you leave, nobody can press a key or a power button, so everything below aims
for one outcome: after any failure, the machine comes back on its own and tells
you.

## 1. Install

Install uv and git first, if they are not there yet:

```bash
sudo apt install -y git curl
curl -LsSf https://astral.sh/uv/install.sh | sh   # then open a new terminal
```

Then:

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
| `network-watchdog.timer` (root) | Restart the network after 5 min offline; reboot after 30 min (at most every 6 h, never on an encrypted disk) |
| `loginctl enable-linger` | User services run at boot, without a login |
| `~/.config/systemd/user/apartment-monitor.service` | The monitor itself |
| `~/.config/apartment-monitor/env` (mode 600) | Optional place for `TELEGRAM_BOT_TOKEN=...` |

The monitor runs as a *user* service so it can use your PipeWire or PulseAudio
session for the microphone. systemd restarts it 10 s after any exit, forever,
and kills and restarts it if the main loop stops responding for 2 minutes
(`WatchdogSec`). Tune the network watchdog in `/etc/default/network-watchdog`
(`RESTART_AFTER`, `REBOOT_AFTER`, `REBOOT_MIN_GAP`, `CHECK_HOSTS`,
`ALLOW_ENCRYPTED_REBOOT`).

## 2. Manual steps

These cannot be scripted reliably, and each one closes a way the machine could
stay down until someone visits.

- **Power on after power loss.** In the BIOS/UEFI setup, set "AC power recovery"
  (also called "restore on AC power loss" or "auto power on") to *On*. Without
  it, a power cut longer than the battery lasts leaves the machine off.
- **Boot without a prompt.** No BIOS password and no boot menu wait (Pop!_OS's
  systemd-boot does not wait unless you hold a key).
- **Disk encryption.** The Pop!_OS installer encrypts the disk by default, and
  `install.sh` warns if it is. An encrypted machine stops at the passphrase
  prompt after every reboot or power cut, so the monitor stays down until
  someone types it. The choices: reinstall without encryption; accept that a
  reboot or a power cut longer than the battery lasts means downtime (the
  heartbeat will tell you); or set up automatic unlocking (e.g. TPM2 with
  `systemd-cryptenroll`), then set `ALLOW_ENCRYPTED_REBOOT=1` in
  `/etc/default/network-watchdog`. With encryption, the network watchdog
  restarts the network but never reboots.
- **Automatic desktop login.** Settings → Users → Automatic Login (on COSMIC
  and on GNOME). Without a logged-in session the microphone may be unavailable,
  and PipeWire only starts for a session.
- **No automatic suspend.** Settings → Power: turn off automatic suspend on
  both AC and battery. The sleep targets are masked anyway; this stops the
  desktop from trying.
- **Battery care.** If the BIOS offers a charge limit (e.g. "primarily AC use"
  or a 60–80 % cap), enable it: a battery held at 100 % for weeks wears faster.
- **Screen.** Let the screen blank after a few minutes (Settings → Power, or
  Displays). Blanking is not suspending. Without a desktop, add
  `consoleblank=60` to the kernel command line: `sudo kernelstub -a consoleblank=60`.
- **Updates.** Install pending updates and reboot once *before* you leave, then
  turn off automatic updates in Pop!_Shop (or COSMIC Store) settings. A new
  kernel or driver is where a camera or Wi-Fi breaks, and Pop!_OS delivers
  kernel updates often. If unattended-upgrades is installed, make sure
  `/etc/apt/apt.conf.d/50unattended-upgrades` has
  `Unattended-Upgrade::Automatic-Reboot "false";`.
- **Clock.** Check `timedatectl` shows "System clock synchronized: yes". Clip
  names and alert times come from it.
- **Wi-Fi.** Prefer a wired connection. On Wi-Fi, make the connection
  available to all users and connect automatically, so it comes up at boot
  before anyone logs in: `nmcli connection show` to find its name, then
  `sudo nmcli connection modify "<name>" connection.permissions "" connection.autoconnect yes`.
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
6. Reboot (`sudo reboot`) and do not touch the keyboard: "Monitor started"
   after boot. If it waits for a disk passphrase, see "Disk encryption" above.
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
