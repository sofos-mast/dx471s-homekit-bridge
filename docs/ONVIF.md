# DX471 and ONVIF

The panel's `DX471` firmware is linked against **gSOAP 2.8** and carries a large
ONVIF surface. This note records what is in the image and what it would mean for
the bridge. It is **static analysis only** — nothing here was confirmed against a
running panel, and the presence of a gSOAP symbol does **not** prove the feature
is enabled, implemented end to end, or reachable without credentials.

> The bridge does not use ONVIF today. This is a map for possible future work,
> not a working integration.

## Live-unit finding — ONVIF is absent on the installed panel

> The rest of this file analyses the **DX471/Nuvoton** firmware image. The
> **installed panel is a different model — DX470 on Anyka** (see
> [PROBE-RESULTS.md](PROBE-RESULTS.md) and [FIRMWARE.md](FIRMWARE.md)). The ONVIF
> surface mapped below belongs to the DX471 image, **not** to the hardware on the
> wall.

A read-only probe of the actual panel (`192.168.1.138`) over its open FTP read the
boot chain and the app directory directly:

- Open ports: **telnet (23)** and **FTP (21)** only; 80 / 554 / 5060 / 5069 closed.
- Boot chain `rcS → rc.local → /usr/sbin/main.sh` starts only: `ftpd`, `telnetd`,
  the `DX470` app, and `videodoor -C`.
- `/mnt/nand1-1/App/` contains **no onvif / rtsp / httpd / boa / lighttpd / sip
  server binary** at all.

So on the installed DX470 there is **no ONVIF/RTSP server to enable** — it is not
merely switched off, the server component is not present. And even in the DX471
image, the ONVIF code is mostly the **client** side (see below). Conclusion for
both models: the bridge's existing proprietary path (SIP register + media proxy +
`ctrl_unlock`) is the correct and only working route; ONVIF is a dead end here.

## Two ONVIF roles in one binary

gSOAP generates both client stubs (`soap_call___*`) and server-side serializers
(`soap_serve` / `soap_default___*`). The binary has both, which fits the panel
playing **two** roles:

1. **ONVIF server** — exposes its own service at
   `http://<panel-ip>/onvif/device_service` (literal
   `http://%s/onvif/device_service`). This is the side a bridge would *consume*.
2. **ONVIF client** — pulls video from external IP cameras. Strings like
   `---------------Getting chanel %d rtsp url----------------`,
   `=== begin to receive rtsp streaming data ===`, and
   `Profiles[0] VideoSourceConfiguration->SourceToken:%s` line up with the "IPC"
   feature (`IPC_MonRes_table.csv`) — the panel acting as a client to other
   cameras.

Which operations the **server** side actually answers (vs. just being compiled
in) can only be told from a real device.

## Discovery, transport, auth

- **WS-Discovery**: `tdn:Hello` / `Bye` / `Probe`, `onvif://www.onvif.org/...`
  scopes — the panel can be discovered by multicast probe (device type likely
  `NetworkVideoTransmitter`).
- **Endpoint**: `http://<ip>/onvif/device_service` (gSOAP/2.8 HTTP server; TLS
  paths exist via `soap_ssl_accept` but are optional).
- **Auth**: WS-Security **UsernameToken** with `PasswordDigest` (or
  `PasswordText`), plus HTTP `WWW-Authenticate` / `HttpDigest`. User management
  ops exist (`tds:GetUsers`, `CreateUsers`, `SetUser`); default admin role name
  `Administrator`, user `admin`. **Credentials are required and unknown** —
  probably set on the panel / in its config, not guessable from the image.

## Operations relevant to the bridge (server handlers present)

Confirmed as compiled-in handlers (`soap_default___…` / `soap_call___…`):

| Operation | ONVIF service | Potential use for the bridge |
|---|---|---|
| `trt:GetSnapshotUri` | Media | An **HTTP JPEG snapshot URL** — could replace the ffmpeg/`h264jpg` step. |
| `trt:GetStreamUri` | Media | An **RTSP URL** for H.264 — a standard pull path vs. the SIP+proxy dance. |
| `tds:SetRelayOutputState` / `tmd:SetRelayOutputState` | Device | **Unlock** a relay over ONVIF. |
| `tds:GetRelayOutputs` | Device | Enumerate relays. |
| `tds:SystemReboot` | Device | Reboot the panel. |
| `ns4:UnlockDoor` / `LockDoor` / `DoubleLockDoor` / `BlockDoor` / `AccessDoor` | Access Control | Door control, incl. state/tamper/fault (`DoorPhysicalState`, `DoorTamperState`). |
| `tev:*` | Events | Could carry ring / door events, if wired. |

(PTZ `tptz:*`, imaging `timg:*`, recording `trc:/tse:*`, analytics `tan:/tad:*`
stubs also exist but look peripheral here.)

## Why this is attractive, and the catch

**Attractive:** `GetSnapshotUri` (HTTP JPEG) and `GetStreamUri` (RTSP) are the
two things the bridge works hardest for today — a standards path could simplify
snapshots and live video, and `SetRelayOutputState` / `UnlockDoor` are a clean
unlock. All are vendor-neutral.

**The catch — must be checked on a real panel first:**

1. **Is ONVIF even enabled?** Many of these panels ship it off, or only answer a
   subset (often just `GetSystemDateAndTime` / `GetCapabilities`).
2. **Credentials.** Needs a valid ONVIF user/password; unknown from the image.
3. **RTSP server.** `GetStreamUri` only helps if the panel actually runs the
   RTSP server for its own camera (the RTSP strings may be the *client* side for
   IPC cameras). Verify the returned URI really streams.
4. **Interplay with the call flow.** The proprietary path ties unlock/talk to an
   active SIP call; an ONVIF path may behave differently (e.g. no two-way audio).

## Suggested probe (when a device is available)

Use the ready-made script [`tools/onvif_probe.py`](../tools/onvif_probe.py)
(read-only by default):

```bash
python3 -m venv onvif-test && ./onvif-test/bin/pip install onvif-zeep
./onvif-test/bin/python tools/onvif_probe.py <panel-ip> -u admin -p <password> --media
```

It checks, in order:

1. `GetSystemDateAndTime` (usually no auth) → is ONVIF up?
2. `GetServices` → which services are real.
3. `GetProfiles` → `GetSnapshotUri` / `GetStreamUri`; with `--media` it also
   downloads the JPEG and probes the RTSP with ffprobe.
4. `GetRelayOutputs` → lists relays. Triggering one (`--unlock --relay-token …`)
   **opens a door** and is gated behind a typed confirmation.

Only after that would it be worth wiring any ONVIF path into the bridge.
