"""Biometric approval contract: isolated Store + real loopback HTTP; no device, no provider, no keychain.

Security seams: enrolment (one-time code, attestation policy), approve (ES256 over the challenge),
replay (single use), TTL (60 s, fail closed), deny/cancel (fail closed), voice re-pop (never approves).
"""
import base64
import hashlib
import json
import os
from pathlib import Path
import secrets
import shutil
import subprocess
import sys
import tempfile
import threading
import unittest
import urllib.error
import urllib.request

sys.path.insert(0, str(Path(__file__).resolve().parents[1]))
from z0live_desktop import biometric_approvals as ba
from z0live_desktop.core import Store, builtin_tools
from z0live_desktop.server import Handler, Server

# Independent P-256 signer for tests (its own arithmetic, not the module's).
_P = 2**256 - 2**224 + 2**192 + 2**96 - 1
_N = 0xFFFFFFFF00000000FFFFFFFFFFFFFFFFBCE6FAADA7179E84F3B9CAC2FC632551
_G = (0x6B17D1F2E12C4247F8BCE6E563A440F277037D812DEB33A0F4A13945D898C296,
      0x4FE342E2FE1A7F9B8EE7EB4A7C0F9E162BCE33576B315ECECBB6406837BF51F5)


def _jadd(p, q):
    if p is None:
        return q
    if q is None:
        return p
    if p[0] == q[0] and (p[1] + q[1]) % _P == 0:
        return None
    if p == q:
        m = (3 * p[0] * p[0] - 3) * pow(2 * p[1], _P - 2, _P)
    else:
        m = (q[1] - p[1]) * pow(q[0] - p[0], _P - 2, _P)
    x = (m * m - p[0] - q[0]) % _P
    return x, (m * (p[0] - x) - p[1]) % _P


def _jmul(k, p):
    out = None
    for bit in bin(k)[2:]:
        out = _jadd(out, out)
        if bit == "1":
            out = _jadd(out, p)
    return out


class Key:
    def __init__(self):
        self.d = secrets.randbelow(_N - 1) + 1
        x, y = _jmul(self.d, _G)
        point = b"\x04" + x.to_bytes(32, "big") + y.to_bytes(32, "big")
        # SubjectPublicKeyInfo header for id-ecPublicKey / prime256v1 (RFC 5480), then the BIT STRING.
        self.spki = bytes.fromhex("3059301306072a8648ce3d020106082a8648ce3d030107034200") + point

    def sign(self, message: bytes, der=True) -> str:
        e = int.from_bytes(hashlib.sha256(message).digest(), "big")
        while True:
            k = secrets.randbelow(_N - 1) + 1
            r = _jmul(k, _G)[0] % _N
            s = pow(k, _N - 2, _N) * (e + r * self.d) % _N
            if r and s:
                break
        if not der:
            return base64.b64encode(r.to_bytes(32, "big") + s.to_bytes(32, "big")).decode()

        def integer(v):
            raw = v.to_bytes(33, "big").lstrip(b"\x00")
            raw = b"\x00" + raw if raw[0] & 0x80 else raw
            return b"\x02" + bytes([len(raw)]) + raw

        body = integer(r) + integer(s)
        return base64.b64encode(b"\x30" + bytes([len(body)]) + body).decode()


