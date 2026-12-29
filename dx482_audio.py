"""Ήχος και προς τις δύο κατευθύνσεις: θυροτηλέφωνο (G.711) <-> iPhone (Opus).

Το Opus γίνεται από το macOS (AudioToolbox). Κανένας ήχος δεν αποθηκεύεται πουθενά.
"""
import array
import asyncio
import base64
import ctypes as C
import hashlib
import hmac
import logging
import os
import struct
import time

from cryptography.hazmat.primitives.ciphers import Cipher, algorithms, modes

from dx482.srtp import SrtpSender

LOG = logging.getLogger("dx482.audio")


# ------------------------------------------------------------------ G.711
def _ulaw(b):
    b = ~b & 0xFF
    v = ((((b & 15) << 3) + 0x84) << (b >> 4 & 7)) - 0x84
    return -v if b & 0x80 else v


def _alaw(b):
    b ^= 0x55
    v, seg = (b & 15) << 4, b >> 4 & 7
    v = v + 8 if seg == 0 else (v + 0x108) << (seg - 1)
    return v if b & 0x80 else -v


DECODE = {"ulaw": [_ulaw(b) for b in range(256)], "alaw": [_alaw(b) for b in range(256)]}


def _encoder(table):
    """Πίνακας 13 bit -> byte με την κοντινότερη τιμή."""
    order = sorted(range(256), key=lambda b: table[b])
    out, j = bytearray(8192), 0
    for i in range(8192):
        v = (i - 4096) * 8
        while j < 255 and abs(table[order[j + 1]] - v) <= abs(table[order[j]] - v):
            j += 1
        out[i] = order[j]
    return bytes(out)


ENCODE = {k: _encoder(t) for k, t in DECODE.items()}


def g711_encode(pcm, law):
    t = ENCODE[law]
    return bytes(t[(max(-32768, min(32767, s)) >> 3) + 4096] for s in pcm)


# ------------------------------------------------------------------ Opus (φορητό)
# Το ίδιο interface σε Mac και Linux:
#   OpusEncoder(rate, samples[, bitrate]).encode(array('h')) -> bytes
#   OpusDecoder(rate).decode(bytes) -> array('h')
import sys as _sys

_USE_LIBOPUS = _sys.platform != "darwin"

if _USE_LIBOPUS:
    # --- Linux / Raspberry Pi: βιβλιοθήκη libopus ---
    _OP = C.CDLL("libopus.so.0")
    _OP.opus_encoder_create.restype = C.c_void_p
    _OP.opus_encoder_create.argtypes = [C.c_int32, C.c_int, C.c_int, C.POINTER(C.c_int)]
    _OP.opus_encode.restype = C.c_int32
    _OP.opus_encode.argtypes = [C.c_void_p, C.POINTER(C.c_int16), C.c_int, C.c_char_p, C.c_int32]
    _OP.opus_encoder_ctl.restype = C.c_int            # μεταβλητά ορίσματα
    _OP.opus_encoder_destroy.argtypes = [C.c_void_p]
    _OP.opus_decoder_create.restype = C.c_void_p
    _OP.opus_decoder_create.argtypes = [C.c_int32, C.c_int, C.POINTER(C.c_int)]
    _OP.opus_decode.restype = C.c_int32
    _OP.opus_decode.argtypes = [C.c_void_p, C.c_char_p, C.c_int32, C.POINTER(C.c_int16), C.c_int, C.c_int]
    _OP.opus_decoder_destroy.argtypes = [C.c_void_p]
    _OPUS_APPLICATION_VOIP = 2048
    _OPUS_SET_BITRATE = 4002

    class OpusEncoder:
        def __init__(self, rate, samples, bitrate=24000):
            self.samples = samples
            err = C.c_int()
            self.st = _OP.opus_encoder_create(rate, 1, _OPUS_APPLICATION_VOIP, C.byref(err))
            if not self.st or err.value:
                raise OSError(f"opus_encoder_create {err.value}")
            _OP.opus_encoder_ctl(self.st, _OPUS_SET_BITRATE, C.c_int32(bitrate))
            self.out = C.create_string_buffer(4000)

        def encode(self, pcm):
            n = len(pcm)
            buf = (C.c_int16 * n).from_buffer_copy(pcm.tobytes())
            r = _OP.opus_encode(self.st, buf, n, self.out, len(self.out))
            return self.out.raw[:r] if r > 0 else b""

        def close(self):
            if self.st:
                _OP.opus_encoder_destroy(self.st)
                self.st = None

    class OpusDecoder:
        def __init__(self, rate):
            self.rate = rate
            err = C.c_int()
            self.st = _OP.opus_decoder_create(rate, 1, C.byref(err))
            if not self.st or err.value:
                raise OSError(f"opus_decoder_create {err.value}")
            self.cap = int(rate * 0.12)          # ως 120 ms ανά πακέτο
            self.pcm = (C.c_int16 * self.cap)()

        def decode(self, pkt):
            if not pkt:
                return array.array("h")
            data = bytes(pkt)
            r = _OP.opus_decode(self.st, data, len(data), self.pcm, self.cap, 0)
            if r <= 0:
                return array.array("h")
            return array.array("h", self.pcm[:r])

        def close(self):
            if self.st:
                _OP.opus_decoder_destroy(self.st)
                self.st = None

