"""Non-interactive audit of the Mac's remaining password gates (Zero-Keyboard rule).

Reads files and runs only commands that never open UI: `bioutil -r/-c` (Touch ID config and
template count) and `security list-keychains` (paths only). It never reads keychain items and
never runs anything that could pop a Keychain or Touch ID dialog. Root-only fixes come back as one
batched list for the owner; each item links to its exact command + undo in DOC, never run here.
"""
from __future__ import annotations

import re
import shutil
import subprocess
from pathlib import Path

PAM_DIR = Path("/etc/pam.d")
LOCAL = "sudo_local"  # the admin-escalation service's local include; survives macOS updates
PAM_REATTACH = ("/opt/homebrew/lib/pam/pam_reattach.so", "/usr/local/lib/pam/pam_reattach.so")
SAFE_COMMANDS = {("bioutil", "-r"), ("bioutil", "-c"), ("security", "list-keychains")}
DOC = "docs/biometric-approvals.md"
TID = re.compile(r"auth\s+sufficient\s+pam_tid\.so\b")
INCLUDES_LOCAL = re.compile(r"auth\s+include\s+" + LOCAL)


def _run(*argv: str, timeout: float = 5.0) -> str | None:
    if argv[:2] not in SAFE_COMMANDS:
        raise ValueError("audit may only run UI-free read commands")
    exe = shutil.which(argv[0])
    if not exe:
        return None
    try:
        out = subprocess.run([exe, *argv[1:]], capture_output=True, text=True, timeout=timeout, stdin=subprocess.DEVNULL)
    except (OSError, subprocess.SubprocessError):
        return None
    return out.stdout


def active_lines(text: str) -> list[str]:
    return [line.split("#", 1)[0].strip() for line in text.splitlines() if line.split("#", 1)[0].strip()]


def _read(path: Path) -> str:
    try:
        return path.read_text()
    except (OSError, UnicodeDecodeError):
        return ""


def touchid_sudo(pam_dir: Path = PAM_DIR) -> dict:
    """Is `pam_tid.so` live for admin escalation, via the local include that survives updates?"""
    local = _read(pam_dir / LOCAL)
    services = sorted(p for p in pam_dir.iterdir() if p.is_file() and p.name != LOCAL) if pam_dir.is_dir() else []
    including = [p.name for p in services if any(INCLUDES_LOCAL.fullmatch(l) for l in active_lines(_read(p)))]
    inline = [p.name for p in services if p.name in including and any(TID.match(l) for l in active_lines(_read(p)))]
    in_local = any(TID.match(l) for l in active_lines(local))
    return {
        "services_including_local": including,
        "local_exists": bool(local),
        "pam_tid_enabled": bool(including) and (in_local or bool(inline)),
        "pam_reattach_enabled": any("pam_reattach.so" in l for l in active_lines(local)),
        "pam_reattach_installed": any(Path(p).exists() for p in PAM_REATTACH),
    }


def touchid_hardware(read=_run) -> dict:
    config = read("bioutil", "-r") or ""
    count = read("bioutil", "-c") or ""
    templates = re.search(r"(\d+)\s+biometric template", count)
    return {
        "unlock_enabled": "Effective biometrics for unlock: 1" in config,
        "enrolled_templates": int(templates.group(1)) if templates else None,
    }


def keychains(read=_run) -> list[str]:
    out = read("security", "list-keychains", "-d", "user") or ""
    return [Path(p.strip().strip('"')).name for p in out.splitlines() if p.strip()]


def audit(pam_dir: Path = PAM_DIR, read=_run) -> dict:
    gate = touchid_sudo(pam_dir)
    hw = touchid_hardware(read)
    batch = []
    if not gate["pam_tid_enabled"]:
        batch.append({
            "what": f"Touch ID for admin commands (via /etc/pam.d/{LOCAL})",
            "why": "admin password prompts are the last typed password on the Mac",
            "how": f"{DOC}#touch-id-admin",
        })
    if gate["pam_tid_enabled"] and not gate["pam_reattach_enabled"]:
        batch.append({
            "what": "Touch ID inside tmux/screen (pam_reattach)",
            "why": "pam_tid.so cannot reach the Touch ID UI from a detached tmux session",
            "how": f"{DOC}#touch-id-tmux",
        })
    if hw["enrolled_templates"] == 0:
        batch.append({
            "what": "No Touch ID fingerprint enrolled on this Mac",
            "why": "pam_tid falls back to the typed password without a template; agent approvals use the phone fingerprint",
            "how": f"{DOC}#touch-id-enrol",
        })
    return {
        "ok": gate["pam_tid_enabled"] and bool(hw["enrolled_templates"]),
        "touchid_sudo": gate,
        "touchid_hardware": hw,
        "keychains": keychains(read),
        "phone_fingerprint": "z0live approvals enroll <label> --qr  (then: z0live approvals request --kind <kind> --title ...)",
        "owner_batch": batch,
        "never": "this audit never reads keychain items or opens a Keychain/Touch ID dialog",
    }
