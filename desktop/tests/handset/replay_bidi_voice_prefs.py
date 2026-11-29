"""Isolated handset replay: Dash-shaped Bidi call -> voice preferences -> preview on a real handset speaker.

Isolation: a throwaway Store and voices.json in a temp dir, a broker HTTP server on 127.0.0.1:<random>,
and a stubbed provider (no OpenAI signaling, scripted sideband frames). The live z0live broker, its data and
Kevin's voices.json are never touched. The preview is rendered for real (voice-adapter/voice_preview.py, its own
short provider session) and played on the handset through AudioTrack from `app_process` as the adb shell user:
no window, no activity, no audio-focus request. Focus is sampled before and after.

    python3 desktop/tests/handset/replay_bidi_voice_prefs.py --serial 192.168.1.13:5555 --dex classes.dex
Prints one JSON receipt. Exit 0 only when every check passed.
"""

from __future__ import annotations

import argparse
import base64
import json
import os
from pathlib import Path
import queue
import shlex
import subprocess
import sys
import tempfile
import threading
import time
import urllib.request

ROOT = Path(__file__).resolve().parents[2]
sys.path.insert(0, str(ROOT))
sys.path.insert(0, str(ROOT / "tests"))


def turn(role, text, turn_id):
    return json.dumps({"type": "turn.done", "turn": {"id": turn_id, "role": role, "transcript": text}})


def delegation(item, text, user_turn):
    body = {"id": item, "type": "delegation", "target": "client", "content": [{"type": "input_text", "text": text}]}
    if user_turn:
        body["user_bidi_turn_id"] = user_turn
    return json.dumps({"type": "delegation.created", "item": body})


class ScriptedSideband:
    """The provider's sideband WebSocket, fed by the replay script."""

    def __init__(self):
        self.frames: queue.Queue = queue.Queue()
        self.sent: list[dict] = []
        self.closed = False

    def __iter__(self):
        while not self.closed:
            try:
                raw = self.frames.get(timeout=0.05)
            except queue.Empty:
                continue
            if raw is None:
                return
            yield raw

    def send(self, raw):
        self.sent.append(json.loads(raw))

    def close(self):
        self.closed = True
        self.frames.put(None)


class Delegator:
    def __init__(self):
        self.routed = []

    def delegate(self, call, did, text):
        self.routed.append((did, text))

    def user_turn(self, call, text):
        pass

    def call_closed(self, call):
        pass

    def phone_result(self, sid, data):
        pass

    def trace(self, sid):
        return []


def adb(serial, *args, timeout=60):
    """adb on groot; every argument is quoted so pipes in a `shell` command run on the phone, not on groot."""
    remote = " ".join(shlex.quote(a) for a in ("adb", "-s", serial, *args))
    return subprocess.run(["ssh", "groot", remote], capture_output=True, text=True, timeout=timeout)


def focus(serial):
    out = adb(serial, "shell", "dumpsys window | grep -E 'mCurrentFocus|mTopFocusedDisplayId'; "
              "dumpsys input | grep -m1 FocusedDisplayId; "
              "dumpsys audio | grep -A12 'Audio Focus stack entries' | grep -E 'source:|pack:|uid:|size:'").stdout
    return [line.strip() for line in out.splitlines() if line.strip()]


