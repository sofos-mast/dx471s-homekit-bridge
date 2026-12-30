"""Μικρό HTTP API μέσα στη γέφυρα: ζωντανή εικόνα (MJPEG) + άνοιγμα, για την εφαρμογή «Εικονικό Πάνελ».

Χωρίς εξαρτήσεις — ακούει στο ΙΔΙΟ asyncio loop με τη γέφυρα και περνά ΚΑΘΕ πρόσβαση
κάμερας/ανοίγματος από τον ασφαλή Opener (ποτέ απευθείας switch -> δεν κολλάει το πάνελ).

Endpoints (μόνο στο τοπικό δίκτυο):
  GET  /status            -> JSON: registered / ringing / live camera
  GET  /snapshot/DS1.jpg  -> μία φρέσκια φωτογραφία (ανοίγει την κάμερα για λίγο)
  GET  /live/DS1          -> multipart MJPEG, ζωντανή εικόνα όσο μένει ανοιχτός ο browser
  POST /unlock/DS1        -> άνοιγμα ρελέ (ίδιο μονοπάτι με το HomeKit)
  POST /unlock/both       -> συνειδητά ανοίγει ΚΑΙ ΤΙΣ ΔΥΟ: Δρόμος, μετά ~4δευτ Είσοδος
  (DS2 αντίστοιχα)  ·  OPTIONS σε όλα -> CORS preflight
"""
from __future__ import annotations

import asyncio
import base64
import hashlib
import json
import time

MJPEG_CMD = ["ffmpeg", "-hide_banner", "-loglevel", "error", "-f", "h264",
             "-i", "pipe:0", "-f", "mjpeg", "-q:v", "5", "pipe:1"]

LIVE_MAX = 180.0      # δευτερόλεπτα ζωντανής εικόνας ανά άνοιγμα (μετά κλείνει μόνο του)
LIVE_FPS = 2.5        # καρέ/δευτ. για το MJPEG (ελαφρύ για το Pi)
RENEW_MAX = 8         # το πάνελ κόβει την κλήση στα ~35": τόσες φορές ξανακαλούμε
BOTH_GAP = 4.0        # «άνοιγμα & των δύο»: παύση μετά τον Δρόμο πριν ανοίξουμε την Είσοδο
CORS = {"Access-Control-Allow-Origin": "*",
        "Access-Control-Allow-Methods": "GET, POST, OPTIONS",
        "Access-Control-Allow-Headers": "*"}


def nal_annexb(p: bytes) -> bytes:
    """Ένα NAL (RFC 6184) -> Annex-B bytes. Ίδια λογική με το VideoTap.annexb()."""
    t = p[0] & 31
    if 1 <= t <= 23:
        return b"\x00\x00\x00\x01" + p
    if t == 24:  # STAP-A
        out, j = b"", 1
        while j + 2 <= len(p):
            n = int.from_bytes(p[j:j + 2], "big")
            out += b"\x00\x00\x00\x01" + p[j + 2:j + 2 + n]
            j += 2 + n
        return out
    if t == 28 and len(p) > 2:  # FU-A
        if p[1] & 0x80:
            return b"\x00\x00\x00\x01" + bytes([(p[0] & 0xE0) | (p[1] & 31)]) + p[2:]
        return p[2:]
    return b""


WS_GUID = "258EAFA5-E914-47DA-95CA-C5AB0DC85B11"


def ws_frame(payload: bytes) -> bytes:
    """Server->client δυαδικό WebSocket frame (χωρίς mask, RFC 6455)."""
    n = len(payload)
    if n < 126:
        hdr = bytes([0x82, n])
    elif n < 65536:
        hdr = bytes([0x82, 126]) + n.to_bytes(2, "big")
    else:
        hdr = bytes([0x82, 127]) + n.to_bytes(8, "big")
    return hdr + payload


