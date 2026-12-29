"""Βιντεο-κουδούνι HomeKit για το DX471S: ειδοποίηση, φωτογραφία και ζωντανή εικόνα με ήχο."""
import asyncio
import base64
import logging
import os
import socket
import struct
import time
from uuid import UUID

from pyhap import camera, tlv
from pyhap.const import CATEGORY_VIDEO_DOOR_BELL

from dx482.srtp import SrtpSender
from dx482_audio import DoorAudio, PhoneAudio

HERE = os.path.dirname(os.path.abspath(__file__))
LAST = os.path.join(HERE, "last_snapshot.jpg")
RING_JPG = os.path.join(HERE, "ringing.jpg")
import sys as _sys
JPG_TOOL = os.path.join(HERE, "h264jpg")
# H.264 -> JPEG: macOS -> h264jpg, Linux -> ffmpeg
if _sys.platform == "darwin":
    JPG_CMD = [JPG_TOOL]
else:
    JPG_CMD = ["ffmpeg", "-hide_banner", "-loglevel", "error", "-f", "h264",
               "-i", "pipe:0", "-frames:v", "1", "-q:v", "3", "-f", "mjpeg", "pipe:1"]
LOG = logging.getLogger("dx482.doorbell")

MAX_STREAM = 300     # το πολύ τόσα δευτερόλεπτα ζωντανής εικόνας κάθε φορά
MAX_RENEW = 4        # το θυροτηλέφωνο κόβει κάθε κλήση στα ~35": τόσες φορές ξανακαλούμε μόνοι μας
SILENCE = 45         # αν το iPhone χαθεί, η κάμερα κλείνει μετά από τόσα δευτερόλεπτα


