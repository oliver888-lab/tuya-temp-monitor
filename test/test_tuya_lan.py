#!/usr/bin/env python3
# -*- coding: utf-8 -*-
import hashlib
import hmac
import json
import os
import socket
import struct
import sys
import threading
import unittest

sys.path.insert(0, os.path.join(os.path.dirname(__file__), "..", "lib"))
import tuya_lan as tl


class TestCryptoNIST(unittest.TestCase):
    def test_aes128_ecb_fips197(self):
        # FIPS-197 Appendix B test vector
        key = bytes.fromhex("2b7e151628aed2a6abf7158809cf4f3c")
        pt = bytes.fromhex("3243f6a8885a308d313198a2e0370734")
        expected = bytes.fromhex("3925841d02dc09fbdc118597196a0b32")
        ct = tl.aes_ecb_encrypt(key, pt, pad=False)
        self.assertEqual(ct, expected)
        self.assertEqual(tl.aes_ecb_decrypt(key, ct, unpad=False), pt)

    def test_aes128_gcm_nist(self):
        # NIST GCM Test Case 4 (with AAD)
        key = bytes.fromhex("feffe9928665731c6d6a8f9467308308")
        iv = bytes.fromhex("cafebabefacedbaddecaf888")
        pt = bytes.fromhex(
            "d9313225f88406e5a55909c5aff5269a"
            "86a7a9531534f7da2e4c303d8a318a72"
            "1c3c0c95956809532fcf0e2449a6b525"
            "b16aedf5aa0de657ba637b39"
        )
        aad = bytes.fromhex("feedfacedeadbeeffeedfacedeadbeefabaddad2")
        expected_ct = bytes.fromhex(
            "42831ec2217774244b7221b784d0d49c"
            "e3aa212f2c02a4e035c17e2329aca12e"
            "21d514b25466931c7d8f6a5aac84aa05"
            "1ba30b396a0aac973d58e091"
        )
        expected_tag = bytes.fromhex("5bc94fbc3221a5db94fae95ae7121a47")
        ct, tag = tl.aes_gcm_encrypt(key, iv, pt, aad)
        self.assertEqual(ct, expected_ct)
        self.assertEqual(tag, expected_tag)
        self.assertEqual(tl.aes_gcm_decrypt(key, iv, ct, tag, aad), pt)
        with self.assertRaises(ValueError):
            tl.aes_gcm_decrypt(key, iv, ct, b"\x00" * 16, aad)


