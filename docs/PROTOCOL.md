# DX471 control protocol — reference

Reverse-engineered from the panel's own application firmware (`DX471`, the
ARM/Linux binary shipped in the `847199` / `DX471V180` update, built **with
debug symbols**). This confirms, and extends, what `dx482/vdp.py` already
implements.

> Source: the firmware image only — nothing here was captured from a live
> panel. Byte layouts marked **(verified)** are read directly from the binary;
> items marked **(candidate)** are inferred from symbol names and still need a
> real device to confirm the exact wire bytes.

> Model note: this image is **DX471/Nuvoton**, while the installed panel is a
> sibling **DX470/Anyka** (see [FIRMWARE.md](FIRMWARE.md)). This LAN protocol is
> shared across the 2easy family: `dx482/vdp.py` implements it and the bridge
> works against the live DX470, which is the practical confirmation that the
> protocol below applies to both.

## Platform

- SoC: **Nuvoton W55FA92** (device nodes `/dev/w55fa92_264enc` / `_264dec`,
  ALSA `W55FA92_SPU`). The README currently says AK3918 — at least this
  firmware build is W55FA92.
- A second MCU (**STM32**) runs its own firmware `DT-IPG.bin` (relays / ring /
  buttons). It is referenced in `upgrade.ini` (`[STM32] fw=DT-IPG.bin`,
  `update=disable`) but is **not included** in this package.

## Media/control link

Same model the bridge already uses: panel registers over SIP (udp/5068), and
during a call it opens a TCP control link to the "proxy" (the bridge), logs in,
then exchanges control frames while pushing H.264 RTP.

### Frame header

All frames are little-endian and begin with a 6-byte header:

```
u16 cmd_type | u16 sid/flags | u16 sub_or_len | payload...
```

`GetVtkTcpCtrlCmdDataLen()` in the firmware is the authoritative frame-size
table. Decoded `cmd_type` → total length:

| cmd_type | meaning | length | notes |
|---|---|---|---|
| `0x1000` | — | 52 | |
| `0x1001` | — | 58 | |
| `0x1002` | **LOGIN** (device→proxy) | **84** | matches `vdp.CMD_LOGIN` ✓ |
| `0x1003` | **LOGIN OK** (proxy→device) | **90** | matches `vdp.login_ok()` ✓ |
| `0x1010` | **CONTROL** (proxy→device) | variable | sub-command, see below ✓ |
| `0x1011` | **CONTROL ACK** (device→proxy) | variable | `6 + [len@6]` |
| `0x1020`/`0x1021`/`0x1023`/`0x1030`/`0x1031` | misc | `[len@6/8] + k` | resource/IPC tables |
| `0x2000` | STATUS OK (proxy→device) | 8 | matches `vdp.CMD_STATUS_OK` ✓ |
| `0x4000` | device STATUS | 14 | device-initiated (bit `0x40`) ✓ |
| `0x4001` | device event | 16 | |

### CONTROL frames (`cmd_type = 0x1010`) — **verified**

Built by `send_VtkTcpCtrlReq(fd, ctrl_cmd, payload, payload_len)`:

```
10 10 | <sid u16> | <ctrl_cmd u16> | <payload[payload_len]>
```

(`vdp.ctrl()` sends `10 10 01 00` + sub + payload — i.e. sid = 1.)

Dispatched by `vtkTcpControlReq_Process()`:

| ctrl_cmd | firmware action | payload | bridge (`vdp.py`) |
|---|---|---|---|
| **1** | `tcpcode_Verify(1,…)` → `LinPhone_BeCalled_Start_Call` | `u16 relay index` | `ctrl_unlock()` ✓ |
| **2** | `recv_tcp_dtmf_process` (DTMF/monitor code) | ASCII `"<code>#"` | `ctrl_open_video()` ✓ |
| **3** | `tcpcode_Verify(0,…)` → `LinPhone_BeCalled_Start_Monitor` | ASCII `"<code>#"` | *(not used)* |
| **4** | `IfCallServerBusy` → `API_LocalMonitor_Common` / `API_CallServer_Common` | ASCII `"<code>#"` | `ctrl_app_talk()` ✓ |
| 5 / 6 | IPC list / switch | *(candidate)* | *(not used)* |
| **7** | light | `u16 index` | `ctrl_light()` ✓ |

### DTMF / monitor codes (`recv_tcp_dtmf_process`) — **verified**

The ASCII code (terminated by `#`, max ~20 chars) selects the action:

| code | action |
|---|---|
| `1#` | open **door / relay 1** (`API_CallServer_Common`, code `0x11`) |
| `2#` | open **door / relay 2** (`API_CallServer_Common`, +`0x10`) |
| `9#` | **talk while monitoring** (app-talk; what `ctrl_app_talk()` sends) |
| `<monCode>#` | start **monitor** (configurable, `Get_SipConfig_MonCode`, default `1000`) |

## Capabilities present in firmware but NOT in the bridge

Symbol names (`T` = code) that point to features the bridge does not expose yet.
All **candidate** — exact control path/bytes to be confirmed on a device:

- **Multiple relays / timed unlock** — `API_Relay_Timer`, `SetRelayOutputState`,
  config `Extension->DeviceIO->RelayOutputs=%d`. (Relay 2 is reachable today via
  the `2#` DTMF code above.)
- **Direct JPEG snapshot** — `API_linphonec_apply_snapshot_one_jpeg`,
  `API_JpegCaptureStart`. Could replace the ffmpeg/Swift H.264→JPEG step.
- **Speaker / mic volume** — `API_spk_volume_set/get`, `API_mic_volume_set/get`.
- **Local recording** — `API_RecordStart` / `API_RecordEnd` / `CreateRecording`.
- **Extra IP cameras (IPC)** — `IPC_MonRes_table.csv`, `Add_IPC_MonRes_Record`
  (control sub-commands 5/6).
- **Auto-unlock / auto-reboot** — `AutoUnlockSet`, `AutoRebootEnableSet`.
- **ONVIF server** — the panel answers ONVIF (`trt:GetSnapshotUri`,
  `tds:SetRelayOutputState`, `tds:SystemReboot`, `ns4:UnlockDoor`). A possible
  standards-based path for snapshot / stream / unlock, parallel to the
  proprietary link.

## config files of interest (in the update package)

- `io_data_table.csv` — key/value settings table (addr → value). Device
  identity lives at `0x1003` = `DX471`, firmware tag `a1.1` at `0x1005`.
- `sipcfg.cfg` — SIP accounts + the six server fields the bridge repoints.
- `config.vdr` — linphone RTP/codec config (H.264 video, G.711/G.722 audio).
