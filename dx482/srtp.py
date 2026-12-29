"""Αποστολή SRTP/SRTCP (AES_CM_128_HMAC_SHA1_80, RFC 3711), όπως τη ζητά το HomeKit."""
import hashlib
import hmac
import struct

from cryptography.hazmat.primitives.ciphers import Cipher, algorithms, modes


def _ctr(key: bytes, iv: int, data: bytes) -> bytes:
    enc = Cipher(algorithms.AES(key), modes.CTR(iv.to_bytes(16, "big"))).encryptor()
    return enc.update(data) + enc.finalize()


def derive(master_key: bytes, master_salt: bytes, label: int, n: int) -> bytes:
    x = int.from_bytes(master_salt, "big") ^ (label << 48)
    return _ctr(master_key, x << 16, bytes(n))


class SrtpSender:
    def __init__(self, key_salt: bytes, ssrc: int) -> None:
        k, s = key_salt[:16], key_salt[16:30]
        self.ssrc = ssrc
        self.key, self.auth, salt = derive(k, s, 0, 16), derive(k, s, 1, 20), derive(k, s, 2, 14)
        self.ckey, self.cauth, csalt = derive(k, s, 3, 16), derive(k, s, 4, 20), derive(k, s, 5, 14)
        self.salt, self.csalt = int.from_bytes(salt, "big"), int.from_bytes(csalt, "big")
        self.index = 0   # 48 bit: ROC || SEQ
        self.cindex = 0

    def rtp(self, pt: int, marker: bool, ts: int, payload: bytes) -> bytes:
        i = self.index
        self.index += 1
        head = struct.pack("!BBHII", 0x80, (0x80 if marker else 0) | pt, i & 0xFFFF, ts & 0xFFFFFFFF, self.ssrc)
        iv = (self.salt << 16) ^ (self.ssrc << 64) ^ (i << 16)
        body = head + _ctr(self.key, iv, payload)
        return body + hmac.new(self.auth, body + struct.pack("!I", i >> 16), hashlib.sha1).digest()[:10]

    def rtcp(self, packet: bytes) -> bytes:
        self.cindex += 1
        i = self.cindex
        iv = (self.csalt << 16) ^ (self.ssrc << 64) ^ (i << 16)
        body = packet[:8] + _ctr(self.ckey, iv, packet[8:]) + struct.pack("!I", 0x80000000 | i)
        return body + hmac.new(self.cauth, body, hashlib.sha1).digest()[:10]
