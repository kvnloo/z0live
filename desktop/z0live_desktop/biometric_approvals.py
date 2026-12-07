"""Biometric 1-tap approvals: a fingerprint on the phone signs a short-lived, single-use challenge.

Flow (docs/biometric-approvals.md):
  1. Enrol once, zero typing: `z0live approvals enroll` mints a one-time code (5 min) shown as a QR /
     written to NFC / pushed over adb as `z0approve://enroll?url=..&code=..`. The phone makes a P-256
     key that only signs after BIOMETRIC_STRONG auth and posts its public key (+ Android key
     attestation chain) to the unauthenticated `POST /v1/approvals/enroll`; the code is the credential
     and is burnt on first use. The reply carries a device bearer token for the decide calls.
  2. Hermes/z0live asks: `POST /v1/approvals/pending` {kind, title, detail}. The broker stores a
     random nonce, a 60 s expiry and a digest of what is being approved, then pushes it to the phone.
  3. The owner touches the sensor: the phone signs `challenge` (ES256) and posts
     `POST /v1/approvals/<id>/decide` {decision: approve, key_id, signature}.
  4. The requester long-polls `GET /v1/approvals/<id>?wait=25` and acts only on `approved`.

Security invariants (tests/test_biometric_approvals.py):
  - approve needs a valid ES256 signature by an enrolled, unrevoked key over this approval's challenge;
  - one decision per approval: a second decide (replay) is 409, decided atomically in SQLite;
  - 60 s TTL; anything undecided at expiry is `expired` (= not approved); cancel/timeout fail closed;
  - deny needs no signature (refusing is always safe); 3 bad signatures deny the request;
  - never logs nonces, signatures, codes or tokens.

Crypto is pure stdlib (no new dependency): NIST P-256 ECDSA verify over SHA-256.
"""
from __future__ import annotations

import base64
import hashlib
import hmac
import json
import logging
import os
import re
import secrets
import shutil
import subprocess
import threading
import time
import uuid
from pathlib import Path
from urllib.parse import urlencode

LOG = logging.getLogger("z0live.approvals")

DOMAIN = "z0live-approval/v1"
TTL = 60
MAX_TTL = 60
ENROLL_TTL = 300
MAX_BAD_SIGNATURES = 3
KINDS = ("sudo", "deploy", "merge", "secret", "payment", "tool", "other")
STATES = ("pending", "approved", "denied", "expired")
ASSURANCE = ("hardware", "keystore-wrapped")  # ranked strongest first
PHONE_ACTIVITY = "com.z0.phoneutils/.BiometricApproveActivity"


class ApprovalError(Exception):
    """An approval request that must be answered with a specific HTTP status."""

    def __init__(self, status: int, message: str):
        super().__init__(message)
        self.status = status


# --------------------------------------------------------------------------------------------
# NIST P-256 (secp256r1) ECDSA verification, SEC 1 / FIPS 186-4. Affine arithmetic is plenty fast
# for one signature per human approval (~10 ms).
P = 0xFFFFFFFF00000001000000000000000000000000FFFFFFFFFFFFFFFFFFFFFFFF
A = P - 3
B = 0x5AC635D8AA3A93E7B3EBBD55769886BC651D06B0CC53B0F63BCE3C3E27D2604B
N = 0xFFFFFFFF00000000FFFFFFFFFFFFFFFFBCE6FAADA7179E84F3B9CAC2FC632551
G = (
    0x6B17D1F2E12C4247F8BCE6E563A440F277037D812DEB33A0F4A13945D898C296,
    0x4FE342E2FE1A7F9B8EE7EB4A7C0F9E162BCE33576B315ECECBB6406837BF51F5,
)
EC_PUBLIC_KEY_OID = bytes.fromhex("2a8648ce3d0201")  # 1.2.840.10045.2.1
PRIME256V1_OID = bytes.fromhex("2a8648ce3d030107")  # 1.2.840.10045.3.1.7
KEY_ATTESTATION_OID = bytes.fromhex("2b06010401d679020111")  # 1.3.6.1.4.1.11129.2.1.17