def main(argv=None):
    parser = argparse.ArgumentParser()
    parser.add_argument("--serial", required=True)
    parser.add_argument("--dex", required=True, help="Z0PreviewPlay classes.dex (path on groot)")
    parser.add_argument("--no-handset", action="store_true")
    args = parser.parse_args(argv)
    tmp = Path(tempfile.mkdtemp(prefix="bidi-voice-replay-", dir=os.environ.get("TMPDIR")))
    os.environ.update({
        "Z0LIVE_VOICES_FILE": str(tmp / "voices.json"), "Z0LIVE_VOICE_PREVIEWS": str(tmp / "previews"),
        "Z0LIVE_LIVE_TRANSPORT": "bidi", "Z0LIVE_HERMES_NOTES": "off", "Z0LIVE_RELAY_HOME": str(tmp / "relay"),
        "Z0LIVE_HANDOFF_FILE": str(tmp / "handoff.json"),
    })
    os.environ.pop("Z0LIVE_LIVE_VOICE", None)
    from z0live_desktop import live
    from z0live_desktop.core import Store
    from z0live_desktop.server import Handler, Server
    from test_bidi import fake_token

    live.grounding = lambda *a, **k: ""
    voices_file = Path(os.environ["Z0LIVE_VOICES_FILE"])
    # Desktop/Realtime settings already saved (distinct from every Bidi pick): they must never reach a phone
    # call, and no phone write or reset may change them (transport scope, review round 1).
    voices_file.write_text(json.dumps({"guest": {"voice": "maple"}, "primary": {
        "voices": {"realtime": "coral", "gpt-live": "juniper", "grok": "ara"}, "speed": 2, "style": ["formal"],
        "length": "concise", "rules": ["don't read ID numbers to me"]}}))
    desktop_seed = json.loads(voices_file.read_text())["primary"]
    checks: dict[str, bool] = {}
    receipt: dict = {"isolated_dir": str(tmp), "checks": checks}
    store = Store(tmp / "broker")
    token = store.pair("replay handset")
    owner = store.authenticate(token)
    signaled = []
    sockets = []

    def signaler(offer, instructions, voice, *_):
        signaled.append({"voice": voice, "instructions": instructions})
        return "v=0\r\nreplay-answer", f"rtc_replay{len(signaled)}"

    def connector(url, headers):
        sockets.append(ScriptedSideband())
        return sockets[-1]

    delegator = Delegator()
    store._live = live.LiveCalls(store, delegator=delegator, connector=connector, signaler=signaler,
                                 access=fake_token)
    server = Server(("127.0.0.1", 0), Handler)
    server.store, server.origins = store, set()
    threading.Thread(target=server.serve_forever, daemon=True).start()
    base = f"http://127.0.0.1:{server.server_port}"

    def http(path, body=None):
        req = urllib.request.Request(base + path, data=None if body is None else json.dumps(body).encode(),
                                     method="GET" if body is None else "POST",
                                     headers={"Authorization": "Bearer " + token, "Content-Type": "application/json"})
        with urllib.request.urlopen(req, timeout=120) as r:
            return json.loads(r.read())

    def spoken(sock):
        return [m["content"][0]["text"].split("\n\n", 1)[-1] for m in sock.sent if m["type"].endswith("context.append")]

    def wait_spoken(sock, n, timeout=6.0):
        end = time.monotonic() + timeout
        while len(spoken(sock)) < n and time.monotonic() < end:
            time.sleep(0.05)
        return spoken(sock)

    try:
        # -- call 1: Dash handset, owner token, preview-capable client --------------------------------
        mint = http("/v1/realtime/session", {"client": "dash", "transports": ["bidi", "realtime"],
                                             "context": {"app": "app.dash.mobile", "capabilities": ["voice_preview"]}})
        sid = mint["session_id"]
        opened = http("/v1/live/calls", {"session_id": sid, "sdp": "v=0\r\nreplay-offer"})
        receipt["call1"] = {"mint_voice": mint["voice"], "transport": mint["transport"], "signaled": opened["voice"]}
        checks["call1_starts_on_default_sol"] = (mint["transport"], opened["voice"]) == ("bidi", "sol")
        time.sleep(0.2)
        sock = sockets[0]
        feed = sock.frames.put
        steps = []
        # 1. transcript first, paraphrase differs: the transcript wins.
        feed(turn("user", "Could you switch to a deeper voice, please?", "u1"))
        feed(delegation("item_1", "Kevin wants you to use Cove instead.", "u1"))
        steps.append(("transcript_first", wait_spoken(sock, 1)[-1]))
        # 2. delegation first, then its own finalized turn.
        feed(delegation("item_2", "Kevin wants you to talk faster", "u2"))
        time.sleep(0.3)
        feed(turn("user", "Talk a little faster.", "u2"))
        steps.append(("delegation_first", wait_spoken(sock, 2)[-1]))
        # 3. no delegation at all: the broker speaks the receipt after the grace.
        feed(turn("user", "Be more casual.", "u3"))
        feed(turn("assistant", "Sure.", "a3"))
        steps.append(("no_delegation", wait_spoken(sock, 3)[-1]))
        # 4. stale: an older turn's command arrives after a newer turn finalized.
        feed(turn("user", "Use Cove.", "u4"))
        feed(turn("user", "What's on my calendar?", "u5"))
        feed(delegation("item_4", "Switch to the Cove voice", "u4"))
        steps.append(("stale_transcript", wait_spoken(sock, 4)[-1]))
        # 5. missing: the delegation's turn never finalizes.
        feed(delegation("item_6", "Use the Vale voice", "u6"))
        steps.append(("missing_transcript", wait_spoken(sock, 5, 6.0)[-1]))
        # 6. unsupported preference on this transport.
        feed(turn("user", "Be more concise.", "u7"))
        feed(delegation("item_7", "voice: be more concise", "u7"))
        steps.append(("unsupported", wait_spoken(sock, 6)[-1]))
        # 7. preview: a one-sentence sample, no write, current call untouched.
        before_preview = Path(os.environ["Z0LIVE_VOICES_FILE"]).read_bytes()
        feed(turn("user", "Let me hear Cove.", "u8"))
        feed(delegation("item_8", "Preview the Cove voice", "u8"))
        steps.append(("preview", wait_spoken(sock, 7)[-1]))
        receipt["call1"]["receipts"] = dict(steps)
        receipt["call1"]["routed_to_hermes"] = delegator.routed
        r = dict(steps)
        checks["transcript_first_saved_arbor_receipt_is_transport_specific"] = (
            r["transcript_first"].startswith("On the next GPT-Live phone call, I'll use Arbor")
            and "Realtime" not in r["transcript_first"])
        checks["delegation_first_saved_pace"] = "talk a little faster" in r["delegation_first"]
        checks["no_delegation_saved_style"] = "sound casual" in r["no_delegation"]
        checks["stale_and_missing_refused"] = all("couldn't confirm" in r[k] for k in ("stale_transcript", "missing_transcript"))
        checks["unsupported_refused"] = "isn't supported here" in r["unsupported"]
        checks["nothing_routed_to_hermes"] = delegator.routed == []
        checks["current_call_got_receipts_only"] = all(m["type"].endswith("context.append") for m in sock.sent)
        checks["current_call_voice_unchanged"] = store._live.get(sid).voice == "sol"
        doc = json.loads(voices_file.read_text())
        pref = doc["bidi"]
        receipt["store"] = {"bidi": {k: pref.get(k) for k in ("voice", "speed", "style")},
                            "history_said": [h["said"] for h in pref["history"]], "primary": doc["primary"]}
        checks["bidi_writes_only_its_scope"] = (doc["primary"] == desktop_seed and doc["guest"] == {"voice": "maple"}
                                                and not set(pref) & {"voices", "length", "rules"})
        checks["only_three_verbatim_writes"] = receipt["store"]["history_said"] == [
            "Could you switch to a deeper voice, please?", "Talk a little faster.", "Be more casual."]
        inbox = [m for m in http("/v1/inbox?after=0")["messages"] if m.get("action") == "voice_preview"]
        checks["preview_action_delivered_to_handset"] = len(inbox) == 1 and inbox[0]["params"]["voice"] == "cove"
        rendered = time.monotonic()
        clip = http("/v1/voice/preview", {"session_id": sid, "voice": "cove"})
        receipt["preview"] = {k: clip.get(k) for k in ("ok", "voice", "engine", "rate", "bytes")}
        receipt["preview"]["render_s"] = round(time.monotonic() - rendered, 2)
        checks["preview_rendered_48k"] = clip.get("ok") is True and clip.get("rate") == 48000
        checks["preview_wrote_nothing"] = Path(os.environ["Z0LIVE_VOICES_FILE"]).read_bytes() == before_preview
        wav = tmp / "cove-preview.wav"
        wav.write_bytes(base64.b64decode(clip.get("audio_b64") or ""))
        # -- guest: a z0bridge voice identity on its own Bidi call never writes ----------------------
        guest = "z0bridge:dev_0123456789abcdef:cred_0123456789abcdef"
        gsid = store.new_session(guest, {"client": "lawnchair", "transports": ["bidi"]})["session_id"]
        store.live.open(guest, {"session_id": gsid, "sdp": "v=0\r\nguest-offer"})
        time.sleep(0.2)
        gsock = sockets[-1]
        gsock.frames.put(turn("user", "Use Juniper.", "g1"))
        gsock.frames.put(delegation("gitem_1", "Use Juniper voice", "g1"))
        guest_said = wait_spoken(gsock, 1)[-1]
        receipt["guest"] = guest_said
        after = json.loads(voices_file.read_text())
        checks["guest_no_write"] = ("Only Kevin's paired phone" in guest_said and after["bidi"]["voice"] == "arbor"
                                    and len(after["bidi"]["history"]) == 3 and after["primary"] == desktop_seed)
        # -- a desktop/Realtime change between calls must not reach the next phone call ---------------
        from z0live_desktop.core import _voice_prefs
        vp = _voice_prefs()
        desktop_said = [vp.apply(w, "realtime")["say"] for w in ("Use Shimmer.", "Talk much slower.", "Be more formal.")]
        receipt["desktop_between_calls"] = desktop_said
        desktop_after = json.loads(voices_file.read_text())["primary"]
        # -- end call 1, reconnect: preset, pace and style apply to the next call ---------------------
        http(f"/v1/sessions/{sid}/end", {})
        mint2 = http("/v1/realtime/session", {"client": "dash", "transports": ["bidi", "realtime"],
                                              "context": {"app": "app.dash.mobile", "capabilities": ["voice_preview"]}})
        opened2 = http("/v1/live/calls", {"session_id": mint2["session_id"], "sdp": "v=0\r\nreplay-offer-2"})
        persona2 = signaled[-1]["instructions"]
        receipt["call2"] = {"mint_voice": mint2["voice"], "signaled": opened2["voice"],
                            "persona_note": next((l for l in persona2.splitlines() if "standing voice preferences" in l), "")}
        checks["reconnect_uses_arbor_pace_style"] = (
            (mint2["voice"], opened2["voice"], signaled[-1]["voice"]) == ("arbor", "arbor", "arbor")
            and "speak a little faster than your default pace; sound casual." in persona2)
        checks["desktop_change_did_not_reach_phone"] = (
            all("OpenAI Realtime call" in x for x in desktop_said)
            and receipt["call2"]["persona_note"] == "- Kevin's standing voice preferences (he set these by voice; "
                                                    "follow them): speak a little faster than your default pace; sound casual."
            and "shimmer" not in persona2.lower())
        # -- call 2: a phone reset clears only phone settings ---------------------------------------
        time.sleep(0.2)
        sock2 = sockets[-1]
        sock2.frames.put(turn("user", "Restore your default voice.", "r1"))
        sock2.frames.put(delegation("ritem_1", "Restore the default voice", "r1"))
        reset_said = wait_spoken(sock2, 1)[-1]
        doc = json.loads(voices_file.read_text())
        receipt["call2"]["reset"] = reset_said
        receipt["store_after_reset"] = {"bidi": {k: v for k, v in doc["bidi"].items() if k != "history"},
                                        "primary_voices": doc["primary"].get("voices"),
                                        "primary_kept": {k: doc["primary"].get(k) for k in ("speed", "style", "length", "rules")}}
        checks["bidi_reset_keeps_desktop_settings"] = (
            doc["primary"] == desktop_after and not set(doc["bidi"]) & {"voice", "speed", "style"}
            and "Desktop voice settings didn't change." in reset_said)
        http(f"/v1/sessions/{mint2['session_id']}/end", {})
        mint3 = http("/v1/realtime/session", {"client": "dash", "transports": ["bidi", "realtime"],
                                              "context": {"app": "app.dash.mobile"}})
        opened3 = http("/v1/live/calls", {"session_id": mint3["session_id"], "sdp": "v=0\r\nreplay-offer-3"})
        persona3 = signaled[-1]["instructions"]
        receipt["call3"] = {"mint_voice": mint3["voice"], "signaled": opened3["voice"],
                            "persona_note": next((l for l in persona3.splitlines() if "standing voice preferences" in l), "")}
        checks["after_reset_next_call_is_default"] = (
            (mint3["voice"], opened3["voice"]) == ("sol", "sol") and receipt["call3"]["persona_note"] == "")
        # -- handset playback ----------------------------------------------------------------------
        if not args.no_handset:
            receipt["handset"] = {"focus_before": focus(args.serial)}
            remote = "/data/local/tmp/z0live-cove-preview.wav"
            subprocess.run(["scp", "-q", str(wav), "groot:scratch/t_5efb3ca7/cove-preview.wav"], check=True, timeout=60)
            adb(args.serial, "push", "scratch/t_5efb3ca7/cove-preview.wav", remote)  # path on groot
            adb(args.serial, "push", args.dex, "/data/local/tmp/z0preview.dex")
            vol = adb(args.serial, "shell", "cmd media_session volume --stream 3 --get").stdout.strip().splitlines()
            play = adb(args.serial, "shell", f"CLASSPATH=/data/local/tmp/z0preview.dex app_process / Z0PreviewPlay {remote}",
                       timeout=60)
            receipt["handset"].update({"media_volume": vol[-1:] if vol else [], "exit": play.returncode,
                                       "player": play.stdout.strip().splitlines()[-1:] if play.stdout.strip() else [],
                                       "stderr": play.stderr.strip()[-400:]})
            receipt["handset"]["focus_after"] = focus(args.serial)
            adb(args.serial, "shell", f"rm -f {remote} /data/local/tmp/z0preview.dex")
            try:
                played = json.loads(receipt["handset"]["player"][0])
            except (IndexError, ValueError):
                played = {}
            checks["handset_played_whole_sentence"] = (play.returncode == 0 and played.get("rate") == 48000
                                                       and played.get("played_frames", 0) >= played.get("frames", 1) > 0)
            checks["handset_focus_unchanged"] = receipt["handset"]["focus_before"] == receipt["handset"]["focus_after"]
    finally:
        store.live.close_all()
        server.shutdown()
    receipt["ok"] = all(checks.values())
    print(json.dumps(receipt, indent=1, ensure_ascii=False))
    return 0 if receipt["ok"] else 1


if __name__ == "__main__":
    raise SystemExit(main())
