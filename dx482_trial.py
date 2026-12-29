#!/usr/bin/env python3
"""Δοκιμή θυροτηλεφώνου DX471S: εγγραφή, κλήση, βίντεο. Δεν ανοίγει την πόρτα, εκτός αν δοθεί --unlock."""
import argparse
import asyncio
import logging
import os
import shutil
import subprocess
import sys
import time

HERE = os.path.dirname(os.path.abspath(__file__))
sys.path.insert(0, HERE)
from dx482.session import DX482Session  # noqa: E402


def say(msg):
    print(time.strftime("%H:%M:%S"), msg, flush=True)


async def capture(port, path, stop):
    reader, writer = await asyncio.open_connection("127.0.0.1", port)
    total = 0
    with open(path, "wb") as f:
        while not stop.is_set():
            try:
                chunk = await asyncio.wait_for(reader.read(65536), 0.5)
            except asyncio.TimeoutError:
                continue
            if not chunk:
                break
            f.write(chunk)
            total += len(chunk)
    writer.close()
    return total


async def main(args):
    logging.basicConfig(
        level=logging.DEBUG,
        filename=os.path.join(HERE, "trial.log"),
        filemode="w",
        format="%(asctime)s %(name)s %(message)s",
    )

    def on_event(event, data):
        say(f"   [συμβάν] {event}: {data}")

    s = DX482Session(
        local_ip=args.local_ip,
        device_ip=args.device_ip,
        device_user=args.device_account,
        phone_user=args.phone_account,
        mon_code=args.mon_code,
        sip_port=args.sip_port,
        device_sip_port=int(args.ports.split(",")[0]),
        on_event=on_event,
    )
    await s.start()
    say(f"Ακούω στο {args.local_ip} (UDP {args.sip_port}, TCP 8850, UDP 30000/30002).")
    say(f"Περιμένω το θυροτηλέφωνο να εγγραφεί (μέχρι {args.wait} δευτερόλεπτα)...")
    t0 = time.time()
    while s.registered_at is None and time.time() - t0 < args.wait:
        await asyncio.sleep(0.5)
    if s.registered_at is None:
        say("ΑΠΟΤΥΧΙΑ: το θυροτηλέφωνο δεν εγγράφηκε. Δεν ήρθε κανένα REGISTER από το " + args.device_ip)
        await s.stop()
        return 2
    say("ΕΠΙΤΥΧΙΑ: το θυροτηλέφωνο εγγράφηκε στο MacBook.")
    if args.register_only:
        await s.stop()
        return 0

    h264_path = os.path.join(HERE, "capture.h264")
    cport, _ = await s.add_consumer()
    stop = asyncio.Event()
    cap_task = asyncio.ensure_future(capture(cport, h264_path, stop))
    await asyncio.sleep(0.2)

    got = False
    for port in args.ports.split(","):
        s.device_sip_port = int(port)
        say(f"Καλώ το θυροτηλέφωνο στην πόρτα {port} και ζητώ βίντεο...")
        before = s.rtp_video_packets
        try:
            await asyncio.wait_for(s.start_video(), 30)
        except Exception as e:  # noqa: BLE001
            say(f"   δεν πέτυχε στην πόρτα {port}: {type(e).__name__}: {e}")
            continue
        say("   η εντολή για βίντεο έγινε δεκτή. Περιμένω εικόνα...")
        t1 = time.time()
        while s.rtp_video_packets == before and time.time() - t1 < 12:
            await asyncio.sleep(0.3)
        if s.rtp_video_packets > before:
            await asyncio.sleep(args.seconds)
            got = True
            say(f"ΕΠΙΤΥΧΙΑ: ήρθαν {s.rtp_video_packets - before} πακέτα βίντεο. Ανάλυση: {s.video_resolution}")
            break
        say(f"   η εντολή έγινε δεκτή αλλά δεν ήρθε εικόνα (πόρτα {port}).")

    if got and args.unlock:
        say(f"Στέλνω εντολή ανοίγματος πόρτας (relay {args.relay})...")
        try:
            await s.unlock(args.relay)
            say("   η εντολή ανοίγματος έγινε δεκτή από το θυροτηλέφωνο.")
        except Exception as e:  # noqa: BLE001
            say(f"   αποτυχία ανοίγματος: {type(e).__name__}: {e}")

    stop.set()
    total = await cap_task
    await s.hangup()
    await s.stop()

    say(f"Αποθηκεύτηκαν {total} bytes βίντεο στο capture.h264")
    ff = shutil.which("ffmpeg")
    if got and total and ff:
        jpg = os.path.join(HERE, "snapshot.jpg")
        r = subprocess.run(
            [ff, "-y", "-loglevel", "error", "-f", "h264", "-i", h264_path, "-frames:v", "1", jpg],
            capture_output=True, text=True,
        )
        if os.path.exists(jpg):
            say("Φωτογραφία από την πόρτα: " + jpg)
        else:
            say("Δεν βγήκε φωτογραφία: " + r.stderr[:200])
    elif got and not ff:
        say("Δεν υπάρχει ffmpeg στο MacBook, άρα δεν βγαίνει φωτογραφία ακόμα (δεν είναι πρόβλημα).")
    return 0 if got else 3


if __name__ == "__main__":
    p = argparse.ArgumentParser()
    p.add_argument("--local-ip", required=True)
    p.add_argument("--device-ip", required=True)
    p.add_argument("--device-account", required=True)
    p.add_argument("--phone-account", required=True)
    p.add_argument("--mon-code", default="0x34")
    p.add_argument("--sip-port", type=int, default=5068)
    p.add_argument("--ports", default="5069,5068", help="πόρτες SIP του θυροτηλεφώνου που δοκιμάζονται")
    p.add_argument("--wait", type=int, default=120)
    p.add_argument("--seconds", type=float, default=4)
    p.add_argument("--register-only", action="store_true")
    p.add_argument("--unlock", action="store_true"); p.add_argument("--relay", type=int, default=1)
    sys.exit(asyncio.run(main(p.parse_args())))