class VideoTap:
    """Κρατά τα πακέτα από το τελευταίο πλήρες καρέ και τα μοιράζει σε όσους βλέπουν."""

    def __init__(self):
        self.gop, self.listeners, self.last = [], set(), 0.0
        self.ssrc = self.want = None
        self.audio_n, self.audio_last = 0, float("-inf")
        self.door = DoorAudio()
        self.late, self.late_at = {}, 0.0      # πακέτα που ήρθαν πριν από τη σειρά τους
        self.waiting = True                    # περιμένουμε καθαρό πλήρες καρέ
        self.params, self.began, self.lost = [], 0.0, 0

    def attach(self, session):
        original = session._on_rtp
        self.door.send_raw = session.send_audio

        def on_rtp(kind, data, addr):
            if kind == "video":
                try:
                    self._feed(data)
                except Exception:  # noqa: BLE001
                    LOG.exception("video packet")
            else:
                self._note_audio(data, addr)
                try:
                    if addr[0] == session.device_ip:
                        self.door.feed(data, addr)
                except Exception:  # noqa: BLE001
                    LOG.exception("audio packet")
            original(kind, data, addr)

        session._on_rtp = on_rtp

    def _note_audio(self, data, addr):
        """Σημειώνει μόνο ότι ήρθε ήχος και τι τύπος. Δεν αποθηκεύει συνομιλίες."""
        now = time.monotonic()
        if now - self.audio_last > 3:
            self.audio_n = 0
        self.audio_last = now
        self.audio_n += 1
        if self.audio_n in (1, 50, 500):
            print(f"{time.strftime('%H:%M:%S')} ΗΧΟΣ από το θυροτηλέφωνο: πακέτο {self.audio_n}, "
                  f"τύπος {data[1] & 127 if len(data) > 1 else '?'}, {len(data)} bytes, από {addr[1]}", flush=True)

    def reset(self):
        """Άλλη κάμερα: ξεχνάμε ό,τι ήρθε και περιμένουμε καθαρό καρέ."""
        self.gop, self.params, self.waiting, self.began = [], [], True, time.monotonic()

    def _feed(self, pkt):
        """Βάζει τα πακέτα στη σειρά και εντοπίζει όσα χάθηκαν."""
        if len(pkt) < 13 or pkt[0] >> 6 != 2:
            return
        now = time.monotonic()
        seq, ssrc = struct.unpack_from("!H", pkt, 2)[0], pkt[8:12]
        if ssrc != self.ssrc or now - self.last > 5:
            if now - self.last > 5:
                self.began = now
            self.gop = []
            self.ssrc, self.want, self.waiting, self.params = ssrc, seq, True, []
            self.late.clear()
        self.last = now
        ahead = (seq - self.want) & 0xFFFF
        if ahead >= 0x8000:
            return                             # παλιό ή διπλό πακέτο
        if ahead:
            if not self.late:
                self.late_at = now
            self.late[seq] = pkt
            if now - self.late_at < 0.15 and len(self.late) < 40:
                return
            self.lost += 1
            self.waiting, self.params = True, []   # χάθηκε πακέτο: παγώνουμε αντί να δείξουμε γραμμές
            self.want = min(self.late, key=lambda q: (q - self.want) & 0xFFFF)
        else:
            self._ordered(pkt)
            self.want = (seq + 1) & 0xFFFF
        while self.want in self.late:
            self._ordered(self.late.pop(self.want))
            self.want = (self.want + 1) & 0xFFFF
        if self.late:
            self.late_at = now

    def _ordered(self, pkt):
        head = 12 + 4 * (pkt[0] & 15)
        if pkt[0] & 0x10:
            head += 4 + 4 * int.from_bytes(pkt[head + 2:head + 4], "big")
        end = len(pkt) - (pkt[-1] if pkt[0] & 0x20 else 0)
        payload = pkt[head:end]
        if not payload:
            return
        t = payload[0] & 31
        item = (payload, struct.unpack_from("!I", pkt, 4)[0], bool(pkt[1] & 0x80))
        if t in (7, 8):
            if t == 7:
                self.waiting, self.params = True, []
            self.params.append(item)
            return
        if self.waiting:
            big = t == 28 and len(payload) > 2 and payload[1] & 0x9F == 0x85   # αρχή μεγάλου πλήρους καρέ
            # Μικρό πλήρες καρέ στην αρχή = μπλε οθόνη της κάμερας. Μετά από 4" το δεχόμαστε (π.χ. σκοτάδι).
            small = t == 5 and time.monotonic() - self.began > 4
            if not (big or small) or len(self.params) < 2:
                return
            self.waiting, self.gop = False, []
            for p in self.params:
                self._emit(p)
        self._emit(item)

    def _emit(self, item):
        if len(self.gop) < 4000:
            self.gop.append(item)
        for fn in list(self.listeners):
            fn(item)

    def annexb(self):
        out = bytearray()
        for p, _, _ in list(self.gop):
            t = p[0] & 31
            if 1 <= t <= 23:
                out += b"\0\0\0\1" + p
            elif t == 24:
                j = 1
                while j + 2 <= len(p):
                    n = int.from_bytes(p[j:j + 2], "big")
                    out += b"\0\0\0\1" + p[j + 2:j + 2 + n]
                    j += 2 + n
            elif t == 28 and len(p) > 2:
                out += (b"\0\0\0\1" + bytes([(p[0] & 0xE0) | (p[1] & 31)]) if p[1] & 0x80 else b"") + p[2:]
        return bytes(out)