def _on_curve(pt) -> bool:
    x, y = pt
    return 0 <= x < P and 0 <= y < P and (y * y - (x * x * x + A * x + B)) % P == 0


def _add(p1, p2):
    if p1 is None:
        return p2
    if p2 is None:
        return p1
    (x1, y1), (x2, y2) = p1, p2
    if x1 == x2:
        if (y1 + y2) % P == 0:
            return None
        lam = (3 * x1 * x1 + A) * pow(2 * y1, -1, P) % P
    else:
        lam = (y2 - y1) * pow(x2 - x1, -1, P) % P
    x3 = (lam * lam - x1 - x2) % P
    return x3, (lam * (x1 - x3) - y1) % P


def _mul(k, pt):
    acc = None
    while k:
        if k & 1:
            acc = _add(acc, pt)
        pt = _add(pt, pt)
        k >>= 1
    return acc


def es256_verify(point, message: bytes, signature: bytes) -> bool:
    """True iff `signature` (DER or raw r||s) is a valid ECDSA-SHA256 signature of `message`."""
    try:
        r, s = _parse_signature(signature)
    except ValueError:
        return False
    if not (1 <= r < N and 1 <= s < N) or not _on_curve(point):
        return False
    e = int.from_bytes(hashlib.sha256(message).digest(), "big")
    w = pow(s, -1, N)
    xy = _add(_mul(e * w % N, G), _mul(r * w % N, point))
    return xy is not None and xy[0] % N == r


# --------------------------------------------------------------------------------------------
# Minimal strict DER reader (definite lengths, high tag numbers) for SPKI, signatures and the
# Android KeyDescription extension.


def _tlv(data: bytes, i: int):
    """Return (tag_class, constructed, tag_number, value, next_index)."""
    if i >= len(data):
        raise ValueError("truncated DER")
    first = data[i]
    i += 1
    number = first & 0x1F
    if number == 0x1F:
        number = 0
        while True:
            if i >= len(data):
                raise ValueError("truncated DER tag")
            byte = data[i]
            i += 1
            number = (number << 7) | (byte & 0x7F)
            if not byte & 0x80:
                break
    if i >= len(data):
        raise ValueError("truncated DER length")
    length = data[i]
    i += 1
    if length & 0x80:
        count = length & 0x7F
        if not 1 <= count <= 4 or i + count > len(data):
            raise ValueError("bad DER length")
        length = int.from_bytes(data[i : i + count], "big")
        i += count
    if i + length > len(data):
        raise ValueError("truncated DER value")
    return first >> 6, bool(first & 0x20), number, data[i : i + length], i + length


def _children(value: bytes):
    out, i = [], 0
    while i < len(value):
        cls, cons, num, val, i = _tlv(value, i)
        out.append((cls, cons, num, val))
    return out


def _der_int(value: bytes) -> int:
    if not value:
        raise ValueError("empty INTEGER")
    return int.from_bytes(value, "big", signed=True)


def _parse_signature(sig: bytes):
    if len(sig) == 64:  # IEEE P1363 r||s (WebCrypto / @noble/curves compact)
        return int.from_bytes(sig[:32], "big"), int.from_bytes(sig[32:], "big")
    cls, cons, num, value, end = _tlv(sig, 0)
    if end != len(sig) or (cls, cons, num) != (0, True, 16):
        raise ValueError("signature must be a DER SEQUENCE")
    parts = _children(value)
    if len(parts) != 2 or any(p[:3] != (0, False, 2) for p in parts):
        raise ValueError("signature must hold two INTEGERs")
    return _der_int(parts[0][3]), _der_int(parts[1][3])


