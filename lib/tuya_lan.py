#!/usr/bin/env python3
# -*- coding: utf-8 -*-
"""
塗鴉 (Tuya) 廠內 Wi-Fi 局域網直連模組 (純 Python 3，零外部套件)
支援：
- 內建純 Python AES-128-ECB (PKCS7) 與 AES-128-GCM (AEAD)
- UDP 6666 / 6667 / 7000 區網自動掃描塗鴉裝置 (取得內網 IP、Device ID、協定版本)
- TCP 6668 直連查詢溫度 DP：完整支援 Tuya Protocol 3.3、3.4、3.5
"""
import hashlib
import hmac
import json
import os
import select
import socket
import struct
import time
import zlib

# ============================================================================
# 1. 純 Python AES-128 (ECB + GCM) — 不依賴 pycryptodome / cryptography
# ============================================================================
_SBOX = (
    0x63,0x7c,0x77,0x7b,0xf2,0x6b,0x6f,0xc5,0x30,0x01,0x67,0x2b,0xfe,0xd7,0xab,0x76,
    0xca,0x82,0xc9,0x7d,0xfa,0x59,0x47,0xf0,0xad,0xd4,0xa2,0xaf,0x9c,0xa4,0x72,0xc0,
    0xb7,0xfd,0x93,0x26,0x36,0x3f,0xf7,0xcc,0x34,0xa5,0xe5,0xf1,0x71,0xd8,0x31,0x15,
    0x04,0xc7,0x23,0xc3,0x18,0x96,0x05,0x9a,0x07,0x12,0x80,0xe2,0xeb,0x27,0xb2,0x75,
    0x09,0x83,0x2c,0x1a,0x1b,0x6e,0x5a,0xa0,0x52,0x3b,0xd6,0xb3,0x29,0xe3,0x2f,0x84,
    0x53,0xd1,0x00,0xed,0x20,0xfc,0xb1,0x5b,0x6a,0xcb,0xbe,0x39,0x4a,0x4c,0x58,0xcf,
    0xd0,0xef,0xaa,0xfb,0x43,0x4d,0x33,0x85,0x45,0xf9,0x02,0x7f,0x50,0x3c,0x9f,0xa8,
    0x51,0xa3,0x40,0x8f,0x92,0x9d,0x38,0xf5,0xbc,0xb6,0xda,0x21,0x10,0xff,0xf3,0xd2,
    0xcd,0x0c,0x13,0xec,0x5f,0x97,0x44,0x17,0xc4,0xa7,0x7e,0x3d,0x64,0x5d,0x19,0x73,
    0x60,0x81,0x4f,0xdc,0x22,0x2a,0x90,0x88,0x46,0xee,0xb8,0x14,0xde,0x5e,0x0b,0xdb,
    0xe0,0x32,0x3a,0x0a,0x49,0x06,0x24,0x5c,0xc2,0xd3,0xac,0x62,0x91,0x95,0xe4,0x79,
    0xe7,0xc8,0x37,0x6d,0x8d,0xd5,0x4e,0xa9,0x6c,0x56,0xf4,0xea,0x65,0x7a,0xae,0x08,
    0xba,0x78,0x25,0x2e,0x1c,0xa6,0xb4,0xc6,0xe8,0xdd,0x74,0x1f,0x4b,0xbd,0x8b,0x8a,
    0x70,0x3e,0xb5,0x66,0x48,0x03,0xf6,0x0e,0x61,0x35,0x57,0xb9,0x86,0xc1,0x1d,0x9e,
    0xe1,0xf8,0x98,0x11,0x69,0xd9,0x8e,0x94,0x9b,0x1e,0x87,0xe9,0xce,0x55,0x28,0xdf,
    0x8c,0xa1,0x89,0x0d,0xbf,0xe6,0x42,0x68,0x41,0x99,0x2d,0x0f,0xb0,0x54,0xbb,0x16,
)
_INV_SBOX = [0] * 256
for _i, _v in enumerate(_SBOX):
    _INV_SBOX[_v] = _i
_INV_SBOX = tuple(_INV_SBOX)

_RCON = (0x00, 0x01, 0x02, 0x04, 0x08, 0x10, 0x20, 0x40, 0x80, 0x1B, 0x36)