else:
    # ------------------------------------------------------------------ Opus μέσω macOS
    _AT = C.CDLL("/System/Library/Frameworks/AudioToolbox.framework/AudioToolbox")


    class _Desc(C.Structure):
        _fields_ = [("rate", C.c_double)] + [(n, C.c_uint32) for n in
                    ("fmt", "flags", "bpp", "fpp", "bpf", "ch", "bits", "res")]


    class _Buf(C.Structure):
        _fields_ = [("ch", C.c_uint32), ("size", C.c_uint32), ("data", C.c_void_p)]


    class _List(C.Structure):
        _fields_ = [("n", C.c_uint32), ("buf", _Buf)]


    class _Pkt(C.Structure):
        _fields_ = [("start", C.c_int64), ("var", C.c_uint32), ("size", C.c_uint32)]


    _CB = C.CFUNCTYPE(C.c_int32, C.c_void_p, C.POINTER(C.c_uint32), C.POINTER(_List),
                      C.POINTER(C.POINTER(_Pkt)), C.c_void_p)
    _AT.AudioConverterNew.argtypes = [C.POINTER(_Desc), C.POINTER(_Desc), C.POINTER(C.c_void_p)]
    _AT.AudioConverterDispose.argtypes = [C.c_void_p]
    _AT.AudioConverterSetProperty.argtypes = [C.c_void_p, C.c_uint32, C.c_uint32, C.c_void_p]
    _AT.AudioConverterFillComplexBuffer.argtypes = [
        C.c_void_p, _CB, C.c_void_p, C.POINTER(C.c_uint32), C.POINTER(_List), C.POINTER(_Pkt)]
    _EMPTY = 0x656D7074


    def _fcc(s):
        return struct.unpack(">I", s)[0]


    class _Converter:
        def __init__(self, src, dst):
            self.h, self.item = C.c_void_p(), None
            # Για PCM το macOS θα έγραφε μία περιγραφή ανά δείγμα, έξω από τη μνήμη μας.
            self.packed = dst.fmt != _fcc(b"lpcm")
            self.cb = _CB(self._input)
            err = _AT.AudioConverterNew(C.byref(src), C.byref(dst), C.byref(self.h))
            if err:
                raise OSError(f"AudioConverterNew {err}")
            self.out = C.create_string_buffer(16000)

        def _input(self, _h, n, bufs, desc, _u):
            if self.item is None:
                n[0] = 0
                return _EMPTY
            data, count = self.item
            self.item = None
            self.hold = C.create_string_buffer(data, len(data))
            bufs[0].buf.data, bufs[0].buf.size = C.addressof(self.hold), len(data)
            n[0] = count
            if desc:
                self.pkt = _Pkt(0, 0, len(data))
                desc[0] = C.pointer(self.pkt)
            return 0

        def run(self, data, count, want):
            self.item = (data, count)
            bl = _List(1, _Buf(1, len(self.out), C.addressof(self.out)))
            n, pkt = C.c_uint32(want), _Pkt()
            err = _AT.AudioConverterFillComplexBuffer(self.h, self.cb, None, C.byref(n), C.byref(bl),
                                                      C.byref(pkt) if self.packed else None)
            if err not in (0, _EMPTY):
                raise OSError(f"AudioConverter {err}")
            return self.out.raw[:bl.buf.size] if n.value else b""

        def close(self):
            if self.h:
                _AT.AudioConverterDispose(self.h)
                self.h = None


    def _pcm(rate):
        return _Desc(rate, _fcc(b"lpcm"), 12, 2, 1, 2, 1, 16, 0)


    def _opus(rate, samples):
        return _Desc(rate, _fcc(b"opus"), 0, 0, samples, 0, 1, 0, 0)


    class OpusEncoder:
        def __init__(self, rate, samples, bitrate=24000):
            self.samples = samples
            self.c = _Converter(_pcm(rate), _opus(rate, samples))
            v = C.c_uint32(bitrate)
            _AT.AudioConverterSetProperty(self.c.h, _fcc(b"brat"), 4, C.byref(v))

        def encode(self, pcm):
            return self.c.run(pcm.tobytes(), len(pcm), 1)

        def close(self):
            self.c.close()


    def opus_samples(pkt, rate):
        """Διάρκεια πακέτου Opus σε δείγματα (RFC 6716, 3.1)."""
        cfg, code = pkt[0] >> 3, pkt[0] & 3
        if cfg < 12:
            ms = (10, 20, 40, 60)[cfg & 3]
        elif cfg < 16:
            ms = (10, 20)[cfg & 1]
        else:
            ms = (2.5, 5, 10, 20)[cfg & 3]
        n = 1 if code == 0 else 2 if code < 3 else (pkt[1] & 63 if len(pkt) > 1 else 0)
        return int(ms * n * rate / 1000)


    class OpusDecoder:
        def __init__(self, rate):
            self.rate, self.c, self.n = rate, None, 0

        def decode(self, pkt):
            n = opus_samples(pkt, self.rate) if pkt else 0
            if not 0 < n <= self.rate * 0.12:
                return array.array("h")
            if n != self.n:
                self.close()
                self.c, self.n = _Converter(_opus(self.rate, n), _pcm(self.rate)), n
            return array.array("h", self.c.run(pkt, 1, n))

        def close(self):
            if self.c:
                self.c.close()
                self.c = None
                self.n = 0


