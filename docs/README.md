# Documentation index

Reference notes for the DX471S HomeKit bridge, mostly from reverse-engineering
the panel's own firmware. No firmware binaries are included in this repository.

| Document | What it covers |
|---|---|
| [PROTOCOL.md](PROTOCOL.md) | The panel's TCP control protocol: frame header and length table, CONTROL sub-commands (unlock / DTMF / monitor / talk / light), DTMF codes (`1#`/`2#`/`9#`/monCode). Confirms and extends `dx482/vdp.py`. |
| [FIRMWARE.md](FIRMWARE.md) | The vendor update package (`DX471V180` / `847199`): file layout, versions, the two processors (W55FA92 + STM32 over UART), config files, capability inventory, and the update mechanism. |
| [HARDWARE.md](HARDWARE.md) | This installation's layout: two entrance panels → two HomeKit stations (DS2 `0x35` / DS1 `0x34`), one door each on relay 1, and why the `--relay 1` default is correct. |
| [ONVIF.md](ONVIF.md) | The panel's gSOAP/ONVIF surface: server + client roles, discovery, auth, and the operations relevant to the bridge (`GetSnapshotUri`, `GetStreamUri`, `SetRelayOutputState`, `UnlockDoor`, `SystemReboot`) — with the caveats and a device probe plan. |
| [PROBE-RESULTS.md](PROBE-RESULTS.md) | A read-only probe of the actual installed panel: which ports/services are live (ONVIF/RTSP/SIP all closed; only telnet/FTP open) and what that means for enabling the standards path. |

Tooling: [`tools/onvif_probe.py`](../tools/onvif_probe.py) — a read-only ONVIF
probe for the panel (see [ONVIF.md](ONVIF.md) for how to run it).

See the top-level [README](../README.md) for setup and running the bridge.

> All of the above is static analysis of hardware the owner possesses, for
> interoperability. Items marked *candidate* still need confirmation on a real
> device before any code relies on them.
