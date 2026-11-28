"""Direct OpenAI Realtime: "switch to a deeper voice" saves Cedar, "let me hear Cedar" plays one sentence of it
on the client's own output without touching the saved preference. Renderer faked (bytes only); no network."""

import base64
import hashlib
import io
import json
import os
from pathlib import Path
import shutil
import subprocess
import sys
import tempfile
import threading
import uuid
import unittest
from unittest.mock import patch
import wave

sys.path.insert(0, str(Path(__file__).resolve().parents[1]))
from z0live_desktop import core, live
from z0live_desktop.core import Store
from z0live_desktop.identity_voice import voice_route
from z0live_desktop.server import Handler, Server

PCM = b"".join(int(8000 * (1 if (i // 20) % 2 else -1)).to_bytes(2, "little", signed=True) for i in range(24000))


class VoicePreviewTests(unittest.TestCase):
    def setUp(self):
        self.tmp = tempfile.TemporaryDirectory(dir=os.environ.get("TMPDIR"))
        root = Path(self.tmp.name)
        env = patch.dict(os.environ, {"Z0LIVE_VOICES_FILE": str(root / "voices.json"),
                                      "Z0LIVE_VOICE_PREVIEWS": str(root / "previews")})
        env.start()
        self.addCleanup(env.stop)
        self.addCleanup(self.tmp.cleanup)
        self.store = Store(root / "broker")
        self.token = self.store.pair("unit device")
        self.device = self.store.authenticate(self.token)
        self.renders = []
        self.store.preview_renderer = lambda voice, sentence: self.renders.append((voice, sentence)) or PCM
        self.voices = root / "voices.json"

    def session(self, capabilities):
        with patch("z0live_desktop.core.mint", return_value={"value": "mock", "expires_at": 1}):
            return self.store.new_session(self.device, {"client": "web", "tools": [],
                                                        "context": {"capabilities": capabilities}})["session_id"]

    def tool(self, sid, words, *, bind=True):
        body = {"session_id": sid, "arguments": {"request": words}}
        if bind:
            item = uuid.uuid4().hex
            self.store.add_events(self.device, [{"session_id": sid, "type": "user_transcript", "text": words,
                "data": {"event_id": "realtime-final:" + item, "final": True}}])
            body["input_item_id"] = item
        return self.store.tool(self.device, "set_voice_preference", body)

    def test_broker_uses_matching_final_transcript_not_model_arguments(self):
        sid = self.session([])
        def record(item, words, final=True):
            return self.store.add_events(self.device, [{"session_id": sid, "type": "user_transcript",
                "text": words, "data": {"event_id": "realtime-final:" + item, "final": final}}])
        def submit(item):
            return self.store.tool(self.device, "set_voice_preference", {"session_id": sid,
                "input_item_id": item, "arguments": {"request": "use Cedar"}})
        exact = "Could you switch to a deeper  voice, please?"
        record("item_1", exact)
        record("item_2", "Talk faster", final=False)
        self.assertIn("Next OpenAI Realtime call uses Cedar", submit("item_1")["say"])
        self.assertEqual(json.loads(self.voices.read_bytes())["primary"]["history"][-1]["said"], exact)
        before = self.voices.read_bytes()
        self.assertFalse(submit("item_2")["ok"])
        self.assertFalse(submit("missing")["ok"])
        self.assertFalse(self.tool(sid, "use Cedar", bind=False)["ok"])
        self.assertEqual(self.voices.read_bytes(), before)

    @unittest.skipUnless(shutil.which("node"), "node not installed")
    def test_client_and_broker_join_late_and_early_transcripts_without_reusing_turns(self):
        sid = self.session([])
        with Server(("127.0.0.1", 0), Handler) as server:
            server.store = self.store
            server.origins = set()
            worker = threading.Thread(target=server.serve_forever, daemon=True)
            worker.start()
            try:
                run = subprocess.run(["node", str(Path(__file__).with_name("replay_realtime_voice_turn.mjs")),
                    f"http://127.0.0.1:{server.server_port}", sid], env={**os.environ, "REPLAY_TOKEN": self.token},
                    capture_output=True, text=True, timeout=12)
                self.assertEqual(run.returncode, 0, run.stderr)
            finally:
                server.shutdown()
                worker.join()
        saved = json.loads(self.voices.read_bytes())["primary"]
        self.assertEqual([event["said"] for event in saved["history"]], [
            "Could you switch to a deeper  voice, please?", "Talk faster, please!"])

    def test_deeper_saves_cedar_then_cedar_plays_without_changing_prefs(self):
        sid = self.session(["voice_preview"])
        saved = self.tool(sid, "switch to a deeper voice")
        self.assertIn("Cedar", saved["say"])
        self.assertNotIn("preview", saved)
        before = self.voices.read_bytes()
        offer = self.tool(sid, "then let me hear Cedar")
        self.assertEqual((offer["ok"], offer["voice"], offer["preview"]["endpoint"]), (True, "cedar", "/v1/voice/preview"))
        clip = self.store.voice_preview(self.device, {"session_id": sid, "voice": "cedar"})
        wav = base64.b64decode(clip["audio_b64"])
        with wave.open(io.BytesIO(wav)) as w:
            self.assertEqual((w.getnchannels(), w.getsampwidth(), w.getframerate()), (1, 2, 24000))
            self.assertEqual(w.readframes(w.getnframes()), PCM)
        self.assertEqual(self.renders[0][0], "cedar")
        self.assertIn("this is Cedar", self.renders[0][1])
        self.assertEqual(self.voices.read_bytes(), before)  # previewing saved nothing
        self.assertEqual(core.session_voice()[0], "cedar")
        # cached: a second preview does not render again, but needs a fresh request
        with self.assertRaises(LookupError):
            self.store.voice_preview(self.device, {"session_id": sid, "voice": "cedar"})
        self.tool(sid, "let me hear Cedar")
        self.store.voice_preview(self.device, {"session_id": sid, "voice": "cedar"})
        self.assertEqual(len(self.renders), 1)

    def test_realtime_receipt_stays_scoped_and_bidi_reconnect_reads_the_shared_store(self):
        # Receipts stay transport-specific; the shared store is one source of truth, so the next Bidi call
        # starts with the GPT-Live pick for "deeper" (Arbor) and the saved pace/style (t_5efb3ca7).
        desktop = self.session([])
        for words in ("Switch to a deeper voice.", "Talk faster.", "Be more casual."):
            result = self.tool(desktop, words)
            self.assertTrue(result["ok"], result)
            self.assertIn("next openai realtime call", result["say"].lower())
        saved = self.voices.read_bytes()
        with patch.dict(os.environ, {"Z0LIVE_LIVE_TRANSPORT": "bidi", "Z0LIVE_LIVE_VOICE": "sol"}):
            phone = self.store.new_session(self.device, {"client": "dash", "transports": ["bidi", "realtime"]})
        self.assertEqual((phone["transport"], phone["voice"]), ("bidi", "arbor"))
        signaled = []
        def signal(offer, instructions, voice, *_):
            signaled.append((voice, instructions))
            return "v=0 answer", "rtc_isolated"
        calls = live.LiveCalls(self.store, delegator=None, signaler=signal, access=lambda: "mock")
        with patch.dict(os.environ, {"Z0LIVE_LIVE_VOICE": "sol"}), patch.object(live.LiveCall, "start"), \
             patch.object(live, "grounding", return_value=""), patch.object(live, "handoff_context", return_value=""):
            opened = calls.open(self.device, {"session_id": phone["session_id"], "sdp": "v=0 offer"})
        self.assertEqual((opened["voice"], signaled[0][0]), ("arbor", "arbor"))
        self.assertIn("speak a little faster than your default pace; sound casual", signaled[0][1])
        self.assertFalse(voice_route("POST", "/v1/tools/set_voice_preference"))
        self.assertFalse(self.tool(phone["session_id"], "Use Marin")["ok"])
        self.assertEqual(self.voices.read_bytes(), saved)
        with patch.object(core, "_codex_login", return_value=("mock", "mock")), \
             patch.object(core, "request_json", return_value={"value": "mock", "expires_at": 1}) as request:
            again = self.store.new_session(self.device, {"client": "web"})
        self.assertEqual((again["transport"], again["voice"]), ("realtime", "cedar"))
        sent = request.call_args.args[1]["session"]
        self.assertEqual(sent["audio"]["output"], {"voice": "cedar", "speed": 1.12})
        self.assertIn("casual", sent["instructions"])

    def test_client_without_the_capability_is_told_the_truth(self):
        sid = self.session([])
        r = self.tool(sid, "let me hear Cedar")
        self.assertFalse(r["ok"])
        self.assertNotIn("preview", r)
        with self.assertRaises(LookupError):
            self.store.voice_preview(self.device, {"session_id": sid, "voice": "cedar"})
        self.assertEqual(self.renders, [])

    def test_endpoint_is_bounded_to_what_was_asked(self):
        sid = self.session(["voice_preview"])
        for body in ({"session_id": sid, "voice": "cedar"},):  # no grant yet
            with self.assertRaises(LookupError):
                self.store.voice_preview(self.device, body)
        self.tool(sid, "let me hear Cedar")
        with self.assertRaises(LookupError):  # a different voice than the one granted
            self.store.voice_preview(self.device, {"session_id": sid, "voice": "marin"})
        with self.assertRaises(ValueError):
            self.store.voice_preview(self.device, {"session_id": sid, "voice": "cedar", "text": "say anything"})
        other = self.store.authenticate(self.store.pair("other"))
        self.tool(sid, "let me hear Cedar")
        with self.assertRaises(LookupError):  # another device's session
            self.store.voice_preview(other, {"session_id": sid, "voice": "cedar"})
        self.assertEqual(self.renders, [])

    def test_failed_render_is_reported_and_the_call_is_untouched(self):
        sid = self.session(["voice_preview"])
        def fail(voice, sentence):
            raise RuntimeError("provider rejected the preview")
        self.store.preview_renderer = fail
        self.tool(sid, "let me hear Cedar")
        r = self.store.voice_preview(self.device, {"session_id": sid, "voice": "cedar"})
        self.assertFalse(r["ok"])
        self.assertNotIn("audio_b64", r)

    def test_renderer_session_never_carries_the_call(self):
        """The real renderer: ephemeral secret for a tool-less one-line session; PCM collected until response.done."""
        sent = []
        class WS:
            def send(self, raw): sent.append(json.loads(raw))
            def recv(self, timeout=None):
                if not hasattr(self, "n"): self.n = 0
                self.n += 1
                if self.n == 1:
                    return json.dumps({"type": "response.output_audio.delta", "delta": base64.b64encode(PCM).decode()})
                return json.dumps({"type": "response.done"})
            def close(self): sent.append("closed")
        posted = []
        def fake_request(url, body=None, headers=None, timeout=25):
            posted.append((url, body)); return {"value": "ek_fake"}
        with patch.object(core, "_codex_login", return_value=("tok", "acct")), patch.object(core, "request_json", fake_request):
            pcm = core.render_realtime_preview("cedar", "Hi.", connector=lambda url, headers: WS())
        self.assertEqual(pcm, PCM)
        session = posted[0][1]["session"]
        self.assertEqual((session["tools"], session["audio"]["output"]["voice"]), ([], "cedar"))
        self.assertEqual(sent[0]["type"], "response.create")
        self.assertEqual(sent[-1], "closed")

    @unittest.skipUnless(shutil.which("node"), "node not installed")
    def test_replay_through_the_desktop_voice_window_handler(self):
        """Real tool result and clip -> the handler the desktop window runs -> the bytes its sink receives."""
        if source := os.environ.get("Z0LIVE_REALTIME_PREVIEW_WAV"):
            with wave.open(source) as w:
                self.assertEqual((w.getnchannels(), w.getsampwidth(), w.getframerate()), (1, 2, 24000))
                pcm = w.readframes(w.getnframes())
            self.store.preview_renderer = lambda voice, sentence: pcm
        sid = self.session(["voice_preview"])
        self.assertIn("Next OpenAI Realtime call uses Cedar", self.tool(sid, "switch to a deeper voice")["say"])
        before = self.voices.read_bytes()
        refusal = self.tool(self.session([]), "let me hear Cedar")
        tool_result = self.tool(sid, "let me hear Cedar")
        clip = self.store.voice_preview(self.device, {"session_id": sid, "voice": "cedar"})
        wav = base64.b64decode(clip["audio_b64"])
        fixture = Path(self.tmp.name) / "fixture.json"
        fixture.write_text(json.dumps({"sid": sid, "tool_result": tool_result, "refusal": refusal, "clip": clip,
                                       "wav_sha256": hashlib.sha256(wav).hexdigest(), "wav_bytes": len(wav)}))
        here = Path(__file__).resolve().parent
        done = subprocess.run(["node", "--test", str(here / "test_voice_preview_player.mjs"),
                               str(here / "test_gesture_voice_preview.mjs")], capture_output=True,
                              text=True, timeout=30, env={**os.environ, "Z0LIVE_PREVIEW_FIXTURE": str(fixture)})
        self.assertEqual(done.returncode, 0, done.stdout[-3000:] + done.stderr[-1500:])
        self.assertEqual(self.voices.read_bytes(), before)


if __name__ == "__main__":
    unittest.main()
