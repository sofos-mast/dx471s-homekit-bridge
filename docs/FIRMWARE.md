# DX471 firmware package — reference

Notes on the official `847199` / `DX471V180` update image, from static analysis
only (no device was involved). Companion to [`PROTOCOL.md`](PROTOCOL.md), which
covers the TCP control protocol the bridge speaks.

> **No firmware binaries are committed to this repo.** This file only describes
> what the vendor image contains, for interoperability work. Flashing it, or the
> STM32 image, is out of scope and risky — see the warnings below.

> ⚠️ **This firmware image is a SIBLING model, not the installed unit.**
> A read-only inspection of the actual device on the LAN (see
> [PROBE-RESULTS.md](PROBE-RESULTS.md)) showed it is the **DX471S indoor monitor**
> (`DX-IM`, 7" "TD7") running app **`DX470-a1.2` on an Anyka AK376x** SoC (Anyka
> SDK V1.04.05, `arm-anykav500` toolchain, kernel 4.4.192, WiFi `rtl8189ftv`, app
> at `/mnt/nand1-1/App/DX470`). The image analysed here is **DX471 on Nuvoton
> N32926** — a different hardware revision/SoC of the same DX471S product.
> So the top-level README's *Anyka* family is **correct for the installed unit**
> (observed part is AK376x).
> Everything below describes the **DX471/Nuvoton image**; SoC-specific details
> (the relay `ioctl`, the STM32 UART frame, N32926 devices) are **not confirmed on
> the DX470/Anyka unit** and may differ. What is shared across the family — and
> confirmed working on the live DX470 by the bridge itself — is the **LAN control
> protocol** in [PROTOCOL.md](PROTOCOL.md). **Do not flash this image onto the
> DX470 — different SoC, it would brick the panel.**

## Package layout

```
847199.zip
└─ DX471V180/
   ├─ upgrade.ini                 ← update manifest (device type, versions, parser)
   └─ firmware/
      ├─ DX471                     ← main application (ARM/Linux ELF)
      ├─ assis_process             ← helper daemon (ELF, dynamically linked)
      ├─ ftpclient                 ← helper (ELF, stripped)
      ├─ videodoor.bin             ← romfs image (app resources: sounds, share/)
      ├─ lib_romfs.bin             ← romfs image (libraries / UI assets, ~13 MB)
      ├─ io_data_table.csv         ← settings table (addr → value), current
      ├─ io_data_default_table.csv ← settings table, factory defaults (identical here)
      ├─ sipcfg.cfg / sipcfg_default.cfg  ← SIP accounts + server fields
      ├─ config.vdr                ← linphone RTP/codec config
      ├─ language.ini / Menu_language_French_Gates.csv  ← UI language
      └─ SwUpgrade.ini             ← app code tag (847106)
```

## Identity / versions

| Where | Value |
|---|---|
| `upgrade.ini` → device type | `DX471` |
| `upgrade.ini` → firmware ver | `V1.2.0` |
| folder name | `DX471V180` (i.e. V1.8.0) |
| `SwUpgrade.ini` app code | `847106` (binary also carries `847100`/`847199`) |
| `io_data_table` `0x1003` | `DX471` (model) |
| `io_data_table` `0x1005` | `a1.1` (hw/variant tag) |

## Two processors

The product is **two chips**, which matters for what the bridge can and cannot
reach:

1. **Main SoC — Nuvoton N32926 (W55FA92 family, ARM926 / ARMv5TE)** runs Linux
   and the `DX471` application: video (H.264 via `/dev/w55fa92_264enc` /
   `_264dec`), audio (ALSA `W55FA92_SPU`), SIP/network, the on-screen UI,
   telnet/FTP. **This is what the bridge talks to over the network.** Evidence:
   build tree `/home/lzh/workspace/n32926-share/...`, FFmpeg `--enable-armv5te`,
   "N32926UxDN FAVC Codec IPCore".
   - Toolchain: GCC 4.2.1, statically linked, **built with debug symbols** —
     which is why the protocol could be mapped precisely.
   - **SoC note:** this *image* is Nuvoton **N32926**. That does **not** contradict
     the README's *Anyka AK3918* — the README describes the **installed DX470**,
     which really is Anyka (confirmed live). Two different models; see the box at
     the top of this file.

2. **Co-processor — STM32** runs its own firmware `DT-IPG.bin` and handles the
   physical I/O: relays (locks), the call/ring button, power, likely the RS-485
   bus to indoor monitors. The two chips talk over a **UART** (`/dev/ttyS0`,
   code in `vdp_uart.c`: `start_serial_task`, `api_uart_send_pack`,
   `api_uart_recv_callback`, `UartRecvGetSnRsp`).

### Door relay vs. STM32 — how unlock actually works

_(This describes the **DX471/Nuvoton image**. The installed DX470/Anyka unit was
not disassembled; its relay wiring may differ. The behaviour the bridge relies on
— network `ctrl_unlock` fires the door — holds on both.)_