class TestTuyaLanProtocols(unittest.TestCase):
    def _run_mock_device(self, version: str, local_key: bytes, dps_resp: dict):
        client_sock, server_sock = socket.socketpair()

        def worker():
            with server_sock:
                if version == "3.3":
                    data = server_sock.recv(4096)
                    seq, cmd, _, body, _ = tl.unpack_55aa(data)
                    resp_json = json.dumps({"dps": dps_resp}).encode("utf-8")
                    enc = tl.aes_ecb_encrypt(local_key, resp_json, pad=True)
                    server_sock.sendall(tl.pack_55aa(seq, cmd, struct.pack(">I", 0) + enc))
                elif version == "3.4":
                    seq, cmd, _, body, _ = tl.unpack_55aa(server_sock.recv(4096), hmac_key=local_key)
                    c_nonce = tl.aes_ecb_decrypt(local_key, body, unpad=True)
                    r_nonce = b"0123456789abcdef"
                    resp_plain = r_nonce + hmac.new(local_key, c_nonce, hashlib.sha256).digest()
                    server_sock.sendall(tl.pack_55aa(seq, tl.CMD_SESS_KEY_NEG_RESP, struct.pack(">I", 0) + tl.aes_ecb_encrypt(local_key, resp_plain, pad=True), hmac_key=local_key))
                    sess_key = tl.aes_ecb_encrypt(local_key, bytes(a ^ b for a, b in zip(c_nonce, r_nonce)), pad=False)
                    buf = b""
                    while len(buf) < 60:
                        buf += server_sock.recv(4096)
                    _, _, _, _, rest = tl.unpack_55aa(buf, hmac_key=local_key)
                    while not rest:
                        rest += server_sock.recv(4096)
                    seq2, cmd2, _, body2, _ = tl.unpack_55aa(rest, hmac_key=sess_key)
                    resp_json = b"3.4" + b"\x00" * 12 + json.dumps({"dps": dps_resp}).encode("utf-8")
                    server_sock.sendall(tl.pack_55aa(seq2, cmd2, struct.pack(">I", 0) + tl.aes_ecb_encrypt(sess_key, resp_json, pad=True), hmac_key=sess_key))
                elif version == "3.5":
                    seq, cmd, _, c_nonce, _ = tl.unpack_6699(server_sock.recv(4096), local_key)
                    r_nonce = b"fedcba9876543210"
                    resp_plain = struct.pack(">I", 0) + r_nonce + hmac.new(local_key, c_nonce, hashlib.sha256).digest()
                    server_sock.sendall(tl.pack_6699(seq, tl.CMD_SESS_KEY_NEG_RESP, resp_plain, local_key))
                    sess_key, _ = tl.aes_gcm_encrypt(local_key, c_nonce[:12], bytes(a ^ b for a, b in zip(c_nonce, r_nonce)), b"")
                    buf = server_sock.recv(4096)
                    _, _, _, _, rest = tl.unpack_6699(buf, local_key)
                    while not rest:
                        rest += server_sock.recv(4096)
                    seq2, cmd2, _, _, _ = tl.unpack_6699(rest, sess_key)
                    resp_plain2 = struct.pack(">I", 0) + b"3.5" + b"\x00" * 12 + json.dumps({"dps": dps_resp}).encode("utf-8")
                    server_sock.sendall(tl.pack_6699(seq2, cmd2, resp_plain2, sess_key))

        t = threading.Thread(target=worker, daemon=True)
        t.start()
        return client_sock, t

    def test_v33_v34_v35_roundtrip(self):
        key = b"1234567890abcdef"
        orig_create = socket.create_connection
        try:
            for ver in ("3.3", "3.4", "3.5"):
                csock, t = self._run_mock_device(ver, key, {"1": 498, "9": "c"})
                socket.create_connection = lambda addr, timeout=None, _s=csock: _s
                dps, used_ver = tl.query_device_dps("10.35.39.88", "a370b732376574a5aeltn4", key.decode(), version=ver, port=6668, timeout=3.0)
                t.join(timeout=2)
                self.assertEqual(used_ver, ver)
                dp_id, raw, val = tl.pick_lan_temperature(dps, divisor=10.0)
                self.assertEqual((dp_id, raw, val), ("1", 498.0, 49.8))
        finally:
            socket.create_connection = orig_create

    def test_udp_decode_6667_and_7000(self):
        sample = json.dumps({"ip": "10.35.39.88", "gwId": "a370b732376574a5aeltn4", "version": "3.4"}).encode("utf-8")
        # 55AA broadcast (6667)
        enc = tl.aes_ecb_encrypt(tl.UDP_KEY, sample, pad=True)
        pkt_55aa = tl.pack_55aa(0, 0x13, struct.pack(">I", 0) + enc)
        decoded = tl.decode_udp_packet(pkt_55aa)
        self.assertEqual(decoded["ip"], "10.35.39.88")
        # 6699 broadcast (7000)
        pkt_6699 = tl.pack_6699(0, 0x13, struct.pack(">I", 0) + sample, tl.UDP_KEY)
        decoded2 = tl.decode_udp_packet(pkt_6699)
        self.assertEqual(decoded2["gwId"], "a370b732376574a5aeltn4")