def parse_spki(der: bytes):
    """SubjectPublicKeyInfo (P-256, uncompressed) -> (x, y). Raises ValueError otherwise."""
    cls, cons, num, value, end = _tlv(der, 0)
    if end != len(der) or (cls, cons, num) != (0, True, 16):
        raise ValueError("public key must be a DER SubjectPublicKeyInfo")
    parts = _children(value)
    if len(parts) != 2 or parts[0][:3] != (0, True, 16) or parts[1][:3] != (0, False, 3):
        raise ValueError("malformed SubjectPublicKeyInfo")
    algo = [c[3] for c in _children(parts[0][3]) if c[:3] == (0, False, 6)]
    if algo != [EC_PUBLIC_KEY_OID, PRIME256V1_OID]:
        raise ValueError("public key must be EC P-256")
    bits = parts[1][3]
    if len(bits) != 66 or bits[0] != 0 or bits[1] != 4:
        raise ValueError("public key must be an uncompressed P-256 point")
    point = (int.from_bytes(bits[2:34], "big"), int.from_bytes(bits[34:], "big"))
    if not _on_curve(point):
        raise ValueError("public key is not on P-256")
    return point


def _find_spki_and_extension(cert: bytes):
    """From an X.509 certificate: (SPKI DER, KeyDescription extension value or None)."""
    _, _, _, cert_value, _ = _tlv(cert, 0)
    tbs = _children(cert_value)[0]
    fields = _children(tbs[3])
    spki = None
    ext_value = None
    for cls, cons, num, val in fields:
        if (cls, cons, num) == (0, True, 16) and spki is None:
            inner = _children(val)
            if len(inner) == 2 and inner[1][:3] == (0, False, 3) and inner[0][:3] == (0, True, 16):
                # SubjectPublicKeyInfo is the only SEQUENCE{SEQUENCE, BIT STRING} in TBSCertificate.
                spki = _encode(0x30, val)
        if (cls, cons, num) == (2, True, 3):  # [3] extensions
            for ext in _children(_children(val)[0][3]):
                parts = _children(ext[3])
                if parts and parts[0][3] == KEY_ATTESTATION_OID:
                    ext_value = parts[-1][3]
    if spki is None:
        raise ValueError("certificate has no SubjectPublicKeyInfo")
    return spki, ext_value


