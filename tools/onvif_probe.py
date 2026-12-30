#!/usr/bin/env python3
"""Probe a DX471S / 2easy panel's ONVIF service to see what actually works.

Read-only by default: it asks the panel questions (is ONVIF up? what services,
profiles, snapshot/stream URLs, relays?) and never changes anything. Triggering a
relay (which opens a door) happens only with the explicit --unlock flag.

Why: the firmware ships a large ONVIF/gSOAP surface (see docs/ONVIF.md), but the
image can't tell us whether it's enabled, what credentials it wants, or whether
GetStreamUri really serves the panel's own camera. This script answers that on a
real device, so we know if an ONVIF path is worth wiring into the bridge.

Usage:
    python3 -m venv onvif-test
    ./onvif-test/bin/pip install onvif-zeep
    ./onvif-test/bin/python tools/onvif_probe.py 192.168.1.50 -u admin -p admin

    # also download the snapshot and probe the RTSP stream (needs ffmpeg):
    ./onvif-test/bin/python tools/onvif_probe.py 192.168.1.50 -u admin -p admin --media

    # test a relay (THIS OPENS A DOOR — only when you're standing there):
    ./onvif-test/bin/python tools/onvif_probe.py 192.168.1.50 -u admin -p admin \
        --unlock --relay-token RelayOutputToken_1

Nothing is sent anywhere off your LAN. Credentials are only used to talk to the
panel; they are not printed or stored.
"""
from __future__ import annotations

import argparse
import os
import shutil
import subprocess
import sys
import urllib.request


def _hr(title: str) -> None:
    print(f"\n=== {title} ===")


def _try(label, fn):
    """Run fn(), print a one-line OK/FAIL, and return (ok, result)."""
    try:
        res = fn()
        print(f"  [OK]   {label}")
        return True, res
    except Exception as e:  # noqa: BLE001
        print(f"  [FAIL] {label}: {type(e).__name__}: {e}")
        return False, None


def _auth_url(uri: str, user: str, pwd: str) -> str:
    """Put credentials into an http(s) URL so a plain GET can fetch it."""
    if user and "://" in uri and "@" not in uri.split("://", 1)[1].split("/", 1)[0]:
        scheme, rest = uri.split("://", 1)
        return f"{scheme}://{user}:{pwd}@{rest}"
    return uri