# ------------------------------------------------------------------ SRTP λήψη
class SrtpReceiver:
    def __init__(self, key_salt):
        key, salt = key_salt[:16], int.from_bytes(key_salt[16:30], "big")

        def derive(label, n):
            iv = ((salt ^ (label << 48)) << 16).to_bytes(16, "big")
            return Cipher(algorithms.AES(key), modes.CTR(iv)).encryptor().update(bytes(n))
        self.key, self.auth = derive(0, 16), derive(1, 20)
        self.salt = int.from_bytes(derive(2, 14), "big")
        self.top = None       # ο μεγαλύτερος 48μπιτος αριθμός πακέτου που δεχτήκαμε
        self.seen = set()

    def open(self, pkt):
        """(payload type, αριθμός πακέτου, payload) ή None αν δεν είναι γνήσιο ή ήρθε ξανά."""
        if len(pkt) < 22 or pkt[0] >> 6 != 2:
            return None
        body, tag = pkt[:-10], pkt[-10:]
        seq = struct.unpack_from("!H", body, 2)[0]
        if self.top is None:
            idx = seq
        else:
            around = [(((self.top >> 16) + d) << 16) | seq for d in (-1, 0, 1)]
            idx = min((i for i in around if i >= 0), key=lambda i: abs(i - self.top))
        mac = hmac.new(self.auth, body + struct.pack("!I", idx >> 16), hashlib.sha1).digest()[:10]
        if not hmac.compare_digest(mac, tag) or idx in self.seen or (self.top or 0) - idx > 200:
            return None
        self.top = max(self.top or 0, idx)
        self.seen.add(idx)
        if len(self.seen) > 600:
            self.seen = {i for i in self.seen if i > self.top - 300}
        head = 12 + 4 * (body[0] & 15)
        if body[0] & 0x10:
            head += 4 + 4 * int.from_bytes(body[head + 2:head + 4], "big")
        iv = (self.salt << 16) ^ (int.from_bytes(body[8:12], "big") << 64) ^ (idx << 16)
        data = Cipher(algorithms.AES(self.key), modes.CTR(iv.to_bytes(16, "big"))).encryptor().update(body[head:])
        return body[1] & 127, idx, data


