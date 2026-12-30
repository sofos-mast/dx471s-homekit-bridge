# Live probe results — the installed panel

This note records a **read-only** probe of the actual installed panel on the LAN,
run once with the owner present. It answers the first open question in
[ONVIF.md](ONVIF.md) ("Is ONVIF even enabled?"): on this unit, **not right now**.

> On the running panel, none of the ONVIF / RTSP / SIP ports are listening — only
> telnet and FTP are open. The services exist in the firmware but are disabled in
> the active runtime configuration.

## Method

Read-only; no media stream was opened; no unlock or reboot was issued:

- TCP connect scan of the relevant ports.
- Unauthenticated ONVIF `GetSystemDateAndTime` POST to
  `http://<panel-ip>/onvif/device_service`.
- RTSP `OPTIONS` to `:554`.

## Result

| Port | Service | State |
|---|---|---|
| 80 | ONVIF / HTTP | **closed** |
| 554 | RTSP | **closed** |
| 5060 | SIP | **closed** |
| 5069 | SIP (local, per `sipcfg.cfg`) | **closed** |
| 8080 / 28080 / 28081 | alt HTTP | **closed** |
| 23 | telnet | **open** |
| 21 | FTP | **open** |

- ONVIF `GetSystemDateAndTime` → connection refused (port 80 not listening).
- RTSP `OPTIONS` → no response.
- (The cloud analysis session separately tried two other candidate addresses;
  port 80 was refused on both — consistent with the above.)

## What this means

- The standards path mapped in [ONVIF.md](ONVIF.md) and the RTSP URL noted in
  [FIRMWARE.md](FIRMWARE.md) are **present in the firmware but not served** by this
  unit as configured. Connecting to them today simply fails.
- Only **telnet (23)** and **FTP (21)** are reachable — i.e. the panel's own Linux
  (Nuvoton **W55FA92**, confirming [FIRMWARE.md](FIRMWARE.md); the old `AK3918`
  note was wrong) is reachable for inspection and configuration.
- So enabling ONVIF/RTSP looks like a **runtime-configuration change on the
  device** (over the open telnet/FTP), **not** a reflash. It still touches the only
  working door unit, so treat it as a careful, reversible experiment.

## Next step

1. Log in over telnet/FTP and find what gates the `onvif` / `rtsp` / `sip` daemons
   (a start-up script, a config flag, or a service that must be launched).
2. If it can be started, re-run [`tools/onvif_probe.py`](../tools/onvif_probe.py)
   with valid credentials and confirm `GetStreamUri` actually streams.
3. Only then wire an ONVIF/RTSP path into the bridge.

> Read-only probe of hardware the owner possesses, run with the owner present.
> No credentials, device IP, or firmware binaries are included in this repository.