def main() -> int:
    ap = argparse.ArgumentParser(description="Probe a DX471S panel's ONVIF service (read-only by default).")
    ap.add_argument("host", help="panel IP, e.g. 192.168.1.50")
    ap.add_argument("-u", "--user", default="admin", help="ONVIF username (default: admin)")
    ap.add_argument("-p", "--password", default="", help="ONVIF password (default: empty)")
    ap.add_argument("--port", type=int, default=80, help="ONVIF HTTP port (default: 80)")
    ap.add_argument("--media", action="store_true",
                    help="also download the snapshot and probe the RTSP stream (needs ffmpeg)")
    ap.add_argument("--out-dir", default=".", help="where to save the snapshot (with --media)")
    ap.add_argument("--unlock", action="store_true",
                    help="trigger a relay — THIS OPENS A DOOR. Requires --relay-token and a typed confirmation.")
    ap.add_argument("--relay-token", help="RelayOutputToken to switch with --unlock")
    args = ap.parse_args()

    try:
        from onvif import ONVIFCamera
    except ImportError:
        print("Missing dependency. Install it first, e.g.:")
        print("  python3 -m venv onvif-test && ./onvif-test/bin/pip install onvif-zeep")
        print("  then run this script with ./onvif-test/bin/python")
        return 2

    print(f"Probing ONVIF at {args.host}:{args.port} as user {args.user!r} (password hidden)")

    try:
        cam = ONVIFCamera(args.host, args.port, args.user, args.password)
    except Exception as e:  # noqa: BLE001
        print(f"\nCould not create ONVIF client: {type(e).__name__}: {e}")
        print("Is the IP/port right and ONVIF enabled on the panel?")
        return 1

    # ---- device service: is ONVIF alive at all? --------------------------------
    _hr("Device service")
    dev = cam.create_devicemgmt_service()
    ok_time, _ = _try("GetSystemDateAndTime (often works without auth -> ONVIF is up)",
                      dev.GetSystemDateAndTime)
    _try("GetDeviceInformation", dev.GetDeviceInformation)
    ok_services, services = _try("GetServices", lambda: dev.GetServices({"IncludeCapability": False}))
    if ok_services and services:
        print("  services advertised:")
        for s in services:
            print(f"    - {getattr(s, 'Namespace', s)}")

    if not ok_time and not ok_services:
        print("\nNo ONVIF answers. Either ONVIF is disabled on the panel, the port is wrong,")
        print("or the credentials are rejected. Try enabling ONVIF in the panel's installer")
        print("menu, or other credentials (admin/empty, admin/123456, the device account).")
        return 1

    # ---- media service: snapshot + stream --------------------------------------
    _hr("Media service (snapshot / stream)")
    snapshot_uri = stream_uri = None
    try:
        media = cam.create_media_service()
        ok_prof, profiles = _try("GetProfiles", media.GetProfiles)
        if ok_prof and profiles:
            for i, prof in enumerate(profiles):
                token = prof.token
                print(f"  profile[{i}] token = {token!r}")
                ok_s, snap = _try(f"  GetSnapshotUri[{i}]",
                                  lambda t=token: media.GetSnapshotUri({"ProfileToken": t}))
                if ok_s and snap:
                    snapshot_uri = snapshot_uri or snap.Uri
                    print(f"         snapshot: {snap.Uri}")
                ok_r, strm = _try(f"  GetStreamUri[{i}]",
                                  lambda t=token: media.GetStreamUri(
                                      {"StreamSetup": {"Stream": "RTP-Unicast",
                                                       "Transport": {"Protocol": "RTSP"}},
                                       "ProfileToken": t}))
                if ok_r and strm:
                    stream_uri = stream_uri or strm.Uri
                    print(f"         rtsp:     {strm.Uri}")
    except Exception as e:  # noqa: BLE001
        print(f"  [FAIL] media service: {type(e).__name__}: {e}")

    # ---- relays -----------------------------------------------------------------
    _hr("Device I/O (relays)")
    ok_relays, relays = _try("GetRelayOutputs", dev.GetRelayOutputs)
    if ok_relays and relays:
        for r in relays:
            print(f"    relay token = {getattr(r, 'token', r)!r}")

    # ---- optional: actually fetch the media ------------------------------------
    if args.media:
        _hr("Fetching media")
        if snapshot_uri:
            url = _auth_url(snapshot_uri, args.user, args.password)
            out = os.path.join(args.out_dir, "onvif_snapshot.jpg")
            try:
                with urllib.request.urlopen(url, timeout=10) as resp:  # noqa: S310
                    data = resp.read()
                with open(out, "wb") as f:
                    f.write(data)
                print(f"  [OK]   snapshot saved: {out} ({len(data)} bytes) — open it to check the picture")
            except Exception as e:  # noqa: BLE001
                print(f"  [FAIL] snapshot download: {type(e).__name__}: {e}")
        else:
            print("  (no snapshot URI to fetch)")

        if stream_uri:
            ffprobe = shutil.which("ffprobe")
            if ffprobe:
                url = _auth_url(stream_uri, args.user, args.password)
                try:
                    r = subprocess.run(
                        [ffprobe, "-v", "error", "-rtsp_transport", "tcp",
                         "-show_entries", "stream=codec_name,width,height",
                         "-of", "default=noprint_wrappers=1", url],
                        capture_output=True, text=True, timeout=20)
                    print(f"  [{'OK' if r.returncode == 0 else 'FAIL'}]   ffprobe rtsp:\n"
                          + "".join("      " + l + "\n" for l in (r.stdout or r.stderr).splitlines()))
                except Exception as e:  # noqa: BLE001
                    print(f"  [FAIL] ffprobe: {type(e).__name__}: {e}")
            else:
                print(f"  rtsp URI found; test it yourself: ffplay \"{stream_uri}\"  (or VLC)")
        else:
            print("  (no RTSP URI to probe)")

    # ---- optional: trigger a relay (opens a door!) -----------------------------
    if args.unlock:
        _hr("Relay trigger (opens a door)")
        if not args.relay_token:
            print("  --unlock needs --relay-token <token> (see the relay tokens listed above).")
            return 1
        print(f"  About to set relay {args.relay_token!r} active on {args.host}. THIS OPENS A DOOR.")
        if input("  Type YES to proceed: ").strip() != "YES":
            print("  cancelled.")
            return 0
        ok_u, _ = _try("SetRelayOutputState active",
                       lambda: dev.SetRelayOutputState(
                           {"RelayOutputToken": args.relay_token, "LogicalState": "active"}))
        if ok_u:
            print("  relay switched. Check whether the door relay actually clicked.")

    _hr("Summary")
    print(f"  ONVIF reachable : {'yes' if (ok_time or ok_services) else 'no'}")
    print(f"  snapshot URI    : {snapshot_uri or '-'}")
    print(f"  rtsp URI        : {stream_uri or '-'}")
    print(f"  relays          : {'listed above' if ok_relays else 'not reported'}")
    print("\nSend this output back (snapshot/rtsp URIs and whether they opened) to decide")
    print("if an ONVIF path is worth wiring into the bridge.")
    return 0


if __name__ == "__main__":
    sys.exit(main())