class WebAPI:
    def __init__(self, opener, tap, stations, ip, port=8870, say=print):
        self.opener, self.tap, self.ip, self.port, self.say = opener, tap, ip, port, say
        # Όνομα URL ("DS1"/"DS2") -> Station, από το πρώτο κομμάτι του station.name
        self.by_name = {st.name.split()[0].upper(): st for st in stations}
        self._server = None
        self._live_lock = asyncio.Lock()   # μία ζωντανή προβολή τη φορά

    async def start(self):
        self._server = await asyncio.start_server(self._client, self.ip, self.port)

    async def stop(self):
        if self._server:
            self._server.close()
            try:
                await self._server.wait_closed()
            except Exception:  # noqa: BLE001
                pass

    # ------------------------------------------------------------------ HTTP
    async def _client(self, reader, writer):
        try:
            line = await asyncio.wait_for(reader.readline(), 10)
            if not line:
                return
            try:
                method, path, _ = line.decode("latin1").split(" ", 2)
            except ValueError:
                return
            headers = {}
            while True:
                h = await asyncio.wait_for(reader.readline(), 10)
                if h in (b"\r\n", b"\n", b""):
                    break
                try:
                    k, v = h.decode("latin1").split(":", 1)
                    headers[k.strip().lower()] = v.strip()
                except ValueError:
                    pass
            clean = path.split("?", 1)[0]
            if headers.get("upgrade", "").lower() == "websocket" and clean.startswith("/ws/"):
                await self._ws(reader, writer, clean, headers)
            else:
                await self._route(method.upper(), clean, writer)
        except (asyncio.TimeoutError, ConnectionError, OSError):
            pass
        finally:
            try:
                writer.close()
            except Exception:  # noqa: BLE001
                pass

    async def _route(self, method, path, writer):
        if method == "OPTIONS":
            return await self._head(writer, 204, "No Content", {**CORS, "Content-Length": "0"})
        if path == "/status":
            return await self._status(writer)
        if path == "/unlock/both" and method == "POST":
            return await self._unlock_both(writer)
        parts = path.strip("/").split("/")
        if len(parts) == 2 and parts[0] in ("snapshot", "live", "unlock"):
            name = parts[1].split(".")[0].upper()      # DS1.jpg -> DS1
            st = self.by_name.get(name)
            if not st:
                return await self._json(writer, {"error": "unknown camera"}, 404)
            if parts[0] == "unlock" and method == "POST":
                return await self._unlock(writer, st)
            if parts[0] == "snapshot" and method == "GET":
                return await self._snapshot(writer, st)
            if parts[0] == "live" and method == "GET":
                return await self._live(writer, st)
        return await self._json(writer, {"error": "not found"}, 404)

    async def _head(self, writer, code, reason, headers):
        out = f"HTTP/1.0 {code} {reason}\r\n"
        for k, v in headers.items():
            out += f"{k}: {v}\r\n"
        out += "\r\n"
        writer.write(out.encode("latin1"))
        await writer.drain()

    async def _json(self, writer, obj, code=200):
        body = json.dumps(obj).encode()
        await self._head(writer, code, "OK", {**CORS, "Content-Type": "application/json",
                                              "Content-Length": str(len(body))})
        writer.write(body)
        await writer.drain()

    # ------------------------------------------------------------------ actions
    async def _status(self, writer):
        s = self.opener.session
        code = s.live_code
        cam = next((n for n, st in self.by_name.items() if st.code == code), None)
        await self._json(writer, {
            "registered": s.registered_at is not None,
            "ringing": bool(s.ringing),
            "live": cam,
        })

    async def _unlock(self, writer, st):
        self.say(f"[API] αίτημα ανοίγματος {st.name}")
        try:
            ok = await self.opener.open_door(st, unlock=True)
        except Exception as e:  # noqa: BLE001
            self.say(f"[API] σφάλμα ανοίγματος: {type(e).__name__}: {e}")
            ok = False
        await self._json(writer, {"ok": bool(ok), "camera": st.name.split()[0]})

    async def _unlock_both(self, writer):
        """Συνειδητό άνοιγμα και των δύο πορτών: πρώτα Δρόμος (DS1), μετά BOTH_GAP δευτ
        η Είσοδος (DS2) ως ομαλή εναλλαγή πάνω στη ζεστή γραμμή (όχι κρύα κλήση)."""
        self.say("[API] αίτημα ανοίγματος ΚΑΙ ΤΩΝ ΔΥΟ πορτών")
        first, second = self.by_name.get("DS1"), self.by_name.get("DS2")
        res = {}
        try:
            if first:
                res["DS1"] = bool(await self.opener.open_door(first, unlock=True))
            await asyncio.sleep(BOTH_GAP)
            if second:
                res["DS2"] = bool(await self.opener.open_door(second, unlock=True))
        except Exception as e:  # noqa: BLE001
            self.say(f"[API] σφάλμα ανοίγματος και των δύο: {type(e).__name__}: {e}")
        await self._json(writer, {"ok": bool(res.get("DS1") and res.get("DS2")), "results": res})

    async def _jpeg(self):
        """Τελευταίο καρέ του τρέχοντος GOP -> JPEG (μέσω ffmpeg). b'' αν δεν γίνεται."""
        if not self.tap.gop or time.monotonic() - self.tap.last > 3:
            return b""
        annexb = self.tap.annexb()
        if not annexb:
            return b""
        try:
            p = await asyncio.create_subprocess_exec(
                *MJPEG_CMD, stdin=asyncio.subprocess.PIPE,
                stdout=asyncio.subprocess.PIPE, stderr=asyncio.subprocess.DEVNULL)
            out, _ = await asyncio.wait_for(p.communicate(annexb), 5)
        except (asyncio.TimeoutError, Exception):  # noqa: BLE001
            return b""
        e = out.rfind(b"\xff\xd9")
        s = out.rfind(b"\xff\xd8", 0, e) if e >= 0 else -1
        return out[s:e + 2] if s >= 0 and e >= 0 else b""

    async def _snapshot(self, writer, st):
        got = await self.opener.acquire(st)
        try:
            jpg = await self._jpeg() if got else b""
            # Μία-δυο επιπλέον προσπάθειες αν δεν έχει έρθει ακόμη καθαρό καρέ.
            for _ in range(6):
                if jpg:
                    break
                await asyncio.sleep(0.4)
                jpg = await self._jpeg()
        finally:
            if got:
                self.opener.release()
        if not jpg:
            return await self._json(writer, {"error": "no picture"}, 503)
        await self._head(writer, 200, "OK", {**CORS, "Content-Type": "image/jpeg",
                                             "Cache-Control": "no-store",
                                             "Content-Length": str(len(jpg))})
        writer.write(jpg)
        await writer.drain()

    async def _ws(self, reader, writer, path, headers):
        """Δρόμος Β: ζωντανό H.264 (Annex-B NALs) πάνω από WebSocket.
        Ο browser το αποκωδικοποιεί μόνος του (MSE) — χωρίς ffmpeg, χαμηλή καθυστέρηση."""
        key = headers.get("sec-websocket-key")
        name = path.strip("/").split("/")[1].split(".")[0].upper()
        st = self.by_name.get(name)
        if not key or not st:
            return await self._json(writer, {"error": "bad ws"}, 400)
        if self._live_lock.locked():
            return await self._json(writer, {"error": "busy"}, 409)
        async with self._live_lock:
            got = await self.opener.acquire(st)
            if not got:
                return await self._json(writer, {"error": "no picture"}, 503)
            accept = base64.b64encode(
                hashlib.sha1((key + WS_GUID).encode()).digest()).decode()
            writer.write(("HTTP/1.1 101 Switching Protocols\r\n"
                          "Upgrade: websocket\r\nConnection: Upgrade\r\n"
                          f"Sec-WebSocket-Accept: {accept}\r\n\r\n").encode("latin1"))
            await writer.drain()
            self.say(f"[API] ζωντανό H.264/WS {st.name}")
            q: asyncio.Queue = asyncio.Queue(maxsize=800)
            drop = [False]

            def listener(item):
                try:
                    q.put_nowait(item)          # ΟΛΟΚΛΗΡΟ item (payload, ts, marker)
                except asyncio.QueueFull:
                    drop[0] = True              # χάθηκε στην ουρά -> «δηλητήριο» ως το επόμενο keyframe

            for it in list(self.tap.gop):      # «ζέσταμα»: SPS/PPS + keyframe για γρήγορη αρχή
                try:
                    q.put_nowait(it)
                except asyncio.QueueFull:
                    break
            self.tap.listeners.add(listener)

            closed = asyncio.Event()

            async def rx():        # ανίχνευση κλεισίματος από τον browser
                try:
                    while not closed.is_set():
                        if not await reader.read(4096):
                            break
                except (ConnectionError, OSError, asyncio.CancelledError):
                    pass
                closed.set()

            rx_task = asyncio.ensure_future(rx())
            # Στέλνουμε ΟΛΟΚΛΗΡΑ καρέ μόνο (marker bit = τέλος καρέ). Μισό/χαλασμένο καρέ ->
            # πετιέται· ο browser παγώνει στιγμιαία αντί να δείξει γραμμές.
            frame, have_vcl, poisoned, t0 = bytearray(), False, False, time.monotonic()
            try:
                while time.monotonic() - t0 < LIVE_MAX and not closed.is_set():
                    if not self.opener.is_live(st) and time.monotonic() - t0 > 6:
                        break      # το πάνελ έκοψε (όριο «Ώρα Μόνιτορ»)
                    try:
                        payload, _, marker = await asyncio.wait_for(q.get(), 6)
                    except asyncio.TimeoutError:
                        continue
                    if drop[0]:                       # χάθηκε πακέτο -> περίμενε νέο keyframe
                        drop[0] = False
                        poisoned = True
                    t = payload[0] & 31
                    # Σε κομματιασμένο καρέ (FU-A, t=28) ο πραγματικός τύπος slice είναι στο FU header.
                    vt = (payload[1] & 0x1F) if (t == 28 and len(payload) > 1) else t
                    if vt == 7:                       # SPS = αρχή νέου GOP/καρέ -> καθάρισε
                        frame, have_vcl, poisoned = bytearray(), False, False
                    nb = nal_annexb(payload)
                    if nb:
                        frame += nb
                        if vt in (1, 5):              # slice (IDR ή P) -> έχουμε εικόνα καρέ
                            have_vcl = True
                    if marker:
                        if have_vcl and not poisoned and frame:
                            writer.write(ws_frame(bytes(frame)))   # ΟΛΟΚΛΗΡΟ καρέ
                            await writer.drain()
                        frame, have_vcl = bytearray(), False
                    elif len(frame) > 300000:         # ασφάλεια κατά υπερχείλισης
                        frame, have_vcl, poisoned = bytearray(), False, True
            except (ConnectionError, OSError):
                pass
            finally:
                closed.set()
                rx_task.cancel()
                self.tap.listeners.discard(listener)
                try:
                    writer.write(b"\x88\x00")   # WS close frame
                    await writer.drain()
                except Exception:  # noqa: BLE001
                    pass
                self.opener.release()
                self.say(f"[API] έκλεισε H.264/WS {st.name}")

    async def _live(self, writer, st):
        if self._live_lock.locked():
            return await self._json(writer, {"error": "busy"}, 409)
        async with self._live_lock:
            got = await self.opener.acquire(st)
            if not got:
                return await self._json(writer, {"error": "no picture"}, 503)
            self.say(f"[API] ζωντανή εικόνα {st.name}")
            boundary = "dx482frame"
            await self._head(writer, 200, "OK", {
                **CORS, "Cache-Control": "no-store", "Connection": "close",
                "Content-Type": f"multipart/x-mixed-replace; boundary={boundary}"})
            # ΕΝΑ συνεχόμενο ffmpeg: δέχεται τη ζωντανή ροή H.264 και βγάζει ροή MJPEG.
            ff = await asyncio.create_subprocess_exec(
                "ffmpeg", "-hide_banner", "-loglevel", "quiet",
                "-fflags", "nobuffer", "-flags", "low_delay", "-f", "h264", "-i", "pipe:0",
                "-an", "-f", "mjpeg", "-q:v", "6", "-flush_packets", "1", "pipe:1",
                stdin=asyncio.subprocess.PIPE, stdout=asyncio.subprocess.PIPE,
                stderr=asyncio.subprocess.DEVNULL)
            q: asyncio.Queue = asyncio.Queue(maxsize=600)

            def listener(item):
                try:
                    q.put_nowait(item[0])
                except asyncio.QueueFull:
                    pass

            for it in list(self.tap.gop):      # «ζέσταμα»: SPS/PPS + keyframe για γρήγορη αρχή
                try:
                    q.put_nowait(it[0])
                except asyncio.QueueFull:
                    break
            self.tap.listeners.add(listener)

            async def feeder():
                try:
                    while True:
                        nal = nal_annexb(await q.get())
                        if nal:
                            ff.stdin.write(nal)
                            await ff.stdin.drain()
                except (ConnectionError, OSError, asyncio.CancelledError):
                    pass

            # ΟΧΙ αυτόματη επανασύνδεση: το άμεσο ξανακάλεσμα μετά το κόψιμο των 30" βγάζει 603
            # και κλειδώνει το πάνελ 20". Αφήνουμε την προβολή να λήξει καθαρά (ο χρήστης πατά 🔄).
            feed_task = asyncio.ensure_future(feeder())
            buf, t0 = b"", time.monotonic()
            try:
                while time.monotonic() - t0 < LIVE_MAX:
                    if not self.opener.is_live(st) and time.monotonic() - t0 > 6:
                        break      # το πάνελ έκοψε (όριο «Ώρα Μόνιτορ») — τέλος ομαλά
                    chunk = await asyncio.wait_for(ff.stdout.read(65536), 6)
                    if not chunk:
                        break
                    buf += chunk
                    while True:
                        s = buf.find(b"\xff\xd8")
                        e = buf.find(b"\xff\xd9", s + 2) if s >= 0 else -1
                        if s < 0 or e < 0:
                            if s > 0:
                                buf = buf[s:]
                            break
                        jpg, buf = buf[s:e + 2], buf[e + 2:]
                        writer.write((f"--{boundary}\r\nContent-Type: image/jpeg\r\n"
                                      f"Content-Length: {len(jpg)}\r\n\r\n").encode("latin1") + jpg + b"\r\n")
                        await writer.drain()      # σπάει με αποσύνδεση του browser
            except (ConnectionError, OSError, asyncio.TimeoutError):
                pass
            finally:
                self.tap.listeners.discard(listener)
                feed_task.cancel()
                for fn in (ff.stdin.close, ff.kill):
                    try:
                        fn()
                    except Exception:  # noqa: BLE001
                        pass
                self.opener.release()
                self.say(f"[API] έκλεισε η ζωντανή εικόνα {st.name}")
