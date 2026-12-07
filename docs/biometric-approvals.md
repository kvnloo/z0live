# Fingerprint approvals (zero keyboard)

> "I never wanna use my kb again except for pw & even then i would prefer a fingerprint."

High-impact actions (sudo, deploy, PR merge, secrets, payments) wait for one fingerprint tap on
the phone. The broker keeps only a **public key** — nothing typed, nothing secret on the Mac
("zero knowledge"): a stolen `approval_keys.json` cannot approve anything.

## Flow

```
Hermes / voice ──POST /v1/approvals/pending──▶ broker (nonce, 60 s TTL, action digest)
                                                 │ push: inbox `biometric_approval` + adb intent
                                                 ▼
             phone: translucent sheet (z0 Controls) or Elements sheet → BiometricPrompt (STRONG)
                                                 │ Keystore key signs the challenge (ES256)
                                                 ▼
             POST /v1/approvals/<id>/decide {approve, key_id, signature} ──▶ verified, single-use
Hermes ◀── GET /v1/approvals/<id>?wait=25 → approved | denied | expired
```

Signed challenge (UTF-8, `\n`-joined): `z0live-approval/v1`, id, nonce, `approve`,
sha256(kind,title,detail), expires_at. The signature therefore binds the exact action.

## Guarantees (tests: `desktop/tests/test_biometric_approvals.py`)

| Property | Mechanism |
|---|---|
| Hardware biometric | Enrolment requires an Android key-attestation leaf: TEE/StrongBox, `userAuthType` biometric, no `authTimeout` (per-use), challenge = sha256(one-time code). Optional root pinning: `Z0LIVE_ATTESTATION_ROOTS`. |
| Replay | One decision per approval, atomic `UPDATE … WHERE status='pending'`; a used signature can't approve another id/nonce. |
| Short TTL | 60 s max; undecided → `expired`. |
| Fail closed | Cancel/back/timeout on the phone → `deny`; no push → expires; 3 bad signatures → denied. |
| Assurance | `sudo`/`secret`/`payment` need a `hardware` key; Elements' `keystore-wrapped` key covers deploy/merge/tool. |
| Voice | `approval_prompt` only re-pops the sheet; voice alone never approves. |

## Zero-typing enrolment

```
z0live approvals enroll "S25 Ultra" --qr          # scan with camera → opens z0 Controls
z0live approvals enroll "S22 canary" --adb RFCTA1RZAQY   # one tap on the phone
```

The link `z0approve://enroll?url=…&code=…` is valid 5 minutes and burnt on first use. The same
URI can be written to an NFC tag. The phone posts its public key + attestation chain to
`POST /v1/approvals/enroll` (no bearer needed; the code is the credential) and receives a device
token used only for listing/deciding approvals.

## Use from scripts / Hermes

```
z0live approvals request --kind merge --title "Merge PR 26" --detail kvnloo/elements#26 && gh pr merge 26
```

Exit 0 only when approved.

## Mac password gates

`z0live approvals audit` is UI-free (`bioutil -r/-c`, `security list-keychains`, `/etc/pam.d`) and
never opens a Keychain or Touch ID dialog. Root-only fixes come back as one batched `owner_batch`
list; each item links to its recipe below. The audit never runs them. Run them yourself, once.

<a id="touch-id-admin"></a>
**Touch ID for sudo** (`sudo_local` survives macOS updates):

```
sudo sh -c "sed 's/^#auth/auth/' /etc/pam.d/sudo_local.template > /etc/pam.d/sudo_local"
# undo: sudo rm /etc/pam.d/sudo_local
```

<a id="touch-id-tmux"></a>
**Touch ID inside tmux/screen** (`pam_reattach` must come before `pam_tid.so`):

```
brew install pam-reattach
sudo sh -c "printf 'auth       optional       /opt/homebrew/lib/pam/pam_reattach.so ignore_ssh\n' | cat - /etc/pam.d/sudo_local > /tmp/sl && mv /tmp/sl /etc/pam.d/sudo_local"
# undo: sudo sed -i '' '/pam_reattach/d' /etc/pam.d/sudo_local
```

<a id="touch-id-enrol"></a>
**No Mac fingerprint enrolled:** System Settings → Touch ID & Password → Add Fingerprint. A Mac
Studio needs a Magic Keyboard with Touch ID. Until then, agent approvals use the phone
fingerprint (`z0live approvals request`). Undo: `bioutil -p` (deletes your templates).