# --- tiny DER *encoder* to build Android-style attestation leaves -----------------------------
def tlv(tag: bytes, value: bytes) -> bytes:
    n = len(value)
    length = bytes([n]) if n < 0x80 else bytes([0x80 | ((n.bit_length() + 7) // 8)]) + n.to_bytes((n.bit_length() + 7) // 8, "big")
    return tag + length + value


def ctx(num: int, value: bytes) -> bytes:
    """Explicit context-specific constructed tag [num], high-tag form when needed."""
    if num < 31:
        return tlv(bytes([0xA0 | num]), value)
    digits = []
    while num:
        digits.insert(0, num & 0x7F)
        num >>= 7
    tag = bytes([0xBF] + [d | 0x80 for d in digits[:-1]] + [digits[-1]])
    return tlv(tag, value)


def integer(v: int) -> bytes:
    return tlv(b"\x02", v.to_bytes(max(1, (v.bit_length() + 8) // 8), "big"))


def leaf_cert(spki: bytes, challenge: bytes, level=1, biometric=True, no_auth=False, timeout=None, extension=True):
    hw = b""
    if no_auth:
        hw += ctx(503, b"\x05\x00")
    hw += ctx(504, integer(2 if biometric else 1))
    if timeout is not None:
        hw += ctx(505, integer(timeout))
    desc = tlv(b"\x30", integer(300) + tlv(b"\x0a", bytes([level])) + integer(300) + tlv(b"\x0a", bytes([level]))
               + tlv(b"\x04", challenge) + tlv(b"\x04", b"") + tlv(b"\x30", b"") + tlv(b"\x30", hw))
    oid = tlv(b"\x06", bytes.fromhex("2b06010401d679020111"))
    exts = ctx(3, tlv(b"\x30", tlv(b"\x30", oid + tlv(b"\x04", desc)))) if extension else b""
    algo = tlv(b"\x30", tlv(b"\x06", bytes.fromhex("2a8648ce3d040302")))
    name = tlv(b"\x30", tlv(b"\x31", tlv(b"\x30", tlv(b"\x06", b"\x55\x04\x03") + tlv(b"\x0c", b"Android Keystore Key"))))
    validity = tlv(b"\x30", tlv(b"\x17", b"700101000000Z") + tlv(b"\x18", b"20480101000000Z"))
    tbs = tlv(b"\x30", ctx(0, integer(2)) + integer(1) + algo + name + validity + name + spki + exts)
    return tlv(b"\x30", tbs + algo + tlv(b"\x03", b"\x00" + tlv(b"\x30", integer(1) + integer(1))))


class Base(unittest.TestCase):
    def setUp(self):
        self.tmp = tempfile.TemporaryDirectory(dir=os.environ.get("TMPDIR"))
        self.addCleanup(self.tmp.cleanup)
        self.store = Store(self.tmp.name)
        self.addCleanup(self.store.close)
        self.now = 1_796_600_000.0
        self.pushed = []
        self.store.approvals.clock = lambda: self.now
        self.store.approvals.push = lambda a: self.pushed.append(a) or ["test"]
        self.hermes = self.store.authenticate(self.store.pair("hermes"))

    def enroll(self, key=None, hardware=True, **attest):
        key = key or Key()
        code = self.store.approvals.mint_enroll_code("S22+ canary", base="https://studio.example.ts.net")["code"]
        body = {"code": code, "public_key": base64.b64encode(key.spki).decode()}
        if hardware:
            chain = [leaf_cert(key.spki, hashlib.sha256(code.encode()).digest(), **attest)]
            body["attestation_chain"] = [base64.b64encode(c).decode() for c in chain]
        else:
            body["assurance"] = "keystore-wrapped"
        out = self.store.approvals.enroll(body)
        return key, out

    def request(self, **body):
        return self.store.approvals.create(self.hermes, {"kind": "deploy", "title": "Deploy z0live", "detail": "main@cfb66fa", **body})

    def approve(self, approval, key, key_id, **kw):
        return self.store.approvals.decide(self.hermes, approval["id"], {
            "decision": "approve", "key_id": key_id, "signature": key.sign(approval["challenge"].encode(), **kw)})


class CryptoTests(unittest.TestCase):
    def test_verifies_openssl_signature_and_rejects_tampering(self):
        # Produced once with: openssl ecparam -name prime256v1 -genkey; openssl dgst -sha256 -sign
        pub = base64.b64decode("MFkwEwYHKoZIzj0CAQYIKoZIzj0DAQcDQgAETRUaf2yeW6mDpuH7QQFUSKjJoxqMBctm13ExMRdjOjYjxN+oDzml+4PUfoSwbjiUMg7Ep1uBlcjhcEWxrt8FfQ==")
        sig = base64.b64decode("MEYCIQDkCqKThAEB1Gm8IXYmSde8PEiOiSaulV9D9dgFfX5OoQIhALyjdflB5P8e04fmVeqoX7J2YSXGyAS8N+LiXaj4PA3e")
        msg = b"z0live-approval/v1\napr_0123456789abcdef\nfixture-nonce\napprove\n00\n1796600000"
        point = ba.parse_spki(pub)
        self.assertTrue(ba.es256_verify(point, msg, sig))
        self.assertFalse(ba.es256_verify(point, msg.replace(b"approve", b"apprOve"), sig))
        self.assertFalse(ba.es256_verify(point, msg, sig[:-1] + bytes([sig[-1] ^ 1])))
        self.assertFalse(ba.es256_verify(point, msg, b"\x30\x00"))

    def test_test_signer_agrees_with_openssl(self):
        openssl = shutil.which("openssl")
        if not openssl:
            self.skipTest("openssl not installed")
        key = Key()
        msg = b"cross-check"
        with tempfile.TemporaryDirectory(dir=os.environ.get("TMPDIR")) as d:
            Path(d, "pub.der").write_bytes(key.spki)
            Path(d, "msg").write_bytes(msg)
            Path(d, "sig").write_bytes(base64.b64decode(key.sign(msg)))
            out = subprocess.run([openssl, "dgst", "-sha256", "-verify", "pub.der", "-keyform", "DER", "-signature", "sig", "msg"],
                                 cwd=d, capture_output=True, text=True)
        self.assertIn("Verified OK", out.stdout)

    def test_rejects_off_curve_and_non_p256_keys(self):
        good = Key().spki
        with self.assertRaises(ValueError):
            ba.parse_spki(good[:-1] + bytes([good[-1] ^ 1]))
        with self.assertRaises(ValueError):
            ba.parse_spki(good.replace(bytes.fromhex("2a8648ce3d030107"), bytes.fromhex("2b81040022000000")[:8]))


class EnrollTests(Base):
    def test_hardware_key_enrols_once_and_gets_a_device_token(self):
        key, out = self.enroll()
        self.assertEqual(out["assurance"], "hardware")
        self.assertTrue(self.store.authenticate(out["token"]))
        listed = self.store.approvals.keys()
        self.assertEqual([k["key_id"] for k in listed], [out["key_id"]])
        self.assertNotIn("spki", listed[0])
        self.assertEqual(listed[0]["attestation"], {"security_level": "tee", "root": "unpinned"})

    def test_enroll_code_is_single_use_and_expires(self):
        key = Key()
        code = self.store.approvals.mint_enroll_code("phone")["code"]
        body = {"code": code, "public_key": base64.b64encode(key.spki).decode(), "assurance": "keystore-wrapped"}
        self.store.approvals.enroll(body)
        with self.assertRaises(ba.ApprovalError) as err:
            self.store.approvals.enroll(body)
        self.assertEqual(err.exception.status, 403)
        late = self.store.approvals.mint_enroll_code("phone")["code"]
        self.now += ba.ENROLL_TTL + 1
        with self.assertRaises(ba.ApprovalError):
            self.store.approvals.enroll({**body, "code": late})

    def test_attestation_must_prove_hardware_per_use_biometric_for_this_enrolment(self):
        for bad in (dict(level=0), dict(biometric=False), dict(no_auth=True), dict(timeout=30), dict(extension=False)):
            with self.subTest(bad=bad), self.assertRaises(ba.ApprovalError) as err:
                self.enroll(**bad)
            self.assertEqual(err.exception.status, 403)
        # A chain made for another enrolment (challenge mismatch) or another key is refused.
        key = Key()
        code = self.store.approvals.mint_enroll_code("phone")["code"]
        other = leaf_cert(Key().spki, hashlib.sha256(code.encode()).digest())
        with self.assertRaises(ba.ApprovalError):
            self.store.approvals.enroll({"code": code, "public_key": base64.b64encode(key.spki).decode(),
                                         "attestation_chain": [base64.b64encode(other).decode()]})
        self.assertEqual(self.store.approvals.keys(), [])

    def test_strongbox_and_pinned_root(self):
        key = Key()
        code = self.store.approvals.mint_enroll_code("phone")["code"]
        leaf = leaf_cert(key.spki, hashlib.sha256(code.encode()).digest(), level=2)
        root_spki = ba._find_spki_and_extension(leaf)[0]
        old = os.environ.get("Z0LIVE_ATTESTATION_ROOTS")
        os.environ["Z0LIVE_ATTESTATION_ROOTS"] = hashlib.sha256(root_spki).hexdigest()
        self.addCleanup(lambda: os.environ.pop("Z0LIVE_ATTESTATION_ROOTS") if old is None else os.environ.update(Z0LIVE_ATTESTATION_ROOTS=old))
        out = self.store.approvals.enroll({"code": code, "public_key": base64.b64encode(key.spki).decode(),
                                           "attestation_chain": [base64.b64encode(leaf).decode()]})
        self.assertEqual(self.store.approvals.keys()[0]["attestation"], {"security_level": "strongbox", "root": "pinned"})
        self.assertEqual(out["assurance"], "hardware")
        os.environ["Z0LIVE_ATTESTATION_ROOTS"] = "00" * 32
        with self.assertRaises(ba.ApprovalError):
            self.enroll()


class ApprovalTests(Base):
    def setUp(self):
        super().setUp()
        self.key, out = self.enroll()
        self.key_id = out["key_id"]

    def test_fingerprint_signature_approves_and_is_pushed_to_the_phone(self):
        approval = self.request()
        self.assertEqual(approval["status"], "pending")
        self.assertEqual(approval["ttl_remaining"], 60)
        self.assertEqual(self.pushed[0]["id"], approval["id"])
        self.assertEqual(approval["challenge"].split("\n")[0], "z0live-approval/v1")
        decided = self.approve(approval, self.key, self.key_id)
        self.assertEqual((decided["status"], decided["key_id"], decided["reason"]), ("approved", self.key_id, "biometric"))
        self.assertEqual(self.store.approvals.get(self.hermes, approval["id"])["status"], "approved")

    def test_raw_compact_signature_is_accepted(self):
        approval = self.request()
        self.assertEqual(self.approve(approval, self.key, self.key_id, der=False)["status"], "approved")

    def test_replay_is_refused(self):
        approval = self.request()
        body = {"decision": "approve", "key_id": self.key_id, "signature": self.key.sign(approval["challenge"].encode())}
        self.store.approvals.decide(self.hermes, approval["id"], body)
        with self.assertRaises(ba.ApprovalError) as err:
            self.store.approvals.decide(self.hermes, approval["id"], body)
        self.assertEqual(err.exception.status, 409)
        # The same signature cannot approve a different request either (fresh nonce + id).
        other = self.request()
        with self.assertRaises(ba.ApprovalError) as err:
            self.store.approvals.decide(self.hermes, other["id"], body)
        self.assertEqual(err.exception.status, 403)
        self.assertEqual(self.store.approvals.get(self.hermes, other["id"])["status"], "pending")

    def test_expires_after_60_seconds_and_fails_closed(self):
        approval = self.request()
        self.now += 60
        with self.assertRaises(ba.ApprovalError) as err:
            self.approve(approval, self.key, self.key_id)
        self.assertEqual(err.exception.status, 410)
        got = self.store.approvals.get(self.hermes, approval["id"])
        self.assertEqual((got["status"], got["reason"]), ("expired", "timeout"))
        self.assertEqual(self.store.approvals.pending(self.hermes)["approvals"], [])
        with self.assertRaises(ValueError):
            self.request(ttl=61)

    def test_cancel_denies_without_a_signature(self):
        approval = self.request()
        out = self.store.approvals.decide(self.hermes, approval["id"], {"decision": "deny", "reason": "cancelled"})
        self.assertEqual((out["status"], out["reason"]), ("denied", "cancelled"))
        with self.assertRaises(ba.ApprovalError):
            self.approve(approval, self.key, self.key_id)

    def test_wrong_key_bad_signature_and_revoked_key_never_approve(self):
        approval = self.request()
        with self.assertRaises(ba.ApprovalError):
            self.approve(approval, Key(), self.key_id)  # enrolled key id, attacker's signature
        with self.assertRaises(ba.ApprovalError):
            self.store.approvals.decide(self.hermes, approval["id"], {"decision": "approve", "key_id": self.key_id})
        with self.assertRaises(ba.ApprovalError):
            self.store.approvals.decide(self.hermes, approval["id"], {"decision": "approve", "key_id": self.key_id, "signature": "!!"})
        got = self.store.approvals.get(self.hermes, approval["id"])
        self.assertEqual((got["status"], got["reason"]), ("denied", "bad_signatures"))
        fresh = self.request()
        self.store.approvals.revoke_key(self.key_id)
        with self.assertRaises(ba.ApprovalError) as err:
            self.approve(fresh, self.key, self.key_id)
        self.assertEqual(err.exception.status, 403)

    def test_sudo_needs_a_hardware_key_not_a_wrapped_software_key(self):
        soft, out = self.enroll(hardware=False)
        sudo = self.request(kind="sudo", title="sudo launchctl kickstart")
        with self.assertRaises(ba.ApprovalError) as err:
            self.approve(sudo, soft, out["key_id"])
        self.assertIn("hardware", str(err.exception))
        self.assertEqual(self.approve(sudo, self.key, self.key_id)["status"], "approved")
        deploy = self.request()
        self.assertEqual(self.approve(deploy, soft, out["key_id"])["status"], "approved")

    def test_concurrent_decisions_have_exactly_one_winner(self):
        approval = self.request()
        sig = self.key.sign(approval["challenge"].encode())
        results = []

        def go():
            try:
                results.append(self.store.approvals.decide(self.hermes, approval["id"], {"decision": "approve", "key_id": self.key_id, "signature": sig})["status"])
            except ba.ApprovalError as exc:
                results.append(exc.status)

        threads = [threading.Thread(target=go) for _ in range(8)]
        [t.start() for t in threads]
        [t.join() for t in threads]
        self.assertEqual(sorted(map(str, results)), ["409"] * 7 + ["approved"])

    def test_voice_repops_the_sheet_but_never_approves(self):
        merge = self.request(kind="merge", title="Merge PR 26", detail="kvnloo/elements#26")
        self.request()
        self.pushed.clear()
        names = {t["name"] for t in builtin_tools()}
        self.assertTrue({"approval_prompt", "approval_status"} <= names)
        out = ba.execute(self.store.approvals, "approval_prompt", {"request": "merge PR 26"})
        self.assertEqual((out["ok"], out["id"]), (True, merge["id"]))
        self.assertEqual([a["id"] for a in self.pushed], [merge["id"]])
        self.assertEqual(self.store.approvals.get(self.hermes, merge["id"])["status"], "pending")
        status = ba.execute(self.store.approvals, "approval_status", {})
        self.assertEqual({a["status"] for a in status["approvals"]}, {"pending"})

    def test_default_push_queues_inbox_and_adb_intent_is_shell_safe(self):
        self.store.approvals.push = self.store.approvals._default_push
        old = os.environ.pop("Z0LIVE_APPROVAL_ADB_SERIAL", None)
        self.addCleanup(lambda: old is not None and os.environ.update(Z0LIVE_APPROVAL_ADB_SERIAL=old))
        approval = self.request(title="Deploy z0live; rm -rf / `x` $(y)")
        self.assertEqual(approval["pushed"], ["inbox"])
        inbox = self.store.inbox(self.hermes)["messages"]
        self.assertEqual(inbox[-1]["action"], "biometric_approval")
        self.assertEqual(inbox[-1]["params"]["challenge"], approval["challenge"])
        argv = ba.intent_command(approval)
        title = argv[argv.index("title") + 1]
        self.assertEqual(title, "'Deploy z0live rm -rf / x y'")
        challenge = base64.b64decode(argv[argv.index("challenge_b64") + 1]).decode()
        self.assertEqual(challenge, approval["challenge"])


class HttpTests(Base):
    def setUp(self):
        super().setUp()
        self.server = Server(("127.0.0.1", 0), Handler)
        self.server.store = self.store
        self.server.stop = threading.Event()
        self.server.origins = set()
        self.server.sse_clients = 0
        self.server.sse_lock = threading.Lock()
        threading.Thread(target=self.server.serve_forever, daemon=True).start()
        self.addCleanup(self.server.server_close)
        self.addCleanup(self.server.shutdown)
        self.base = f"http://127.0.0.1:{self.server.server_port}"
        self.token = self.store.pair("hermes-http")

    def call(self, method, path, body=None, token=None):
        req = urllib.request.Request(self.base + path, method=method,
                                     data=None if body is None else json.dumps(body).encode(),
                                     headers={"Content-Type": "application/json", **({"Authorization": "Bearer " + token} if token else {})})
        try:
            with urllib.request.urlopen(req, timeout=10) as resp:
                return resp.status, json.loads(resp.read())
        except urllib.error.HTTPError as err:
            return err.code, json.loads(err.read())

    def test_end_to_end_over_http(self):
        key = Key()
        code = self.store.approvals.mint_enroll_code("canary")["code"]
        chain = [base64.b64encode(leaf_cert(key.spki, hashlib.sha256(code.encode()).digest())).decode()]
        status, enrolled = self.call("POST", "/v1/approvals/enroll", {"code": code, "public_key": base64.b64encode(key.spki).decode(), "attestation_chain": chain})
        self.assertEqual(status, 200, enrolled)
        self.assertEqual(self.call("POST", "/v1/approvals/enroll", {"code": code, "public_key": base64.b64encode(key.spki).decode()})[0], 403)
        phone = enrolled["token"]
        self.assertEqual(self.call("POST", "/v1/approvals/pending", {"title": "x"})[0], 401)
        status, approval = self.call("POST", "/v1/approvals/pending", {"kind": "merge", "title": "Merge PR 26"}, self.token)
        self.assertEqual(status, 200, approval)
        status, listed = self.call("GET", "/v1/approvals/pending", token=phone)
        self.assertEqual([a["id"] for a in listed["approvals"]], [approval["id"]])
        waiter = {}
        t = threading.Thread(target=lambda: waiter.update(r=self.call("GET", f"/v1/approvals/{approval['id']}?wait=10", token=self.token)))
        t.start()
        sig = key.sign(listed["approvals"][0]["challenge"].encode())
        status, decided = self.call("POST", f"/v1/approvals/{approval['id']}/decide", {"decision": "approve", "key_id": enrolled["key_id"], "signature": sig}, phone)
        self.assertEqual((status, decided["status"]), (200, "approved"))
        t.join(10)
        self.assertEqual(waiter["r"][1]["status"], "approved")
        status, again = self.call("POST", f"/v1/approvals/{approval['id']}/decide", {"decision": "approve", "key_id": enrolled["key_id"], "signature": sig}, phone)
        self.assertEqual(status, 409)
        self.assertEqual(self.call("GET", "/v1/approvals/apr_ffffffffffffffff", token=phone)[0], 404)


if __name__ == "__main__":
    unittest.main()