# ------------------------------------------------------------------ η πλευρά του θυροτηλεφώνου
class DoorAudio:
    """Παίρνει τον ήχο της πόρτας και στέλνει πίσω τη φωνή από το iPhone."""

    def __init__(self):
        self.listeners, self.send_raw = set(), None
        self.last = float("-inf")
        self.reset()

    def reset(self):
        self.addr, self.pt, self.law = None, 0, "ulaw"
        self.score, self.n = {"ulaw": 0, "alaw": 0}, 0
        self.ts = None
        self.out_seq, self.out_ts, self.ssrc = 1, 0, os.urandom(4)
        self.next_at, self.sent, self.head = 0.0, 0, b""

    @property
    def live(self):
        return time.monotonic() - self.last < 2 and self.addr is not None

    def feed(self, pkt, addr):
        if len(pkt) < 13 or pkt[0] >> 6 != 2:
            return
        head = 12 + 4 * (pkt[0] & 15)
        if pkt[0] & 0x10 and len(pkt) >= head + 4:
            head += 4 + 4 * int.from_bytes(pkt[head + 2:head + 4], "big")
        data = pkt[head:]
        if not data or len(data) > 960:
            return
        now = time.monotonic()
        if now - self.last > 2 or addr != self.addr:
            self.reset()
        self.last, self.addr, self.pt = now, addr, pkt[1] & 127
        self.n += 1
        self.head = bytes(pkt[:12])
        if self.n <= 5 or self.n in (50, 51, 52):
            print(f"{time.strftime('%H:%M:%S')}    κεφαλίδα ήχου {self.n}: {self.head.hex()}", flush=True)
        if self.n <= 100:
            # Ο τύπος 49 δεν λέει αν είναι μ-law ή A-law. Η λάθος αποκωδικοποίηση βγαίνει πολύ πιο «τραχιά».
            for law, t in DECODE.items():
                x = [t[b] for b in data]
                self.score[law] += sum(abs(a - b) for a, b in zip(x, x[1:]))
            self.law = min(self.score, key=self.score.get)
            if self.n == 100:
                print(f"{time.strftime('%H:%M:%S')}    ήχος πόρτας: {self.law}, σύγκριση {self.score}", flush=True)
        table = DECODE[self.law]
        pcm = array.array("h", [table[b] for b in data])
        seq = struct.unpack_from("!H", pkt, 2)[0]
        for fn in list(self.listeners):
            fn(seq, pcm)

    def talk(self, pcm):
        """Φωνή στα 8 kHz προς την πόρτα, σε πακέτα των 20 ms. Μόνο όσο η πόρτα στέλνει κι αυτή ήχο."""
        if not self.live or self.send_raw is None:
            return False
        now = time.monotonic()
        self.next_at = max(self.next_at, now)
        if self.next_at - now > 0.4:
            return False                          # μαζεύτηκε καθυστέρηση: πετάμε αντί να αργούμε
        loop, addr = asyncio.get_running_loop(), self.addr
        for i in range(0, len(pcm) - 159, 160):
            # Αυτή η μορφή ακούστηκε στην πόρτα στις 29/12.
            pkt = struct.pack("!BBHI", 0x80, self.pt, self.out_seq & 0xFFFF, self.out_ts & 0xFFFFFFFF) + self.ssrc
            pkt += g711_encode(pcm[i:i + 160], self.law)
            self.out_seq, self.out_ts = self.out_seq + 1, self.out_ts + 160
            loop.call_later(self.next_at - now, self._send, pkt, addr)
            self.next_at += 0.02
        return True

    async def play(self, pcm, style="door"):
        """Δοκιμή: έτοιμος ήχος 8 kHz προς την πόρτα, με συγκεκριμένη μορφή πακέτων."""
        seq, ts, sent, ssrc = 1, 0, 0, os.urandom(4)
        start = time.monotonic()
        for k in range(0, len(pcm) - 159, 160):
            if not self.live or self.send_raw is None:
                break
            if style == "door":
                head = self._header()
            else:
                head = struct.pack("!BBHI", 0x80, self.pt if style == "rtp49" else 0, seq, ts) + ssrc
            self.send_raw(head + g711_encode(pcm[k:k + 160], self.law), self.addr)
            seq, ts, sent = seq + 1, ts + 160, sent + 1
            await asyncio.sleep(max(0, start + sent * 0.02 - time.monotonic()))
        return sent

    def _header(self):
        """Η μορφή του θυροτηλεφώνου: σταθερός αριθμός και ταυτότητα, ώρα +80 ανά 20 ms."""
        if self.ts is None:
            self.ts = struct.unpack_from("!I", self.head, 4)[0]
        self.ts = (self.ts + 80) & 0xFFFFFFFF
        return self.head[:4] + struct.pack("!I", self.ts) + self.head[8:12]

    def _send(self, pkt, addr):
        if addr == self.addr and self.live:
            self.sent += 1
            self.send_raw(pkt, addr)