class Stream(asyncio.DatagramProtocol):
    """Μία ζωντανή εικόνα προς ένα iPhone."""

    def __init__(self, cfg):
        self.srtp = SrtpSender(base64.b64decode(cfg["v_srtp_key"]), cfg["v_ssrc"])
        pt = cfg.get("v_payload_type", 99)
        self.pt = pt[0] if isinstance(pt, (bytes, bytearray)) else pt
        self.dest = (cfg["address"], cfg["v_port"])
        self.t0 = self.heard = time.monotonic()
        self.src_ts, self.ts = None, 0
        self.packets = self.octets = 0
        self.transport = None

    def connection_made(self, transport):
        self.transport = transport
        self.queue = asyncio.Queue()
        self.pump = asyncio.ensure_future(self._pump())

    def put(self, item):
        self.queue.put_nowait(item)

    async def _pump(self):
        """Στέλνει με ρυθμό: μια απότομη ριπή πακέτων χάνεται εύκολα στο Wi-Fi."""
        n = 0
        while True:
            self.send(await self.queue.get())
            n += 1
            if n % 4 == 0:
                await asyncio.sleep(0.004)

    def close(self):
        self.pump.cancel()
        self.transport.close()

    def datagram_received(self, data, addr):
        if addr[0] == self.dest[0]:
            self.heard = time.monotonic()

    def error_received(self, exc):
        LOG.debug("stream socket: %s", exc)

    def clock(self):
        return int((time.monotonic() - self.t0) * 90000)

    def send(self, item):
        payload, src_ts, marker = item
        if src_ts != self.src_ts:
            self.src_ts = src_ts
            self.ts = max(self.ts + 1, self.clock())
        self.transport.sendto(self.srtp.rtp(self.pt, marker, self.ts, payload), self.dest)
        self.packets += 1
        self.octets += len(payload)

    def report(self):
        now = time.time() + 2208988800
        cname = b"dx482"
        sdes = struct.pack("!IBB", self.srtp.ssrc, 1, len(cname)) + cname + b"\0"
        sdes += bytes(-len(sdes) % 4)
        sr = struct.pack("!BBHIIIIII", 0x80, 200, 6, self.srtp.ssrc, int(now), int((now % 1) * 2 ** 32),
                         self.clock() & 0xFFFFFFFF, self.packets & 0xFFFFFFFF, self.octets & 0xFFFFFFFF)
        self.transport.sendto(
            self.srtp.rtcp(sr + struct.pack("!BBH", 0x81, 202, len(sdes) // 4) + sdes), self.dest)


def build_doorbell(driver, line, tap, address, say, station):
    last_jpg = LAST if station.bell_file == "dx482_doorbell" else os.path.join(HERE, station.bell_file + "_last.jpg")

    class Doorbell(camera.Camera):
        category = CATEGORY_VIDEO_DOOR_BELL

        def __init__(self, *a, **kw):
            super().__init__(*a, **kw)
            bell = self.add_preload_service("Doorbell")
            # Όπως τα πιστοποιημένα κουδούνια: ηχείο + μικρόφωνο + κουδούνι ως κύρια υπηρεσία.
            # Τα νέα services μπαίνουν στο τέλος, ώστε να μην αλλάξουν τα υπάρχοντα αναγνωριστικά.
            speaker = self.add_preload_service("Speaker", chars=["Volume"])
            speaker.configure_char("Mute", value=False)
            speaker.configure_char("Volume", value=100)
            self.set_primary_service(bell)
            self.station = station
            self.press = bell.configure_char("ProgrammableSwitchEvent")
            self.last_ring = 0.0
            self.jpg_lock = asyncio.Lock()
            self.shot_at = 0.0

        # ---------------------------------------------------------------- κουδούνι
        def ring(self):
            now = time.monotonic()
            if now - self.last_ring < 5:
                return
            self.last_ring = now
            topic = f"{self.aid}.{self.iid_manager.get_iid(self.press)}"
            say(f"ΚΟΥΔΟΥΝΙ [{station.bell_name}]: στέλνω ειδοποίηση σε {len(self.driver.topics.get(topic, ()))} συσκευές Apple.")
            self.press.set_value(0)

        # ---------------------------------------------------------------- φωτογραφία
        async def _refresh(self, wait=0):
            """Νέα φωτογραφία, μόνο αν η κάμερα δουλεύει ήδη."""
            until = time.monotonic() + wait
            async with self.jpg_lock:
                while True:
                    if time.monotonic() - self.shot_at < 2:
                        return
                    if line.is_exact(station) and time.monotonic() - tap.last < 2 and tap.gop:
                        p = await asyncio.create_subprocess_exec(
                            *JPG_CMD, stdin=asyncio.subprocess.PIPE, stdout=asyncio.subprocess.PIPE,
                            stderr=asyncio.subprocess.DEVNULL)
                        try:
                            jpg, _ = await asyncio.wait_for(p.communicate(tap.annexb()), 5)
                        except asyncio.TimeoutError:
                            p.kill()
                            jpg = b""
                        if len(jpg) > 1500 and line.is_exact(station):
                            with open(last_jpg, "wb") as f:
                                f.write(jpg)
                            os.chmod(last_jpg, 0o600)
                            self.shot_at = time.monotonic()
                            return
                    if time.monotonic() >= until:
                        return
                    await asyncio.sleep(0.4)

        async def async_get_snapshot(self, _size):
            # Το Σπίτι ζητά φωτογραφία συνέχεια· δεν ανάβουμε κάμερα γι' αυτό, δίνουμε την τελευταία.
            try:
                await asyncio.wait_for(self._refresh(), 6)
            except Exception:  # noqa: BLE001
                LOG.exception("snapshot")
            # Στο χτύπημα δεν δείχνουμε παλιά φωτογραφία σαν να ήταν τωρινή.
            stale = time.monotonic() - self.last_ring < 30 and self.shot_at < self.last_ring
            with open(RING_JPG if stale or not os.path.exists(last_jpg) else last_jpg, "rb") as f:
                return f.read()

        # ---------------------------------------------------------------- ζωντανή εικόνα
        def set_endpoints(self, value, stream_idx=None):
            """Δίνουμε δικές μας ελεύθερες θύρες: στο ίδιο το Mac, το Σπίτι κρατά ήδη τις δικές του."""
            super().set_endpoints(value, stream_idx)
            char = self._management[stream_idx or 0].get_characteristic("SetupEndpoints")
            try:
                objs = tlv.decode(char.value, from_base64=True)
                info = self.sessions[UUID(bytes=objs[camera.SETUP_TYPES["SESSION_ID"]])]
                where = tlv.decode(objs[camera.SETUP_TYPES["ADDRESS"]])
                for kind, name in (("v", "VIDEO_RTP_PORT"), ("a", "AUDIO_RTP_PORT")):
                    info[kind + "_sock"] = s = self._socket(info["address"])
                    where[camera.SETUP_ADDR_INFO[name]] = struct.pack("<H", s.getsockname()[1])
                objs[camera.SETUP_TYPES["ADDRESS"]] = tlv.encode(*[x for kv in where.items() for x in kv])
                char.set_value(tlv.encode(*[x for kv in objs.items() for x in kv], to_base64=True))
            except Exception:  # noqa: BLE001
                LOG.exception("endpoints")

        @staticmethod
        def _socket(peer):
            v6 = ":" in peer
            s = socket.socket(socket.AF_INET6 if v6 else socket.AF_INET, socket.SOCK_DGRAM)
            s.setblocking(False)
            s.bind(("::" if v6 else address, 0))
            return s

        async def start_stream(self, session_info, stream_config):
            say(f"Το iPhone άνοιξε τη ζωντανή εικόνα [{station.name}].")
            if not await line.acquire(station):
                say("ΑΠΟΤΥΧΙΑ: το θυροτηλέφωνο δεν έδωσε εικόνα.")
                return False
            try:
                if session_info.get("stopped") or not line.is_live(station):
                    raise ConnectionError("το iPhone έκλεισε την εικόνα")
                stream = Stream(stream_config)
                await asyncio.get_running_loop().create_datagram_endpoint(
                    lambda: stream, sock=session_info.pop("v_sock", None) or self._socket(stream.dest[0]))
            except Exception as e:  # noqa: BLE001
                line.release()
                say(f"ΑΠΟΤΥΧΙΑ εικόνας: {type(e).__name__}: {e}")
                return False
            for item in list(tap.gop):
                stream.put(item)
            tap.listeners.add(stream.put)
            session_info["stream"] = stream
            try:
                audio = PhoneAudio(stream_config, tap.door)
                await asyncio.get_running_loop().create_datagram_endpoint(
                    lambda: audio, sock=session_info.pop("a_sock", None) or self._socket(audio.dest[0]))
                if "stream" in session_info:
                    session_info["audio"] = audio
                else:
                    audio.close()              # έκλεισε στο μεταξύ
                    return False
            except Exception as e:  # noqa: BLE001
                # Χωρίς ήχο, η εικόνα συνεχίζει κανονικά.
                LOG.exception("audio start")
                say(f"   ο ήχος δεν ξεκίνησε: {type(e).__name__}: {e}")
            session_info["task"] = asyncio.ensure_future(self._watch(session_info, stream))
            return True

        async def _renew(self, info):
            """Νέα κλήση στη θέση αυτής που έκλεισε το θυροτηλέφωνο. Η προβολή κρατά ήδη τη γραμμή."""
            await asyncio.sleep(1.5)
            if await line.acquire(station, wanted=lambda: "stream" in info):
                line.release()
                return True
            return False

        async def _watch(self, info, stream):
            renewals, renewing = 0, None
            try:
                while True:
                    if "stream" not in info:
                        break
                    stream.report()
                    if "audio" in info:
                        info["audio"].report()
                        if info["audio"].heard > 5:      # πατήθηκε το μικρόφωνο
                            asyncio.ensure_future(line.talk(station))
                    await asyncio.sleep(1)
                    now = time.monotonic()
                    if now - stream.t0 > MAX_STREAM or now - stream.heard > SILENCE:
                        say("Κλείνω τη ζωντανή εικόνα (όριο χρόνου ή χάθηκε το iPhone).")
                        break
                    if renewing:
                        if not renewing.done():
                            continue
                        if renewing.exception() or not renewing.result():
                            say("Δεν ξαναήρθε εικόνα από το θυροτηλέφωνο.")
                            break
                        renewing = None
                    elif not line.is_live(station) and renewals < MAX_RENEW:
                        renewals += 1
                        say(f"Το θυροτηλέφωνο έκλεισε την κλήση, ξανακαλώ [{station.name}] ({renewals}/{MAX_RENEW}).")
                        renewing = asyncio.ensure_future(self._renew(info))
                    elif now - tap.last > 6:
                        say("Σταμάτησε η εικόνα από το θυροτηλέφωνο.")
                        break
            finally:
                self._close(info)
            if self.sessions.pop(info["id"], None):
                self._streaming_status[info["stream_idx"]] = camera.STREAMING_STATUS["AVAILABLE"]
                self.set_streaming_available(info["stream_idx"])

        def kick(self):
            """Η γραμμή γυρίζει σε άλλη είσοδο: κλείνουμε, για να μη φαίνεται λάθος πόρτα."""
            for info in list(self.sessions.values()):
                if "stream" in info:
                    say(f"Κλείνω την εικόνα [{station.name}], ζητήθηκε άλλη είσοδος.")
                    self._close(info)

        def _close(self, info):
            stream = info.pop("stream", None)
            if stream is None:
                return
            tap.listeners.discard(stream.put)
            stream.close()
            audio = info.pop("audio", None)
            if audio is not None:
                audio.close()
                say(f"   ήχος: {audio.packets} πακέτα προς το iPhone, {audio.heard} από το iPhone, "
                    f"{audio.spoken} προς την πόρτα, {audio.bad} άκυρα.")
            line.release()
            say(f"Έκλεισε η ζωντανή εικόνα ({stream.packets} πακέτα, {tap.lost} απώλειες συνολικά).")

        async def stop_stream(self, session_info):
            session_info["stopped"] = True
            for k in ("v_sock", "a_sock"):
                if k in session_info:
                    session_info.pop(k).close()
            self._close(session_info)
            task = session_info.pop("task", None)
            if task:
                task.cancel()

        async def reconfigure_stream(self, session_info, stream_config):
            return True   # το θυροτηλέφωνο έχει μία μόνο ποιότητα

    prof, lev = camera.VIDEO_CODEC_PARAM_PROFILE_ID_TYPES, camera.VIDEO_CODEC_PARAM_LEVEL_TYPES
    return Doorbell({
        "video": {
            "codec": {"profiles": [prof["BASELINE"], prof["MAIN"], prof["HIGH"]],
                      "levels": [lev["TYPE3_1"], lev["TYPE3_2"], lev["TYPE4_0"]]},
            "resolutions": [[320, 240, 15], [320, 240, 30], [640, 480, 30], [1280, 720, 30], [1920, 1080, 30]],
        },
        "audio": {"codecs": [{"type": "OPUS", "samplerate": 16}, {"type": "OPUS", "samplerate": 24}]},
        "srtp": True, "address": address, "stream_count": 2,
    }, driver, station.bell_name)