Confirmed by disassembly (not the earlier assumption): the **local door relay is
driven directly by the main CPU**, not by the STM32.

- `Relay_Open_Timer()` → `ioctl(hal_fd, 0x40044714, &state)` (see
  `obj_Relay_State.c`), with an auto-off timer (`API_Relay_Timer` / `relayTiming`;
  `Relay_Close()` switches it back with another `ioctl`).
- So unlock end to end is:

  ```
  iPhone → bridge → (TCP control 0x1010, ctrl_cmd=1, relay u16) → main CPU → ioctl → relay
  ```

  No UART/STM32 command is involved in opening the door.

The **STM32 co-processor** (UART `/dev/ttyS0`, RS485) handles other things: clock
sync (`UART_TYPE_LOCAL_TIME_UPDATE`), buttons, serial-number read
(`UartRecvGetSnRsp`), and the RS485 bus to indoor monitors. Remote unlock of
*other* DT devices goes over UDP (`Send_UnlockCmd_VtkUnicast` →
`api_udp_c5_ipc_send_data`), again not UART.

**STM32 UART frame format** (`api_uart_send_pack` → `vdp_uart_send_data` → ttyS0):

```
0x02 | (len+1) | type | payload[len] | checksum | 0x03        (total len+5 bytes)
checksum = (Σ payload[0..len-1] + type) & 0xFF                 (UartCheckSum)
STX = 0x02, ETX = 0x03.  e.g. type = UART_TYPE_LOCAL_TIME_UPDATE
```

## Config files of interest

### `sipcfg.cfg` — vendor cloud defaults (placeholders, no real creds)

```
[server]    = vdpconnect.com:5068          [serverIp] = 47.91.88.33:5068
[account]   = testid    [password] = 12345  [monCode] = 1000  [callCode] = 2000
[VTK_AUTO_REG_SERVER_IP0..2] = 47.74.84.120 / 2easyip.cn / vdpconnect.com
```

These six server fields are exactly what `examples/point-device.sh` rewrites to
the bridge host. `monCode`/`callCode` are the monitor/call account codes.

### `config.vdr` — linphone media

H.264 video (`profile-level-id=42001F`, packetization-mode=1), audio G.722/G.711,
RTP ports audio 7078 / video 9078, SIP port 5069 — consistent with the bridge's
`sdp_offer()`.

## Capabilities inventory (from `DX471` symbols/strings)

What the firmware can do. Items the bridge already uses are marked; the rest are
candidates for future work (see `PROTOCOL.md` for which have a known wire path).

**Proprietary control link** — used by the bridge: unlock, DTMF/monitor, talk,
light. Present but unused: multi-relay + timed relay (`API_Relay_Timer`,
`RelayOutputs=%d`), direct JPEG snapshot (`apply_snapshot_one_jpeg`,
`API_JpegCaptureStart`, `StopJpgPush`), speaker/mic volume
(`API_spk_volume_set/get`, `API_mic_volume_set/get`), local recording
(`API_RecordStart/End`), extra IP cameras (`IPC_MonRes_table.csv`,
`Add_IPC_MonRes_Record`), auto-unlock / auto-reboot.

**ONVIF server** — the panel also answers ONVIF, which the bridge ignores
entirely. Notable: a full **Access Control** service (`ns4:` = door control):

- Door control: `AccessDoor`, `LockDoor`, `DoubleLockDoor`, `BlockDoor`,
  `LockDownDoor` / `LockDownReleaseDoor`, `GetDoorState`, `GetDoorInfoList`.
- State / safety: `DoorPhysicalState`, `DoorAlarmState`, `DoorTamperState`,
  `DoorFaultState`.
- Device / media: `tds:SystemReboot`, `tds:SetRelayOutputState`,
  `tds:GetRelayOutputs`, `trt:GetSnapshotUri`, serial pass-through
  (`tmd:SendReceiveSerialCommand`), recording search (`trc:` / `tse:`).

ONVIF could be a cleaner, standards-based path for snapshot / relay / reboot
than the proprietary link — worth probing on a real device before relying on it.

## Firmware update mechanism (informational — not used by the bridge)

`upgrade.ini` drives the on-device updater:

- `[FIREWARE PARSER]` maps each file to its flash location (`DX471` etc. →
  `\mnt\nand1-1\…`, config/tables → `\mnt\nand1-2\…`).
- `[FIREWARE RESET] ENABLE=1` resets settings on update.
- `[STM32] fw=DT-IPG.bin update=disable` — the panel *can* reflash the STM32
  during an update, but here it is **disabled** and `DT-IPG.bin` is **not
  included** (firmware logs `have no stm32fw`). Handled by `Load_Stm32UpdateItems`.

> ⚠️ The bridge never needs to flash anything. Reflashing the main app or
> especially the STM32 co-processor risks bricking the door-opening hardware and
> is not recoverable without JTAG/SWD. The vendor ships the STM32 update
> disabled for the same reason.