def _encode(tag: int, value: bytes) -> bytes:
    n = len(value)
    if n < 0x80:
        return bytes([tag, n]) + value
    raw = n.to_bytes((n.bit_length() + 7) // 8, "big")
    return bytes([tag, 0x80 | len(raw)]) + raw + value


def parse_key_description(ext: bytes) -> dict:
    """Android KeyDescription -> the facts the approval policy needs.

    attestationSecurityLevel: 0 Software, 1 TrustedEnvironment, 2 StrongBox.
    hardwareEnforced tags: [503] noAuthRequired, [504] userAuthType (bit 2 = fingerprint/biometric),
    [505] authTimeout (absent = per-use auth), [506] allowWhileOnBody.
    """
    _, _, _, value, _ = _tlv(ext, 0)
    parts = _children(value)
    if len(parts) < 8:
        raise ValueError("KeyDescription too short")
    level = _der_int(parts[1][3])
    challenge = parts[4][3]
    hardware = {num: val for cls, cons, num, val in _children(parts[7][3]) if cls == 2}
    user_auth_type = None
    if 504 in hardware:
        _, _, _, inner, _ = _tlv(hardware[504], 0)
        user_auth_type = _der_int(inner)
    timeout = None
    if 505 in hardware:
        _, _, _, inner, _ = _tlv(hardware[505], 0)
        timeout = _der_int(inner)
    return {
        "security_level": {0: "software", 1: "tee", 2: "strongbox"}.get(level, "unknown"),
        "challenge": challenge,
        "no_auth_required": 503 in hardware,
        "biometric": bool(user_auth_type and user_auth_type & 2),
        "auth_timeout": timeout,
    }


def assess_attestation(chain: list[bytes], spki: bytes, code_digest: bytes) -> dict:
    """Decide what an Android key attestation chain proves about the enrolled key.

    The leaf must certify exactly this public key, carry the KeyDescription for this enrolment
    (attestationChallenge = sha256(enroll code)), live in TEE/StrongBox and require a strong
    biometric on every use. Root pinning is optional (`Z0LIVE_ATTESTATION_ROOTS`: newline separated
    sha256 hex of trusted root SPKIs); without it the result is `attested-unpinned`, which still
    binds the key to the one-time code the owner minted.
    """
    if not chain:
        raise ValueError("attestation chain required")
    leaf_spki, ext = _find_spki_and_extension(chain[0])
    if leaf_spki != spki:
        raise ValueError("attestation leaf does not certify this key")
    if ext is None:
        raise ValueError("attestation leaf lacks the Android KeyDescription")
    desc = parse_key_description(ext)
    if desc["security_level"] not in {"tee", "strongbox"}:
        raise ValueError("key is not hardware-backed")
    if not hmac.compare_digest(desc["challenge"], code_digest):
        raise ValueError("attestation challenge does not match this enrolment")
    if desc["no_auth_required"] or not desc["biometric"] or desc["auth_timeout"] not in (None, 0):
        raise ValueError("key must require a strong biometric on every use")
    roots = {
        line.strip().lower()
        for line in os.environ.get("Z0LIVE_ATTESTATION_ROOTS", "").replace(",", "\n").splitlines()
        if line.strip()
    }
    root_spki = _find_spki_and_extension(chain[-1])[0]
    pinned = hashlib.sha256(root_spki).hexdigest() in roots
    if roots and not pinned:
        raise ValueError("attestation root is not trusted")
    return {"security_level": desc["security_level"], "root": "pinned" if pinned else "unpinned"}


def _b64(value: str, limit: int = 8192) -> bytes:
    if not isinstance(value, str) or not value or len(value) > limit:
        raise ValueError("expected base64 text")
    value = value.strip().replace("-", "+").replace("_", "/")
    try:
        return base64.b64decode(value + "=" * (-len(value) % 4), validate=True)
    except (ValueError, base64.binascii.Error) as exc:
        raise ValueError("invalid base64") from exc


def challenge_text(approval: dict) -> str:
    """The exact UTF-8 string the phone signs to approve. Binds id, nonce, decision, payload, expiry."""
    return "\n".join(
        [DOMAIN, approval["id"], approval["nonce"], "approve", approval["action_digest"], str(int(approval["expires_at"]))]
    )


def action_digest(kind: str, title: str, detail: str) -> str:
    canonical = json.dumps({"kind": kind, "title": title, "detail": detail}, sort_keys=True, separators=(",", ":"), ensure_ascii=False)
    return hashlib.sha256(canonical.encode()).hexdigest()


# --------------------------------------------------------------------------------------------


class BiometricApprovals:
    """Approval requests in the broker's SQLite; enrolled keys and enrol codes in private JSON."""

    def __init__(self, store, clock=time.time, push=None):
        self.store = store
        self.clock = clock
        self.push = push if push is not None else self._default_push
        self.changed = threading.Condition()
        self.keys_path = Path(store.directory) / "approval_keys.json"
        self.codes_path = Path(store.directory) / "approval_enroll.json"
        self.lock_path = Path(store.directory) / ".approvals.lock"
        with store.connect() as db:
            db.execute(
                """CREATE TABLE IF NOT EXISTS biometric_approvals(
                  id TEXT PRIMARY KEY, requester TEXT NOT NULL, kind TEXT NOT NULL, title TEXT NOT NULL,
                  detail TEXT NOT NULL, action_digest TEXT NOT NULL, nonce TEXT NOT NULL,
                  min_assurance TEXT NOT NULL, created REAL NOT NULL, expires REAL NOT NULL,
                  status TEXT NOT NULL DEFAULT 'pending', decided REAL, key_id TEXT, decided_by TEXT,
                  bad_signatures INTEGER NOT NULL DEFAULT 0, reason TEXT)"""
            )

    # -- private JSON state -------------------------------------------------------------------
    def _read(self, path):
        try:
            return json.loads(path.read_text())
        except (OSError, ValueError):
            return []

    def _write(self, path, value):
        from .core import atomic

        atomic(path, value)

    def keys(self):
        return [
            {k: v for k, v in key.items() if k != "spki"}
            for key in self._read(self.keys_path)
        ]

    def revoke_key(self, key_id):
        from .core import file_lock

        with file_lock(self.lock_path):
            keys = self._read(self.keys_path)
            hit = [k for k in keys if k["key_id"] == key_id]
            if not hit:
                raise LookupError("key not found")
            for key in hit:
                key["revoked"] = True
            self._write(self.keys_path, keys)
        return {"key_id": key_id, "revoked": True}

    # -- enrolment (zero typing) ----------------------------------------------------------------
    def mint_enroll_code(self, label: str, base: str = "") -> dict:
        """One-time enrol code for QR / NFC / adb handoff. Only its sha256 is stored."""
        from .core import file_lock, text

        label = text(label, 80)
        code = secrets.token_urlsafe(24)
        now = self.clock()
        with file_lock(self.lock_path):
            codes = [c for c in self._read(self.codes_path) if c["expires_at"] > now and not c.get("used")]
            codes.append({"sha256": hashlib.sha256(code.encode()).hexdigest(), "label": label, "expires_at": now + ENROLL_TTL})
            self._write(self.codes_path, codes)
        link = "z0approve://enroll?" + urlencode({"url": base, "code": code, "label": label}) if base else None
        return {"code": code, "expires_at": int(now + ENROLL_TTL), "link": link}

    def enroll(self, body) -> dict:
        """Unauthenticated: the one-time code is the credential. Registers a P-256 key, mints a device token."""
        if not isinstance(body, dict):
            raise ValueError("expected object")
        allowed = {"code", "public_key", "label", "attestation_chain", "assurance", "platform"}
        if set(body) - allowed:
            raise ValueError("unexpected enroll fields")
        code = body.get("code")
        if not isinstance(code, str) or not 16 <= len(code) <= 128:
            raise ApprovalError(403, "enroll code invalid or expired")
        spki = _b64(body.get("public_key"), 512)
        parse_spki(spki)  # P-256, on-curve, uncompressed
        chain_raw = body.get("attestation_chain") or []
        if not isinstance(chain_raw, list) or len(chain_raw) > 8:
            raise ValueError("attestation_chain must be a list of base64 DER certificates")
        chain = [_b64(c, 16384) for c in chain_raw]
        digest = hashlib.sha256(code.encode()).digest()
        from .core import file_lock, text

        now = self.clock()
        with file_lock(self.lock_path):
            codes = self._read(self.codes_path)
            entry = next(
                (c for c in codes if hmac.compare_digest(c["sha256"], digest.hex()) and not c.get("used") and c["expires_at"] > now),
                None,
            )
            if entry is None:
                raise ApprovalError(403, "enroll code invalid or expired")
            entry["used"] = True  # burnt even if the key below is rejected: a code is one attempt
            self._write(self.codes_path, codes)
        if chain:
            try:
                attestation = assess_attestation(chain, spki, digest)
            except ValueError as exc:
                raise ApprovalError(403, f"attestation rejected: {exc}") from None
            assurance = "hardware"
        else:
            # expo-secure-store path: key at rest is wrapped by a biometric-bound Keystore key.
            if body.get("assurance") != "keystore-wrapped":
                raise ApprovalError(403, "attestation_chain required (or declare assurance=keystore-wrapped)")
            attestation, assurance = None, "keystore-wrapped"
        label = text(body.get("label") or entry["label"], 80)
        token = self.store.pair(f"approvals:{label}")
        device = self.store.authenticate(token)
        key = {
            "key_id": "k_" + uuid.uuid4().hex[:16],
            "label": label,
            "platform": str(body.get("platform") or "android")[:20],
            "device": device,
            "spki": base64.b64encode(spki).decode(),
            "fingerprint": hashlib.sha256(spki).hexdigest()[:16],
            "assurance": assurance,
            "attestation": attestation,
            "created_at": now,
            "revoked": False,
        }
        with file_lock(self.lock_path):
            keys = self._read(self.keys_path)
            keys.append(key)
            self._write(self.keys_path, keys)
        LOG.info("approval key enrolled key_id=%s assurance=%s", key["key_id"], assurance)
        return {"key_id": key["key_id"], "token": token, "device_id": device, "assurance": assurance, "fingerprint": key["fingerprint"]}

    # -- approvals -------------------------------------------------------------------------------
    def _row(self, row) -> dict:
        approval = {
            "id": row["id"],
            "kind": row["kind"],
            "title": row["title"],
            "detail": row["detail"],
            "action_digest": row["action_digest"],
            "nonce": row["nonce"],
            "min_assurance": row["min_assurance"],
            "created_at": row["created"],
            "expires_at": int(row["expires"]),
            "status": row["status"],
            "decided_at": row["decided"],
            "key_id": row["key_id"],
            "reason": row["reason"],
        }
        approval["challenge"] = challenge_text(approval)
        approval["ttl_remaining"] = max(0, int(row["expires"] - self.clock())) if row["status"] == "pending" else 0
        return approval

    def _expire(self, db):
        now = self.clock()
        cur = db.execute(
            "UPDATE biometric_approvals SET status='expired', decided=?, reason='timeout' WHERE status='pending' AND expires<=?",
            (now, now),
        )
        return cur.rowcount

    def create(self, device: str, body) -> dict:
        if not isinstance(body, dict) or set(body) - {"kind", "title", "detail", "ttl", "min_assurance"}:
            raise ValueError("approval takes kind, title, detail, optional ttl and min_assurance")
        from .core import text

        kind = body.get("kind", "other")
        if kind not in KINDS:
            raise ValueError(f"kind must be one of {', '.join(KINDS)}")
        title = text(body.get("title"), 140)
        detail = body.get("detail") or ""
        if not isinstance(detail, str) or len(detail) > 2000:
            raise ValueError("detail must be text up to 2000 characters")
        ttl = body.get("ttl", TTL)
        if not isinstance(ttl, int) or isinstance(ttl, bool) or not 5 <= ttl <= MAX_TTL:
            raise ValueError(f"ttl must be 5..{MAX_TTL} seconds")
        min_assurance = body.get("min_assurance") or ("hardware" if kind in {"sudo", "secret", "payment"} else "keystore-wrapped")
        if min_assurance not in ASSURANCE:
            raise ValueError("min_assurance must be hardware or keystore-wrapped")
        now = self.clock()
        ident = "apr_" + secrets.token_hex(8)
        with self.store.connect() as db:
            db.execute(
                "INSERT INTO biometric_approvals(id,requester,kind,title,detail,action_digest,nonce,min_assurance,created,expires) VALUES(?,?,?,?,?,?,?,?,?,?)",
                (ident, device, kind, title, detail, action_digest(kind, title, detail), secrets.token_urlsafe(24), min_assurance, now, now + ttl),
            )
            row = db.execute("SELECT * FROM biometric_approvals WHERE id=?", (ident,)).fetchone()
        approval = self._row(row)
        try:
            approval["pushed"] = self.push(approval)
        except Exception:  # noqa: BLE001 - a failed push leaves it pending; it simply expires (fail closed)
            LOG.exception("approval push failed id=%s", ident)
            approval["pushed"] = []
        return approval

    def pending(self, device: str) -> dict:
        with self.store.connect() as db:
            self._expire(db)
            rows = db.execute("SELECT * FROM biometric_approvals WHERE status='pending' ORDER BY created").fetchall()
        return {"approvals": [self._row(r) for r in rows]}

    def get(self, device: str, ident: str, wait: float = 0) -> dict:
        if not isinstance(ident, str) or not re.fullmatch(r"apr_[0-9a-f]{16}", ident):
            raise LookupError("approval not found")
        deadline = time.monotonic() + max(0.0, min(float(wait), 30.0))
        while True:
            with self.store.connect() as db:
                self._expire(db)
                row = db.execute("SELECT * FROM biometric_approvals WHERE id=?", (ident,)).fetchone()
            if not row:
                raise LookupError("approval not found")
            remaining = deadline - time.monotonic()
            if row["status"] != "pending" or remaining <= 0:
                return self._row(row)
            with self.changed:
                self.changed.wait(min(remaining, 0.5))

    def _key(self, key_id):
        return next((k for k in self._read(self.keys_path) if k["key_id"] == key_id and not k.get("revoked")), None)

    def decide(self, device: str, ident: str, body) -> dict:
        if not isinstance(body, dict) or set(body) - {"decision", "key_id", "signature", "reason"}:
            raise ValueError("decide takes decision, key_id, signature, optional reason")
        decision = body.get("decision")
        if decision not in {"approve", "deny"}:
            raise ValueError("decision must be approve or deny")
        current = self.get(device, ident)
        if current["status"] == "expired":
            raise ApprovalError(410, "approval expired")
        if current["status"] != "pending":
            raise ApprovalError(409, f"approval already {current['status']}")
        now = self.clock()
        if decision == "deny":
            reason = str(body.get("reason") or "denied")[:40]
            return self._finish(ident, "denied", now, None, device, reason)
        key = self._key(body.get("key_id"))
        if key is None:
            raise ApprovalError(403, "unknown or revoked approval key")
        if ASSURANCE.index(key["assurance"]) > ASSURANCE.index(current["min_assurance"]):
            raise ApprovalError(403, f"{current['kind']} needs a {current['min_assurance']} key")
        try:
            signature = _b64(body.get("signature"), 256)
        except ValueError:
            signature = b""
        point = parse_spki(base64.b64decode(key["spki"]))
        if not signature or not es256_verify(point, current["challenge"].encode(), signature):
            with self.store.connect() as db:
                db.execute(
                    "UPDATE biometric_approvals SET bad_signatures=bad_signatures+1 WHERE id=? AND status='pending'",
                    (ident,),
                )
                bad = db.execute("SELECT bad_signatures FROM biometric_approvals WHERE id=?", (ident,)).fetchone()[0]
            if bad >= MAX_BAD_SIGNATURES:
                self._finish(ident, "denied", now, None, device, "bad_signatures")
            LOG.warning("approval signature rejected id=%s key_id=%s", ident, key["key_id"])
            raise ApprovalError(403, "signature does not verify")
        return self._finish(ident, "approved", now, key["key_id"], device, "biometric")

    def _finish(self, ident, status, now, key_id, device, reason):
        with self.store.connect() as db:
            cur = db.execute(
                "UPDATE biometric_approvals SET status=?, decided=?, key_id=?, decided_by=?, reason=? WHERE id=? AND status='pending' AND expires>?",
                (status, now, key_id, device, reason, ident, now),
            )
            if cur.rowcount != 1:  # lost a race with another decision or with expiry
                self._expire(db)
                row = db.execute("SELECT status FROM biometric_approvals WHERE id=?", (ident,)).fetchone()
                raise ApprovalError(410 if row and row[0] == "expired" else 409, "approval already decided")
            row = db.execute("SELECT * FROM biometric_approvals WHERE id=?", (ident,)).fetchone()
        with self.changed:
            self.changed.notify_all()
        LOG.info("approval %s id=%s kind=%s", status, ident, row["kind"])
        return self._row(row)

    # -- push to the phone ------------------------------------------------------------------------
    def _default_push(self, approval: dict) -> list[str]:
        """Inbox message for Elements, plus an adb intent to z0 Controls when configured.

        `Z0LIVE_APPROVAL_ADB_SERIAL` names the phone that gets the translucent fingerprint sheet
        (set it to the canary while testing; never the S25 Ultra's display 0 from an agent).
        """
        sent = []
        self.store.publish(
            f"Approve {approval['title']}? Touch the fingerprint sensor.",
            "biometric_approval",
            {k: approval[k] for k in ("id", "kind", "title", "detail", "expires_at", "challenge", "min_assurance")},
            source=f"approval:{approval['id']}:{secrets.token_hex(4)}",  # each push (incl. voice re-pop) is new
        )
        sent.append("inbox")
        serial = os.environ.get("Z0LIVE_APPROVAL_ADB_SERIAL", "").strip()
        adb = shutil.which("adb")
        if serial and adb:
            cmd = intent_command(approval)
            subprocess.run([adb, "-s", serial, "shell", *cmd], stdout=subprocess.DEVNULL, stderr=subprocess.DEVNULL, timeout=10, check=False)
            sent.append("adb")
        return sent

    # -- voice ------------------------------------------------------------------------------------
    def prompt(self, request: str) -> dict:
        """Voice first factor: "approve the deploy" re-pops the fingerprint sheet for the best match."""
        words = set(re.findall(r"[a-z0-9]+", (request or "").lower())) - {"approve", "the", "a", "please", "it", "yes", "ok"}
        rows = self.pending("voice")["approvals"]
        if not rows:
            return {"ok": False, "say": "Nothing is waiting for approval."}

        def score(a):
            hay = set(re.findall(r"[a-z0-9]+", f"{a['kind']} {a['title']} {a['detail']}".lower()))
            return (len(words & hay), a["created_at"])

        best = max(rows, key=score)
        if words and score(best)[0] == 0 and len(rows) > 1:
            return {"ok": False, "say": f"{len(rows)} approvals are waiting; which one?", "titles": [a["title"] for a in rows]}
        pushed = self.push(best)
        return {
            "ok": True,
            "id": best["id"],
            "pushed": pushed,
            "say": f"Touch the sensor to approve {best['title']}.",
            "note": "Not approved until the fingerprint confirms; check approval status before saying it is done.",
        }


def intent_command(approval: dict) -> list[str]:
    """`am start` argv for the translucent z0 Controls sheet (no secrets: the challenge is public)."""
    return [
        "am", "start", "-n", PHONE_ACTIVITY,
        "-a", "com.z0.phoneutils.APPROVE",
        "--es", "id", approval["id"],
        "--es", "kind", approval["kind"],
        "--es", "title", _shell_safe(approval["title"]),
        "--es", "detail", _shell_safe(approval["detail"][:300]),
        "--es", "challenge_b64", base64.b64encode(approval["challenge"].encode()).decode(),
        "--el", "expires_at", str(int(approval["expires_at"])),
    ]


def _shell_safe(value: str) -> str:
    """adb shell re-joins argv with spaces on the device; keep titles to a quoted-safe alphabet."""
    return "'" + re.sub(r"[^A-Za-z0-9 #._:/@+-]", "", value)[:200] + "'"


TOOLS = [
    {
        "type": "function",
        "name": "approval_prompt",
        "description": "He said 'approve the deploy' / 'merge PR 26' / 'yes do it' for something Hermes is waiting on: pop the fingerprint sheet on his phone for the matching pending approval. Voice alone never approves; say 'touch the sensor' and only report it done after approval_status says approved.",
        "parameters": {"type": "object", "properties": {"request": {"type": "string"}}, "required": ["request"], "additionalProperties": False},
    },
    {
        "type": "function",
        "name": "approval_status",
        "description": "List approvals waiting for his fingerprint and recent decisions.",
        "parameters": {"type": "object", "properties": {}, "additionalProperties": False},
    },
]
NAMES = {t["name"] for t in TOOLS}


def execute(approvals: BiometricApprovals, name: str, args: dict) -> dict:
    if name == "approval_prompt":
        if set(args) != {"request"} or not isinstance(args["request"], str):
            raise ValueError("approval_prompt requires only request")
        return approvals.prompt(args["request"][:300])
    if name == "approval_status":
        if args:
            raise ValueError("approval_status takes no arguments")
        with approvals.store.connect() as db:
            approvals._expire(db)
            rows = db.execute("SELECT * FROM biometric_approvals ORDER BY created DESC LIMIT 5").fetchall()
        return {"ok": True, "approvals": [{k: a[k] for k in ("id", "kind", "title", "status", "ttl_remaining")} for a in map(approvals._row, rows)]}
    raise LookupError("unknown approval tool")
