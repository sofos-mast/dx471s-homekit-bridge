# DX471S HomeKit bridge

A small, LAN-only bridge that brings a **2Easy / V-Tec DX471S** (a.k.a. DX-471, DVC DX471S, TD7) Wi‑Fi door intercom into **Apple HomeKit** — with locks, cameras, doorbell notifications and **two‑way audio** — without any cloud, and without reflashing the panel.

It talks the intercom's own LAN protocol (SIP over UDP + a small binary control channel) and exposes native HomeKit accessories via [HAP‑python](https://github.com/ikalchev/HAP-python). It runs on **macOS or Linux (Raspberry Pi)** from the same source.

> ⚠️ This is an independent, reverse‑engineered integration for interoperability with hardware you own. It is **not** affiliated with or endorsed by any manufacturer. No firmware is included or modified. Use at your own risk.

## Features

- Two door stations as HomeKit accessories: a **Lock** + a **Video Doorbell** each (e.g. "Door" / entrance and "Street Door").
- Doorbell ring → iPhone notification with live snapshot.
- Live H.264 video + **two‑way G.711 ↔ Opus audio** when you answer.
- Unlock each door relay from Home.
- Talk to the door **without a ring** (uses the panel's "app talk while monitoring" feature).
- 100% local: no internet, no cloud account, no vendor app required.

## Hardware

- Intercom panel: 2Easy/V‑Tec **DX471S** family — SoC **Anyka AK3918**, Linux, with telnet/FTP open on the LAN. Protocol‑compatible with the "DX482" family.
- A machine on the same LAN to host the bridge: a **Mac** or a **Raspberry Pi** (a Pi 3 is plenty).

## How it works

The panel registers (SIP) to whatever server IP is in its config and sends media to it. The bridge:

1. Accepts the panel's SIP registration and calls.
2. Re‑packages the panel's H.264 into HomeKit SRTP, and transcodes audio both ways
   (door **G.711 µ‑law** ↔ iPhone **Opus**). Opus uses **libopus** on Linux and **AudioToolbox** on macOS automatically.
3. Snapshots: H.264 → JPEG via **ffmpeg** (Linux) or a tiny Swift helper, `h264jpg` (macOS).
4. Sends the panel its binary control frames to open relays / enable talk.

## Setup

### 1. Point the intercom at the host

Back up the panel's `/mnt/nand1-2/Settings/sipcfg.cfg` (FTP, user `root`, empty password), then set its six server fields to `THIS_HOST_IP:5068` — see [`examples/sipcfg.example.cfg`](examples/sipcfg.example.cfg) and [`examples/point-device.sh`](examples/point-device.sh). **Reboot the panel** for it to take effect.

You'll also need, from the panel/your captures: the panel's IP, the **device account** and **phone account** ids, and a HomeKit **PIN** you choose (format `123‑45‑678`).

### 2a. Raspberry Pi / Linux

```bash
sudo apt install -y libopus0 ffmpeg rsync
python3 -m venv venv
venv/bin/pip install "HAP-python==5.0.0" cryptography
```

Edit `systemd/dx482-homekit.service` (user, paths, IPs, accounts, PIN), then:

```bash
sudo cp systemd/dx482-homekit.service /etc/systemd/system/
sudo systemctl enable --now dx482-homekit
journalctl -u dx482-homekit -f
```

Tip: reserve the host's IP in your router (static DHCP) so it never changes.

### 2b. macOS

```bash
python3 -m pip install --user "HAP-python==5.0.0" cryptography
# optional: compile the snapshot helper
swiftc -O h264jpg.swift -o h264jpg
```

Run it (or install `launchd/com.example.dx482-homekit.plist` with your paths/values):

```bash
python3 dx482_homekit.py --local-ip THIS_HOST_IP --device-ip INTERCOM_IP \
  --device-account DEVICE_ACCOUNT --phone-account PHONE_ACCOUNT --pin 123-45-678
```

Then add the accessories in the Home app with your PIN.

## Files

| Path | What |
|---|---|
| `dx482_homekit.py` | Main bridge: locks + cameras, HomeKit driver, CLI. |
| `dx482_doorbell.py` | Video doorbell accessory (ring, snapshot, live stream). |
| `dx482_audio.py` | Two‑way audio: G.711 ↔ Opus (libopus/AudioToolbox), SRTP. |
| `dx482/session.py` | SIP/RTP session with the panel. |
| `dx482/vdp.py` | The panel's binary control protocol (unlock / talk / light). |
| `dx482/srtp.py`, `dx482/h264.py` | SRTP sender; H.264 SPS parsing. |
| `systemd/`, `launchd/` | Service templates (Linux / macOS). |
| `examples/` | Sanitized `sipcfg` and a device‑pointing helper. |
| `h264jpg.swift` | macOS H.264→JPEG snapshot helper (source). |

Notes: the comments in the code are in Greek. Nothing here contains real credentials — fill in the placeholders with your own.
