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

- The ONVIF/RTSP code in the firmware is **primarily the client side**: the panel
  uses it to *pull* video from external Hikvision-style IP cameras (the
  `/Streaming/Channels/101` URL and most `onvif_*` symbols are that
  client/discovery path). A server is compiled in (`soap_bind`) but is **off** on
  this unit — so there is likely **no ONVIF/RTSP endpoint to pull video *from* the
  panel itself**. See [ONVIF.md](ONVIF.md) and [FIRMWARE.md](FIRMWARE.md).
- Only **telnet (23)** and **FTP (21)** are reachable — i.e. the panel's own Linux
  (Nuvoton **W55FA92**, confirming [FIRMWARE.md](FIRMWARE.md); the old `AK3918`
  note was wrong) is reachable for inspection.
- Practical takeaway: for live video and unlock, the **existing proprietary bridge
  path (SIP + proxy + `ctrl_unlock`) stays the correct approach** here. The local
  door relay is opened directly by the main CPU (`ioctl`), not via the STM32.

## Next step

A read-only telnet check (`ps`, `netstat -ltnp`, `/etc/inittab`, a `/mnt/nand`
listing, `grep -ri onvif /etc /mnt`) can confirm definitively whether any
onvif/rtsp/sip daemon exists or is merely not started. If it is absent or disabled
by design (as the client-side analysis suggests), keep using the proprietary
bridge path rather than trying to enable a server.

> Read-only probe of hardware the owner possesses, run with the owner present.
> No credentials, device IP, or firmware binaries are included in this repository.