# ------------------------------------------------------------------ η πλευρά του iPhone
class PhoneAudio(asyncio.DatagramProtocol):
    def __init__(self, cfg, door):
        key = base64.b64decode(cfg["a_srtp_key"])
        self.out, self.inp = SrtpSender(key, cfg["a_ssrc"]), SrtpReceiver(key)
        pt = cfg.get("a_payload_type", 110)
        self.pt = pt[0] if isinstance(pt, (bytes, bytearray)) else pt
        self.dest = (cfg["address"], cfg["a_port"])
        self.rate = 24000 if cfg.get("a_sample_rate") == 24 else 16000
        ms = cfg.get("a_packet_time")
        ms = ms if ms in (20, 40, 60) else 20
        self.frame = self.rate * ms // 1000
        self.enc, self.dec = OpusEncoder(self.rate, self.frame), OpusDecoder(self.rate)
        self.door, self.up = door, self.rate // 8000
        self.buf, self.prev, self.seq = array.array("h"), 0, None
        self.mic, self.acc = array.array("h"), array.array("h")
        self.ts, self.t0 = 0, time.monotonic()
        self.packets = self.octets = self.heard = self.bad = self.spoken = 0
        self.last_out = self.t0
        self.transport = None

    def connection_made(self, transport):
        self.transport = transport
        self.door.listeners.add(self.from_door)

    def error_received(self, exc):
        LOG.debug("audio socket: %s", exc)

    def from_door(self, seq, pcm):
        try:
            gap = 0 if self.seq is None else (seq - self.seq - 1) & 0xFFFF
            # Η αρίθμηση του θυροτηλεφώνου δεν είναι αξιόπιστη: παίζουμε με τη σειρά που φτάνουν.
            self.seq = seq
            if 0 < gap < 10:
                self._up(array.array("h", bytes(2 * gap * len(pcm))))
            self._up(pcm)
            while len(self.buf) >= self.frame:
                frame, self.buf = self.buf[:self.frame], self.buf[self.frame:]
                data = self.enc.encode(frame)
                now = time.monotonic()
                if self.packets == 0 or now - self.last_out > 0.5:
                    # μετά από παύση η ώρα του πακέτου προχωρά όσο και το ρολόι
                    self.ts = max(self.ts, int((now - self.t0) * self.rate))
                if data:
                    self.transport.sendto(
                        self.out.rtp(self.pt, self.packets == 0, self.ts & 0xFFFFFFFF, data), self.dest)
                    self.packets += 1
                    self.octets += len(data)
                self.last_out = now
                self.ts += self.frame
        except Exception:  # noqa: BLE001
            LOG.exception("door audio")

    def _up(self, pcm):
        k, p = self.up, self.prev
        for s in pcm:
            for i in range(1, k + 1):
                self.buf.append(p + (s - p) * i // k)
            p = s
        self.prev = p

    def datagram_received(self, data, addr):
        if addr[0] != self.dest[0] or len(data) < 12 or 192 <= data[1] <= 223:
            return
        try:
            got = self.inp.open(data)
            if got is None:
                self.bad += 1
                return
            if got[0] != self.pt:
                return
            self.heard += 1
            self.acc.extend(self.dec.decode(got[2]))
            k = self.up
            n = len(self.acc) // k
            self.mic.extend(sum(self.acc[i * k:i * k + k]) // k for i in range(n))
            del self.acc[:n * k]
            n = len(self.mic) // 160 * 160
            if n and self.door.talk(self.mic[:n]):
                self.spoken += n // 160
            del self.mic[:n]
        except Exception:  # noqa: BLE001
            LOG.exception("phone audio")

    def report(self):
        now = time.time() + 2208988800
        ts = self.ts + int((time.monotonic() - self.last_out) * self.rate)
        sr = struct.pack("!BBHIIIIII", 0x80, 200, 6, self.out.ssrc, int(now), int((now % 1) * 2 ** 32),
                         ts & 0xFFFFFFFF, self.packets & 0xFFFFFFFF, self.octets & 0xFFFFFFFF)
        cname = b"dx482"
        sdes = struct.pack("!IBB", self.out.ssrc, 1, len(cname)) + cname + b"\0"
        sdes += bytes(-len(sdes) % 4)
        self.transport.sendto(self.out.rtcp(sr + struct.pack("!BBH", 0x81, 202, len(sdes) // 4) + sdes), self.dest)

    def close(self):
        self.door.listeners.discard(self.from_door)
        if self.transport:
            self.transport.close()
        self.enc.close()
        self.dec.close()