class TestDualTrackFailover(unittest.TestCase):
    def test_auto_failover_and_recovery(self):
        sys.path.insert(0, os.path.join(os.path.dirname(__file__), ".."))
        import local_server as ls

        # Isolate state so test does not touch real data/state.json
        orig_save = ls.save_state
        orig_authed = ls.tuya_authed
        orig_lan_query = ls.tuya_lan.query_device_dps
        orig_state = ls.STATE.copy()
        try:
            ls.save_state = lambda: None
            ls.CFG["mock"] = False
            ls.CFG["tuya"]["accessId"] = "test_id"
            ls.CFG["tuya"]["accessSecret"] = "test_secret"
            dev_id = "a370b732376574a5aeltn4"
            ls.STATE["sensors"] = {}
            ls.STATE["days"] = {}
            ls.STATE["lanMeta"] = {
                s["deviceId"]: {"localKey": "1234567890abcdef", "lanIp": "10.35.39.88", "lanVersion": "3.4"}
                for s in ls.CFG["sensors"] if s.get("deviceId")
            }
            ls.STATE["dualMode"] = "auto"

            # 1) LAN OK in auto mode -> uses LAN FIRST (48.6C) with ZERO cloud calls!
            cloud_calls = []
            def track_cloud(path, method="GET", body=None):
                cloud_calls.append(path)
                return [{"id": dev_id, "status": [{"code": "va_temperature", "value": 512}]}]
            ls.tuya_authed = track_cloud
            ls.tuya_lan.query_device_dps = lambda *a, **kw: ({"1": 486}, "3.4")
            ls.poll_once()
            st = ls.STATE["sensors"]["line1-s3"]
            self.assertEqual(st["source"], "lan")
            self.assertEqual(st["latest"]["v"], 48.6)
            self.assertEqual(len(cloud_calls), 0)

            # 2) LAN fails during working hours (07:00~19:00) -> falls back to cloud (51.2C)
            orig_is_rec = ls.is_record_time
            ls.is_record_time = lambda ts: True
            def fail_lan(*a, **kw):
                raise RuntimeError("LAN unreachable")
            ls.tuya_lan.query_device_dps = fail_lan
            ls.poll_once()
            st = ls.STATE["sensors"]["line1-s3"]
            self.assertEqual(st["source"], "cloud")
            self.assertEqual(st["latest"]["v"], 51.2)
            self.assertGreater(len(cloud_calls), 0)

            # 3) LAN fails OUTSIDE working hours (19:00~07:00) -> ZERO cloud calls!
            cloud_calls.clear()
            ls.is_record_time = lambda ts: False
            ls.poll_once()
            self.assertEqual(len(cloud_calls), 0)

            # 4) LAN recovers -> back to LAN (49.1C) with zero cloud calls
            ls.is_record_time = orig_is_rec
            ls.tuya_lan.query_device_dps = lambda *a, **kw: ({"1": 491}, "3.4")
            ls.poll_once()
            st = ls.STATE["sensors"]["line1-s3"]
            self.assertEqual(st["source"], "lan")
            self.assertEqual(st["latest"]["v"], 49.1)
            self.assertEqual(len(cloud_calls), 0)
            self.assertEqual(ls.build_dual_summary()["activeTrack"], "lan")
        finally:
            ls.save_state = orig_save
            ls.tuya_authed = orig_authed
            ls.tuya_lan.query_device_dps = orig_lan_query
            ls.STATE.clear()
            ls.STATE.update(orig_state)

    def test_vault_aes_gcm_and_hmac_signature(self):
        sys.path.insert(0, os.path.join(os.path.dirname(__file__), ".."))
        import local_server as ls

        secret_obj = {"ingestKey": "deadbeef" * 8, "lanKeys": {"dev1": "1234567890abcdef"}}
        blob = ls.encrypt_vault_bytes(secret_obj)
        # Ensure plaintext secrets are NOT present in ciphertext
        self.assertNotIn(b"1234567890abcdef", blob)
        self.assertNotIn(b"deadbeef", blob)
        self.assertEqual(ls.decrypt_vault_bytes(blob), secret_obj)

        # Tampering 1 byte must fail GCM authentication tag
        tampered = bytearray(blob)
        tampered[-1] ^= 0x01
        with self.assertRaises(ValueError):
            ls.decrypt_vault_bytes(bytes(tampered))

        # HMAC derivation & signing check
        ik = ls.derive_ingest_key("sample-admin-key")
        self.assertEqual(len(ik), 64)
        self.assertNotEqual(ik, "sample-admin-key")
        sig1 = ls.sign_ingest_request(ik, "1700000000000", '{"readings":[]}')
        sig2 = ls.sign_ingest_request(ik, "1700000000000", '{"readings":[]}')
        sig3 = ls.sign_ingest_request(ik, "1700000000001", '{"readings":[]}')
        self.assertEqual(sig1, sig2)
        self.assertNotEqual(sig1, sig3)


if __name__ == "__main__":
    unittest.main(verbosity=2)