def _xtime(a):
    return ((a << 1) ^ 0x1B) & 0xFF if (a & 0x80) else (a << 1)


def _gmul(a, b):
    p = 0
    for _ in range(8):
        if b & 1:
            p ^= a
        hi = a & 0x80
        a = (a << 1) & 0xFF
        if hi:
            a ^= 0x1B
        b >>= 1
    return p


class AES128:
    def __init__(self, key: bytes):
        if len(key) != 16:
            raise ValueError("AES-128 key must be 16 bytes")
        self.rk = self._expand_key(key)

    @staticmethod
    def _expand_key(key: bytes):
        w = [list(key[i:i + 4]) for i in range(0, 16, 4)]
        for i in range(4, 44):
            temp = list(w[i - 1])
            if i % 4 == 0:
                temp = [_SBOX[temp[1]] ^ _RCON[i // 4], _SBOX[temp[2]], _SBOX[temp[3]], _SBOX[temp[0]]]
            w.append([w[i - 4][j] ^ temp[j] for j in range(4)])
        return [sum(w[r * 4:(r + 1) * 4], []) for r in range(11)]

    def encrypt_block(self, block: bytes) -> bytes:
        s = list(block)
        rk = self.rk
        for i in range(16):
            s[i] ^= rk[0][i]
        for rnd in range(1, 10):
            s = [_SBOX[b] for b in s]
            # ShiftRows (column-major)
            s = [
                s[0], s[5], s[10], s[15],
                s[4], s[9], s[14], s[3],
                s[8], s[13], s[2], s[7],
                s[12], s[1], s[6], s[11],
            ]
            # MixColumns
            for c in range(0, 16, 4):
                a0, a1, a2, a3 = s[c], s[c + 1], s[c + 2], s[c + 3]
                t = a0 ^ a1 ^ a2 ^ a3
                s[c] ^= t ^ _xtime(a0 ^ a1)
                s[c + 1] ^= t ^ _xtime(a1 ^ a2)
                s[c + 2] ^= t ^ _xtime(a2 ^ a3)
                s[c + 3] ^= t ^ _xtime(a3 ^ a0)
            k = rk[rnd]
            for i in range(16):
                s[i] ^= k[i]
        s = [_SBOX[b] for b in s]
        s = [
            s[0], s[5], s[10], s[15],
            s[4], s[9], s[14], s[3],
            s[8], s[13], s[2], s[7],
            s[12], s[1], s[6], s[11],
        ]
        k = rk[10]
        for i in range(16):
            s[i] ^= k[i]
        return bytes(s)

    def decrypt_block(self, block: bytes) -> bytes:
        s = list(block)
        rk = self.rk
        k = rk[10]
        for i in range(16):
            s[i] ^= k[i]
        for rnd in range(9, 0, -1):
            # InvShiftRows
            s = [
                s[0], s[13], s[10], s[7],
                s[4], s[1], s[14], s[11],
                s[8], s[5], s[2], s[15],
                s[12], s[9], s[6], s[3],
            ]
            s = [_INV_SBOX[b] for b in s]
            k = rk[rnd]
            for i in range(16):
                s[i] ^= k[i]
            # InvMixColumns
            for c in range(0, 16, 4):
                a0, a1, a2, a3 = s[c], s[c + 1], s[c + 2], s[c + 3]
                s[c] = _gmul(a0, 14) ^ _gmul(a1, 11) ^ _gmul(a2, 13) ^ _gmul(a3, 9)
                s[c + 1] = _gmul(a0, 9) ^ _gmul(a1, 14) ^ _gmul(a2, 11) ^ _gmul(a3, 13)
                s[c + 2] = _gmul(a0, 13) ^ _gmul(a1, 9) ^ _gmul(a2, 14) ^ _gmul(a3, 11)
                s[c + 3] = _gmul(a0, 11) ^ _gmul(a1, 13) ^ _gmul(a2, 9) ^ _gmul(a3, 14)
        s = [
            s[0], s[13], s[10], s[7],
            s[4], s[1], s[14], s[11],
            s[8], s[5], s[2], s[15],
            s[12], s[9], s[6], s[3],
        ]
        s = [_INV_SBOX[b] for b in s]
        k = rk[0]
        for i in range(16):
            s[i] ^= k[i]
        return bytes(s)


def pkcs7_pad(data: bytes) -> bytes:
    n = 16 - (len(data) % 16)
    return data + bytes([n]) * n


def pkcs7_unpad(data: bytes) -> bytes:
    if not data or len(data) % 16 != 0:
        raise ValueError("Invalid PKCS7 block length")
    n = data[-1]
    if n < 1 or n > 16 or data[-n:] != bytes([n]) * n:
        raise ValueError("Invalid PKCS7 padding")
    return data[:-n]


def aes_ecb_encrypt(key: bytes, data: bytes, pad: bool = True) -> bytes:
    aes = AES128(key)
    raw = pkcs7_pad(data) if pad else data
    return b"".join(aes.encrypt_block(raw[i:i + 16]) for i in range(0, len(raw), 16))


def aes_ecb_decrypt(key: bytes, data: bytes, unpad: bool = True) -> bytes:
    aes = AES128(key)
    out = b"".join(aes.decrypt_block(data[i:i + 16]) for i in range(0, len(data), 16))
    return pkcs7_unpad(out) if unpad else out


def _gf_mul(x: int, y: int) -> int:
    z = 0
    v = y
    for i in range(128):
        if (x >> (127 - i)) & 1:
            z ^= v
        if v & 1:
            v = (v >> 1) ^ (0xE1 << 120)
        else:
            v >>= 1
    return z


def _ghash(h: int, aad: bytes, ct: bytes) -> bytes:
    y = 0
    for chunk_src in (aad, ct):
        for i in range(0, len(chunk_src), 16):
            blk = chunk_src[i:i + 16]
            if len(blk) < 16:
                blk += b"\x00" * (16 - len(blk))
            y = _gf_mul(y ^ int.from_bytes(blk, "big"), h)
    len_blk = struct.pack(">QQ", len(aad) * 8, len(ct) * 8)
    y = _gf_mul(y ^ int.from_bytes(len_blk, "big"), h)
    return y.to_bytes(16, "big")


def aes_gcm_encrypt(key: bytes, iv: bytes, plaintext: bytes, aad: bytes = b""):
    if len(iv) != 12:
        raise ValueError("GCM IV must be 12 bytes")
    aes = AES128(key)
    h = int.from_bytes(aes.encrypt_block(b"\x00" * 16), "big")
    j0 = iv + b"\x00\x00\x00\x01"
    ctr = 2
    out = bytearray()
    for i in range(0, len(plaintext), 16):
        ks = aes.encrypt_block(iv + struct.pack(">I", ctr))
        ctr = (ctr + 1) & 0xFFFFFFFF
        blk = plaintext[i:i + 16]
        out.extend(a ^ b for a, b in zip(blk, ks))
    ct = bytes(out)
    s = _ghash(h, aad, ct)
    e_j0 = aes.encrypt_block(j0)
    tag = bytes(a ^ b for a, b in zip(e_j0, s))
    return ct, tag


def aes_gcm_decrypt(key: bytes, iv: bytes, ciphertext: bytes, tag: bytes, aad: bytes = b"") -> bytes:
    if len(iv) != 12:
        raise ValueError("GCM IV must be 12 bytes")
    aes = AES128(key)
    h = int.from_bytes(aes.encrypt_block(b"\x00" * 16), "big")
    j0 = iv + b"\x00\x00\x00\x01"
    s = _ghash(h, aad, ciphertext)
    e_j0 = aes.encrypt_block(j0)
    expected_tag = bytes(a ^ b for a, b in zip(e_j0, s))
    if not hmac.compare_digest(expected_tag, tag):
        raise ValueError("AES-GCM authentication tag mismatch")
    ctr = 2
    out = bytearray()
    for i in range(0, len(ciphertext), 16):
        ks = aes.encrypt_block(iv + struct.pack(">I", ctr))
        ctr = (ctr + 1) & 0xFFFFFFFF
        blk = ciphertext[i:i + 16]
        out.extend(a ^ b for a, b in zip(blk, ks))
    return bytes(out)


# ============================================================================
# 2. Tuya Local Protocol Framing (55AA for v3.3/3.4, 6699 for v3.5)
# ============================================================================
PREFIX_55AA = 0x000055AA
SUFFIX_55AA = 0x0000AA55
PREFIX_6699 = 0x00006699
SUFFIX_6699 = 0x00009966

CMD_SESS_KEY_NEG_START = 0x03
CMD_SESS_KEY_NEG_RESP = 0x04
CMD_SESS_KEY_NEG_FINISH = 0x05
CMD_CONTROL = 0x07
CMD_STATUS = 0x08
CMD_HEART_BEAT = 0x09
CMD_DP_QUERY = 0x0A
CMD_CONTROL_NEW = 0x0D
CMD_DP_QUERY_NEW = 0x10
CMD_UPDATEDPS = 0x12

UDP_KEY = hashlib.md5(b"yGAdlopoPVldABfn").digest()


def pack_55aa(seq: int, cmd: int, payload: bytes, hmac_key: bytes = None) -> bytes:
    if hmac_key is not None:
        header = struct.pack(">IIII", PREFIX_55AA, seq, cmd, len(payload) + 32 + 4)
        sig = hmac.new(hmac_key, header + payload, hashlib.sha256).digest()
        return header + payload + sig + struct.pack(">I", SUFFIX_55AA)
    header = struct.pack(">IIII", PREFIX_55AA, seq, cmd, len(payload) + 8)
    crc = zlib.crc32(header + payload) & 0xFFFFFFFF
    return header + payload + struct.pack(">II", crc, SUFFIX_55AA)


def unpack_55aa(buf: bytes, hmac_key: bytes = None):
    if len(buf) < 20:
        return None
    prefix, seq, cmd, length = struct.unpack(">IIII", buf[:16])
    if prefix != PREFIX_55AA:
        raise ValueError(f"Unexpected 55AA prefix: {prefix:#x}")
    total = 16 + length
    if len(buf) < total:
        return None
    frame = buf[:total]
    suffix = struct.unpack(">I", frame[-4:])[0]
    if suffix != SUFFIX_55AA:
        raise ValueError(f"Unexpected 55AA suffix: {suffix:#x}")
    if hmac_key is not None:
        if length < 36:
            raise ValueError("Short 3.4 frame")
        body = frame[16:-36]
        sig = frame[-36:-4]
        expected = hmac.new(hmac_key, frame[:-36], hashlib.sha256).digest()
        if not hmac.compare_digest(sig, expected):
            raise ValueError("3.4 HMAC verification failed")
    else:
        body = frame[16:-8]
        crc = struct.unpack(">I", frame[-8:-4])[0]
        expected = zlib.crc32(frame[:-8]) & 0xFFFFFFFF
        if crc != expected:
            raise ValueError("3.3 CRC32 verification failed")
    retcode = 0
    if len(body) >= 4:
        retcode = struct.unpack(">I", body[:4])[0]
        if retcode in (0, 1):
            body = body[4:]
    return seq, cmd, retcode, body, buf[total:]


def pack_6699(seq: int, cmd: int, plaintext: bytes, key: bytes, iv: bytes = None) -> bytes:
    iv = iv or os.urandom(12)
    length = 12 + len(plaintext) + 16
    aad = struct.pack(">HIII", 0, seq, cmd, length)
    ct, tag = aes_gcm_encrypt(key, iv, plaintext, aad)
    return struct.pack(">I", PREFIX_6699) + aad + iv + ct + tag + struct.pack(">I", SUFFIX_6699)


def unpack_6699(buf: bytes, key: bytes):
    if len(buf) < 22:
        return None
    prefix = struct.unpack(">I", buf[:4])[0]
    if prefix != PREFIX_6699:
        raise ValueError(f"Unexpected 6699 prefix: {prefix:#x}")
    unknown, seq, cmd, length = struct.unpack(">HIII", buf[4:18])
    total = 18 + length + 4
    if len(buf) < total:
        return None
    frame = buf[:total]
    suffix = struct.unpack(">I", frame[-4:])[0]
    if suffix != SUFFIX_6699:
        raise ValueError(f"Unexpected 6699 suffix: {suffix:#x}")
    aad = frame[4:18]
    iv = frame[18:30]
    ct = frame[30:-20]
    tag = frame[-20:-4]
    plain = aes_gcm_decrypt(key, iv, ct, tag, aad)
    retcode = 0
    if len(plain) >= 4:
        rc = struct.unpack(">I", plain[:4])[0]
        if rc in (0, 1):
            retcode = rc
            plain = plain[4:]
    return seq, cmd, retcode, plain, buf[total:]


# ============================================================================
# 3. UDP 區網廣播掃描 (Ports 6666, 6667, 7000)
# ============================================================================
def decode_udp_packet(raw: bytes):
    if not raw:
        return None
    # 嘗試直接明文 JSON (Port 6666)
    if raw.startswith(b"{"):
        try:
            return json.loads(raw.decode("utf-8"))
        except Exception:
            pass
    # 嘗試 55AA 封包 (Port 6667, v3.1~3.4)
    if len(raw) >= 20 and struct.unpack(">I", raw[:4])[0] == PREFIX_55AA:
        try:
            body = raw[20:-8]
            dec = aes_ecb_decrypt(UDP_KEY, body, unpad=True)
            return json.loads(dec.decode("utf-8"))
        except Exception:
            try:
                body = raw[16:-8]
                dec = aes_ecb_decrypt(UDP_KEY, body, unpad=True)
                return json.loads(dec.decode("utf-8"))
            except Exception:
                pass
    # 嘗試 6699 封包 (Port 7000, v3.5)
    if len(raw) >= 40 and struct.unpack(">I", raw[:4])[0] == PREFIX_6699:
        try:
            _, _, _, plain, _ = unpack_6699(raw, UDP_KEY)
            return json.loads(plain.decode("utf-8"))
        except Exception:
            pass
    return None


def discover_devices(timeout_sec: float = 3.5):
    """監聽區網內塗鴉裝置的 UDP 廣播 (6666/6667/7000)，回傳 dict[gwId] -> info"""
    found = {}
    socks = []
    for port in (6666, 6667, 7000):
        s = socket.socket(socket.AF_INET, socket.SOCK_DGRAM)
        s.setsockopt(socket.SOL_SOCKET, socket.SO_REUSEADDR, 1)
        if hasattr(socket, "SO_REUSEPORT"):
            try:
                s.setsockopt(socket.SOL_SOCKET, socket.SO_REUSEPORT, 1)
            except OSError:
                pass
        try:
            s.bind(("", port))
            s.setblocking(False)
            socks.append(s)
        except OSError:
            s.close()

    if not socks:
        return found

    deadline = time.time() + timeout_sec
    try:
        while time.time() < deadline:
            wait = max(0.05, min(0.25, deadline - time.time()))
            rlist, _, _ = select.select(socks, [], [], wait)
            for s in rlist:
                try:
                    raw, addr = s.recvfrom(4096)
                except OSError:
                    continue
                info = decode_udp_packet(raw)
                if isinstance(info, dict):
                    gid = info.get("gwId") or info.get("id")
                    if gid:
                        found[gid] = {
                            "gwId": gid,
                            "ip": info.get("ip") or addr[0],
                            "version": str(info.get("version") or "3.3"),
                            "productKey": info.get("productKey") or "",
                            "seenAt": int(time.time() * 1000),
                        }
    finally:
        for s in socks:
            s.close()
    return found


# ============================================================================
# 4. TCP 6668 區網直連查詢 DP (支援 3.3 / 3.4 / 3.5)
# ============================================================================
def _recv_frame(sock: socket.socket, mode: str, key: bytes, timeout: float = 4.0):
    sock.settimeout(timeout)
    buf = b""
    deadline = time.time() + timeout
    while time.time() < deadline:
        chunk = sock.recv(4096)
        if not chunk:
            break
        buf += chunk
        if mode == "6699":
            parsed = unpack_6699(buf, key)
        elif mode == "55aa_hmac":
            parsed = unpack_55aa(buf, hmac_key=key)
        else:
            parsed = unpack_55aa(buf, hmac_key=None)
        if parsed is not None:
            return parsed
    raise TimeoutError("裝置未在時限內回傳完整封包")


def _extract_json_dps(raw_bytes: bytes):
    idx = raw_bytes.find(b"{")
    if idx < 0:
        raise ValueError(f"找不到 JSON 回應: {raw_bytes[:40]!r}")
    end = raw_bytes.rfind(b"}")
    if end < idx:
        raise ValueError("JSON 回應不完整")
    obj = json.loads(raw_bytes[idx:end + 1].decode("utf-8", errors="ignore"))
    if isinstance(obj, dict):
        if isinstance(obj.get("dps"), dict):
            return obj["dps"]
        if isinstance(obj.get("data"), dict) and isinstance(obj["data"].get("dps"), dict):
            return obj["data"]["dps"]
    return obj


def _query_v33(ip: str, dev_id: str, key: bytes, port: int = 6668, timeout: float = 4.0):
    payload_json = json.dumps({"gwId": dev_id, "devId": dev_id, "uid": dev_id, "t": str(int(time.time()))}, separators=(",", ":")).encode("utf-8")
    enc = aes_ecb_encrypt(key, payload_json, pad=True)
    pkt = pack_55aa(1, CMD_DP_QUERY, enc, hmac_key=None)
    with socket.create_connection((ip, port), timeout=timeout) as sock:
        sock.sendall(pkt)
        _, _, _, body, _ = _recv_frame(sock, "55aa", key, timeout=timeout)
        if body.startswith(b"3.3"):
            body = body[15:]
        plain = aes_ecb_decrypt(key, body, unpad=True) if body and not body.startswith(b"{") else body
        return _extract_json_dps(plain)


def _query_v34(ip: str, dev_id: str, key: bytes, port: int = 6668, timeout: float = 4.0):
    local_nonce = os.urandom(16)
    with socket.create_connection((ip, port), timeout=timeout) as sock:
        # 1) SESS_KEY_NEG_START (0x03)
        enc_nonce = aes_ecb_encrypt(key, local_nonce, pad=True)
        sock.sendall(pack_55aa(1, CMD_SESS_KEY_NEG_START, enc_nonce, hmac_key=key))
        _, _, _, body, _ = _recv_frame(sock, "55aa_hmac", key, timeout=timeout)
        dec = aes_ecb_decrypt(key, body, unpad=True)
        if len(dec) < 48:
            raise ValueError(f"v3.4 交握回應長度異常: {len(dec)}")
        remote_nonce = dec[:16]
        remote_hmac = dec[16:48]
        if not hmac.compare_digest(remote_hmac, hmac.new(key, local_nonce, hashlib.sha256).digest()):
            raise ValueError("v3.4 裝置驗證失敗 (localKey 可能不正確)")

        # 2) SESS_KEY_NEG_FINISH (0x05)
        finish_hmac = hmac.new(key, remote_nonce, hashlib.sha256).digest()
        sock.sendall(pack_55aa(2, CMD_SESS_KEY_NEG_FINISH, aes_ecb_encrypt(key, finish_hmac, pad=True), hmac_key=key))

        # 3) 推導 Session Key = AES-ECB(local_key, local_nonce XOR remote_nonce)
        xored = bytes(a ^ b for a, b in zip(local_nonce, remote_nonce))
        sess_key = aes_ecb_encrypt(key, xored, pad=False)

        # 4) DP_QUERY_NEW (0x10)
        q_json = json.dumps({"protocol": 4, "t": int(time.time()), "data": {}}, separators=(",", ":")).encode("utf-8")
        sock.sendall(pack_55aa(3, CMD_DP_QUERY_NEW, aes_ecb_encrypt(sess_key, q_json, pad=True), hmac_key=sess_key))
        _, _, _, body, _ = _recv_frame(sock, "55aa_hmac", sess_key, timeout=timeout)
        plain = aes_ecb_decrypt(sess_key, body, unpad=True)
        if plain.startswith(b"3.4"):
            plain = plain[15:]
        return _extract_json_dps(plain)


def _query_v35(ip: str, dev_id: str, key: bytes, port: int = 6668, timeout: float = 4.0):
    local_nonce = os.urandom(16)
    with socket.create_connection((ip, port), timeout=timeout) as sock:
        # 1) SESS_KEY_NEG_START (0x03)
        sock.sendall(pack_6699(1, CMD_SESS_KEY_NEG_START, local_nonce, key))
        _, _, _, dec, _ = _recv_frame(sock, "6699", key, timeout=timeout)
        if len(dec) < 48:
            raise ValueError(f"v3.5 交握回應長度異常: {len(dec)}")
        remote_nonce = dec[:16]
        remote_hmac = dec[16:48]
        if not hmac.compare_digest(remote_hmac, hmac.new(key, local_nonce, hashlib.sha256).digest()):
            raise ValueError("v3.5 裝置驗證失敗 (localKey 可能不正確)")

        # 2) SESS_KEY_NEG_FINISH (0x05)
        finish_hmac = hmac.new(key, remote_nonce, hashlib.sha256).digest()
        sock.sendall(pack_6699(2, CMD_SESS_KEY_NEG_FINISH, finish_hmac, key))

        # 3) Session Key = AES-GCM(local_key, iv=local_nonce[:12], local_nonce XOR remote_nonce)[0]
        xored = bytes(a ^ b for a, b in zip(local_nonce, remote_nonce))
        sess_key, _ = aes_gcm_encrypt(key, local_nonce[:12], xored, b"")

        # 4) DP_QUERY_NEW (0x10)
        q_json = json.dumps({"protocol": 4, "t": int(time.time()), "data": {}}, separators=(",", ":")).encode("utf-8")
        sock.sendall(pack_6699(3, CMD_DP_QUERY_NEW, q_json, sess_key))
        _, _, _, plain, _ = _recv_frame(sock, "6699", sess_key, timeout=timeout)
        if plain.startswith(b"3.5"):
            plain = plain[15:]
        return _extract_json_dps(plain)


def query_device_dps(ip: str, dev_id: str, local_key: str, version: str = "auto", port: int = 6668, timeout: float = 5.0):
    """直接透過廠內 Wi-Fi TCP 6668 查詢裝置 DP 數值。回傳 (dps_dict, used_version)。"""
    if not ip or not local_key:
        raise ValueError("缺少裝置內網 IP 或 localKey")
    key = local_key.encode("utf-8") if isinstance(local_key, str) else local_key
    if len(key) != 16:
        raise ValueError(f"localKey 長度應為 16 碼，目前為 {len(key)} 碼")

    ver_order = []
    if version and version != "auto":
        # 已知協定版本 (例如 UDP 廣播已確認為 3.3)：優先對同版本重試一次，再嘗試其他版本
        ver_order.extend([str(version), str(version)])
    for v in ("3.3", "3.4", "3.5"):
        if v not in ver_order:
            ver_order.append(v)

    last_err = None
    for idx, v in enumerate(ver_order):
        try:
            if v == "3.3":
                return _query_v33(ip, dev_id, key, port=port, timeout=timeout), "3.3"
            if v == "3.4":
                return _query_v34(ip, dev_id, key, port=port, timeout=timeout), "3.4"
            if v == "3.5":
                return _query_v35(ip, dev_id, key, port=port, timeout=timeout), "3.5"
        except Exception as err:
            last_err = err
            if idx == 0 and len(ver_order) > 1 and ver_order[1] == v:
                time.sleep(0.4)
    raise RuntimeError(f"廠內直連 {ip}:{port} 失敗 ({last_err})")


def pick_lan_temperature(dps: dict, dp_id: str = "", divisor: float = 10.0):
    """從局域網回傳的 DPS dict（例如 {'1': 260, '9': 'c'}）挑出溫度並換算成 °C。"""
    if not isinstance(dps, dict) or not dps:
        raise ValueError(f"裝置未回傳有效 DPS: {dps}")
    # 1) 有指定 dpId 直接取用
    if dp_id and str(dp_id) in dps and isinstance(dps[str(dp_id)], (int, float)):
        raw = float(dps[str(dp_id)])
        return str(dp_id), raw, round(raw / divisor, 2)
    # 2) 塗鴉溫度感測器 (如 SNT957W-TDE) 預設 va_temperature 為 DP "1"
    if "1" in dps and isinstance(dps["1"], (int, float)) and not isinstance(dps["1"], bool):
        raw = float(dps["1"])
        return "1", raw, round(raw / divisor, 2)
    # 3) 退回找第一個合理溫度範圍的數值 DP
    for k, v in dps.items():
        if isinstance(v, (int, float)) and not isinstance(v, bool):
            c = v / divisor
            if -40 <= c <= 150:
                return str(k), float(v), round(c, 2)
    raise ValueError(f"在局域網 DPS 中找不到溫度欄位: {dps}")
