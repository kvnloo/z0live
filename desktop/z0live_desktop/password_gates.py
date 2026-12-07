"""Non-interactive audit of the Mac's remaining password gates (Zero-Keyboard rule).

Reads files and runs only commands that never open UI: `bioutil -r/-c` (Touch ID config and
template count) and `security list-keychains` (paths only). It never reads keychain items and
never runs anything that could pop a Keychain or Touch ID dialog. Fixes that need root are returned
as one batched list for the owner (exact command + undo), never run.
"""
from __future__ import annotations

import re
import shutil
import subprocess
from pathlib import Path

PAM_DIR = Path("/etc/pam.d")
PAM_REATTACH = ("/opt/homebrew/lib/pam/pam_reattach.so", "/usr/local/lib/pam/pam_reattach.so")
SAFE_COMMANDS = {("bioutil", "-r"), ("bioutil", "-c"), ("security", "list-keychains")}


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


def touchid_sudo(pam_dir: Path = PAM_DIR) -> dict:
    """Is `pam_tid.so` live for sudo (via sudo_local, which survives macOS updates)?"""
    sudo = (pam_dir / "sudo").read_text() if (pam_dir / "sudo").exists() else ""
    local = (pam_dir / "sudo_local").read_text() if (pam_dir / "sudo_local").exists() else ""
    includes_local = any(re.fullmatch(r"auth\s+include\s+sudo_local", l) for l in active_lines(sudo))
    tid_lines = [l for l in active_lines(local) + active_lines(sudo) if re.match(r"auth\s+sufficient\s+pam_tid\.so\b", l)]
    reattach = [l for l in active_lines(local) if "pam_reattach.so" in l]
    return {
        "sudo_includes_sudo_local": includes_local,
        "sudo_local_exists": bool(local),
        "pam_tid_enabled": bool(tid_lines) and (includes_local or any("pam_tid" in l for l in active_lines(sudo))),
        "pam_reattach_enabled": bool(reattach),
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
    sudo = touchid_sudo(pam_dir)
    hw = touchid_hardware(read)
    batch = []
    if not sudo["pam_tid_enabled"]:
        batch.append({
            "what": "Touch ID for sudo (survives macOS updates via /etc/pam.d/sudo_local)",
            "why": "sudo prompts are the last typed password on the Mac",
            "run": "sudo sh -c \"sed 's/^#auth/auth/' /etc/pam.d/sudo_local.template > /etc/pam.d/sudo_local\"",
            "undo": "sudo rm /etc/pam.d/sudo_local",
        })
    if sudo["pam_tid_enabled"] and not sudo["pam_reattach_enabled"]:
        batch.append({
            "what": "Touch ID inside tmux/screen (pam_reattach)",
            "why": "pam_tid.so cannot reach the Touch ID UI from a detached tmux session",
            "run": "brew install pam-reattach && sudo sh -c \"printf 'auth       optional       /opt/homebrew/lib/pam/pam_reattach.so ignore_ssh\\n' | cat - /etc/pam.d/sudo_local > /tmp/sl && mv /tmp/sl /etc/pam.d/sudo_local\"",
            "undo": "sudo sed -i '' '/pam_reattach/d' /etc/pam.d/sudo_local",
        })
    if hw["enrolled_templates"] == 0:
        batch.append({
            "what": "No Touch ID fingerprint enrolled on this Mac",
            "why": "pam_tid falls back to the typed password without a sensor/template; use the phone fingerprint (`z0live approvals request`) for agent approvals",
            "run": "System Settings > Touch ID & Password > Add Fingerprint (needs a Magic Keyboard with Touch ID on a Mac Studio)",
            "undo": "bioutil -p (deletes your templates)",
        })
    return {
        "ok": sudo["pam_tid_enabled"] and bool(hw["enrolled_templates"]),
        "touchid_sudo": sudo,
        "touchid_hardware": hw,
        "keychains": keychains(read),
        "phone_fingerprint": "z0live approvals enroll <label> --qr  (then: z0live approvals request --kind sudo --title ...)",
        "kevin_batch": batch,
        "never": "this audit never reads keychain items or opens a Keychain/Touch ID dialog",
    }
