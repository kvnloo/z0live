"""Facts come from live sources and say "unknown" when a source is silent; the block reaches the live voice
engine at start and on change (GPT-Live context note, Grok instructions refresh), the second voice,
the tier/fast lanes and every Hermes request. No network: every source is patched."""
import asyncio
import contextlib
import errno
import json
import os
import tempfile
import time
import unittest
from pathlib import Path
from unittest.mock import patch

os.environ.setdefault("HERMES_MOBILE_VOICE_LIAISON", "0")
os.environ.setdefault("HERMES_VOICE_ENGINE", "gpt-live")  # never the owner's lanes config (~/.z0int)
import live_env  # noqa: E402
import mobile_live as live  # noqa: E402

STARTED = time.mktime((2031, 2, 4, 9, 42, 58, 0, 0, -1))


def setUpModule():
    config = patch.object(live.guest_voice, "configured", return_value=None)
    config.start()
    unittest.addModuleCleanup(config.stop)


@contextlib.contextmanager
def sources(**over):
    """Every live source the block reads, patched to `over` (defaults: a fully answered environment)."""
    values = dict(plugin={"name": "z0live", "version": "0.2.0"}, enabled=True,
                  profile_model={"model": "fixture-chat-model", "provider": "fixture-provider"},
                  session_model=None, tv={"page": "factory", "title": "x"}, dispatch={"paused": False},
                  board={"running": 25, "todo": 22, "blocked": 45}, disk={"free_gb": 120.0, "pct": 12.0},
                  engine_setting="gpt-live", layout=None, running=3)
    values.update(over)
    with patch.object(live_env, "plugin_info", return_value=values["plugin"]), \
            patch.dict(os.environ, {"Z0LIVE_TV_IP": ""}), \
            patch.object(live_env, "plugin_enabled", return_value=values["enabled"]), \
            patch.object(live_env, "profile_model", return_value=values["profile_model"]), \
            patch.object(live_env, "session_model", return_value=values["session_model"]), \
            patch.object(live_env, "tv_now", return_value=values["tv"]), \
            patch.object(live_env, "dispatch_state", return_value=values["dispatch"]), \
            patch.object(live_env, "board_counts", return_value=values["board"]), \
            patch.object(live_env, "disk_free", return_value=values["disk"]), \
            patch.object(live, "configured_engine", return_value=values["engine_setting"]), \
            patch.object(live.lane_layout, "load", return_value=values["layout"]), \
            patch.object(live.lane_layout, "running", return_value=values["running"]), \
            patch.object(live, "RELEASE", "123abcd"):
        yield values


def new_call(profile="fixture-profile", engine="gpt-live"):
    with patch.dict(os.environ, {"HERMES_VOICE_ENGINE": engine}):
        call = live.Call(live.Manager(None), profile=profile)
    call.started_wall = STARTED
    call.client = "phone"
    call.gpt_first_reply = True  # these fixtures normally exercise in-call updates
    sent = []
    call.send = lambda event, to_provider=False, **_: sent.append(event) if to_provider else None
    call.subscription.ready.set()
    return call, sent


def read(call, **over):
    with sources(**over):
        return asyncio.run(call.read_environment())


class RenderTests(unittest.TestCase):
    def test_silent_sources_say_unknown_and_nothing_is_defaulted(self):
        text = live_env.render({"now": STARTED + 60, "started": STARTED})
        for line in ("release unknown", "Caller's device: unknown", "Voice engine on this call: unknown, model unknown",
                     "chat model unknown", "TV network: unknown (no probe result)", "z0 app: unknown (heartbeat unknown)",
                     "Second voice / guests: unknown", "Hermes work dispatch: unknown", "home disk free: unknown"):
            self.assertIn(line, text)
        for guess in ("gpt-live-1-codex", "GPT-Live", "Opus", "phone", "official Hermes mobile app"):
            self.assertNotIn(guess, text)

    def test_grok_engine_says_grok_and_the_setting_for_the_next_call_is_named_as_such(self):
        text = live_env.render({"engine": "grok", "model": "grok-voice-latest", "voice": "eve", "next_engine": "gpt-live",
                                "now": STARTED + 754, "started": STARTED})
        self.assertIn("Voice engine on this call: Grok Voice (xAI), model grok-voice-latest, voice eve.", text)
        self.assertIn("applies to the next call, this call stays on Grok Voice (xAI)", text)
        self.assertIn("This call started at 09:42:58", text)
        self.assertIn("12 min ago as of 09:55:32", text)

    def test_dispatch_pause_is_said_with_reason_and_since(self):
        text = live_env.render({"dispatch": {"paused": True, "reason": "disk-guard: fixture disk below threshold",
                                             "since": "2031-02-04T09:42:37+00:00"},
                                "board": {"running": 25, "blocked": 45}, "disk": {"free_gb": 12.0, "pct": 2.6},
                                "now": STARTED})
        self.assertIn("PAUSED (global emergency stop, since 2031-02-04T09:42:37+00:00, reason: disk-guard", text)
        self.assertIn("board: 45 blocked, 25 running", text)
        self.assertIn("home disk free: 12.0 GB (2.6%)", text)

    def test_the_clock_and_drifting_counts_are_not_a_change(self):
        a = {"engine": "gpt-live", "now": 1.0, "disk": {"free_gb": 1}, "board": {"running": 1},
             "tv": {"foreground": True, "reachable": True, "heartbeat_at": 1, "checked_at": 1},
             "lanes": {"layout": "x", "running": 1}}
        b = {"engine": "gpt-live", "now": 2.0, "disk": {"free_gb": 2}, "board": {"running": 2},
             "tv": {"foreground": True, "reachable": True, "heartbeat_at": 2, "checked_at": 2},
             "lanes": {"layout": "x", "running": 2}}
        self.assertEqual(live_env.stable(a), live_env.stable(b))
        self.assertNotEqual(live_env.stable(a), live_env.stable({**b, "engine": "grok"}))
        self.assertNotEqual(live_env.stable(a), live_env.stable({**b, "tv": {**b["tv"], "reachable": False}}))


class SourceTests(unittest.TestCase):
    def setUp(self):
        self.home = Path(self.enterContext(tempfile.TemporaryDirectory()))
        (self.home / ".hermes/profiles/fixture-profile").mkdir(parents=True)

    def config(self, text):
        (self.home / ".hermes/profiles/fixture-profile/config.yaml").write_text(text)

    def test_profile_config_gives_chat_model_and_plugin_enablement(self):
        self.config('model:\n  provider: fixture-provider\n  default: "fixture-chat-model"\n\n'
                    '  reasoning_effort: medium\nagent:\n  x: 1\nplugins:\n  enabled:\n    - aodl\n    - z0live\n'
                    '  disabled: []\n')
        self.assertEqual(live_env.profile_model("fixture-profile", self.home),
                         {"provider": "fixture-provider", "model": "fixture-chat-model"})
        self.assertTrue(live_env.plugin_enabled("fixture-profile", home=self.home))
        self.config("plugins:\n  enabled: [aodl, done-gate]\n")
        self.assertFalse(live_env.plugin_enabled("fixture-profile", home=self.home))
        self.assertIsNone(live_env.plugin_enabled("nobody", home=self.home))
        self.assertIsNone(live_env.profile_model("nobody", self.home))

    def test_estop_sentinel_is_the_dispatch_pause(self):
        self.assertEqual(live_env.dispatch_state("fixture-profile", self.home), {"paused": False})
        (self.home / ".hermes/ESTOP").write_text(json.dumps({"reason": "disk-guard", "engaged_at": "2031-02-04T09:42"}))
        self.assertEqual(live_env.dispatch_state("fixture-profile", self.home),
                         {"paused": True, "reason": "disk-guard", "since": "2031-02-04T09:42"})
        (self.home / ".hermes/ESTOP").write_text("")  # an empty sentinel still pauses (Hermes fails safe)
        self.assertTrue(live_env.dispatch_state("fixture-profile", self.home)["paused"])

    def test_plugin_manifest_and_board_counts(self):
        root = self.home / "rel"
        root.mkdir()
        (root / "plugin.yaml").write_text('name: z0live\nversion: "0.2.0"\nmanifest_version: 1\n')
        self.assertEqual(live_env.plugin_info(root), {"name": "z0live", "version": "0.2.0"})
        self.assertIsNone(live_env.plugin_info(self.home / "missing"))
        self.assertEqual(live_env.board_counts(lambda: [{"status": "running"}, {"status": "done"}, {"status": "blocked"},
                                                        {"status": "running"}]), {"running": 2, "blocked": 1})

        def broken():
            raise OSError("locked")
        self.assertIsNone(live_env.board_counts(broken))  # unreadable is unknown, never zero

    def test_device_only_from_what_the_client_sent(self):
        self.assertEqual(live_env.client_surface({"User-Agent": "Dart/3.5 (dart:io) Android 15"}), "phone")
        self.assertEqual(live_env.client_surface({"X-Hermes-Client-Platform": "desktop"}), "desktop")
        self.assertEqual(live_env.client_surface({}, {"client": {"platform": "phone"}}), "phone")
        self.assertIsNone(live_env.client_surface({"User-Agent": "Dart/3.5 (dart:io)"}))
        self.assertIsNone(live_env.client_surface({}))


class PersonaTests(unittest.TestCase):
    def test_persona_no_longer_claims_the_official_mobile_app_and_defers_to_the_live_note(self):
        persona = " ".join(live.PERSONA.split())
        self.assertNotIn("official Hermes mobile app", persona)
        self.assertIn('A "Live environment" note says', persona)
        self.assertIn("never from memory or a guess", persona)


class CallEnvironmentTests(unittest.IsolatedAsyncioTestCase):
    async def test_tv_network_can_answer_when_the_app_heartbeat_is_stale(self):
        call, sent = new_call()
        call.observe_tv_presence({"present": False, "power": None, "why": "tv power no answer",
                                  "app_age_s": 90})
        with sources(), patch.dict(os.environ, {"Z0LIVE_TV_IP": "192.0.2.10"}), \
                patch("socket.create_connection"):
            await call.read_environment()
        call.deliver_environment("changed")
        note = "".join(c["text"] for e in sent if e["type"] == "session.context.append" for c in e["content"])
        self.assertIn("TV network: reachable (TCP :8002", note)
        self.assertIn("z0 app: not in foreground (heartbeat 1 min ago)", note)
        self.assertIn("Ask a lane to check the TV", note)
        self.assertNotIn("tv power no answer", note)
        self.assertNotIn("away or off", note)

    async def test_failed_tcp_probe_does_not_override_a_fresh_app_heartbeat(self):
        call, _ = new_call()
        call.observe_tv_presence({"present": False, "app_age_s": 2})
        with sources(), patch.dict(os.environ, {"Z0LIVE_TV_IP": "192.0.2.10"}), \
                patch("socket.create_connection", side_effect=TimeoutError):
            await call.read_environment()
        note = call.environment_text()
        self.assertIn("TV network: unreachable (TCP :8002", note)
        self.assertIn("z0 app: in foreground", note)

    async def test_refused_port_is_reachable_and_a_blocked_probe_is_unknown(self):
        call, _ = new_call()
        cases = ((ConnectionRefusedError(errno.ECONNREFUSED, "refused"), "TV network: reachable (TCP :8002, "),
                 (OSError(errno.EHOSTUNREACH, "No route to host"),
                  "TV network: unknown (TCP :8002 failed: EHOSTUNREACH, "))
        for error, line in cases:
            with sources(), patch.dict(os.environ, {"Z0LIVE_TV_IP": "192.0.2.10"}), \
                    patch("socket.create_connection", side_effect=error):
                await call.read_environment()
            self.assertIn(line, call.environment_text())

    async def test_startup_updates_coalesce_until_first_reply(self):
        call, sent = new_call()
        call.gpt_first_reply = False
        with sources():
            await call.read_environment()
            call.deliver_environment("opening")
            call.observe_tv_presence({"present": False, "app_age_s": 90})
            await call.read_environment()
            call.deliver_environment("changed")
        self.assertEqual(sent, [])
        call.message(json.dumps({"type": "input_transcript.added", "item": {"text": "Hello, how are you?"}}), True)
        call.message(json.dumps({"type": "turn.done", "turn": {"role": "assistant", "transcript": "I'm doing well."}}), True)
        call.deliver_environment("after_first_reply")
        notes = "".join(c["text"] for e in sent if e["type"] == "session.context.append" for c in e["content"])
        self.assertEqual(notes.count("Live environment update."), 1)
        self.assertIn("z0 app: not in foreground", notes)

    async def test_gpt_call_block_names_the_live_leg_profile_chat_model_start_and_tv(self):
        call, _ = new_call()
        call.observe_tv_presence({"present": True, "app_age_s": 2})
        with sources(session_model="fixture-chat-model"):
            call.chat = "fixture-session"
            await call.read_environment()
        text = call.environment_text(STARTED + 125)
        for fact in ("release 123abcd", "z0live Hermes plugin v0.2.0 is enabled in Hermes profile fixture-profile",
                     "Caller's device: phone",
                     "Voice engine on this call: GPT-Live (OpenAI, ChatGPT subscription voice), model gpt-live-1-codex, "
                     "voice sol.",
                     "profile fixture-profile; chat model fixture-chat-model (from the chat this call is bound to); "
                     "bound to a chat", "This call started at 09:42:58", "2 min ago as of 09:45:03",
                     "TV network: unknown (no probe result)", "z0 app: in foreground", "; app page: factory",
                     "Background TV agent jobs running: 3", "Second voice / guests: none",
                     "Hermes work dispatch: running"):
            self.assertIn(fact, text)
        self.assertTrue(call.voice_persona().startswith(live.PERSONA))
        self.assertIn(text.splitlines()[1], call.voice_persona())

    async def test_gpt_delivery_appends_latest_environment_without_mutating_session(self):
        call, sent = new_call()
        for reason, setting in (("changed", "grok"), ("clock", "gpt-live")):
            with self.subTest(reason=reason):
                await asyncio.to_thread(read, call, engine_setting=setting)
                sent.clear()
                call.deliver_environment(reason)
                self.assertEqual({(e["type"], e.get("channel")) for e in sent},
                                 {("session.context.append", "developer")})
                notes = "".join(c["text"] for e in sent for c in e["content"])
                self.assertIn("Live environment update.", notes)
                self.assertIn("Voice engine on this call: GPT-Live", notes)
                next_engine = "The engine setting now says Grok Voice (xAI); that applies to the next call"
                self.assertEqual(next_engine in notes, setting == "grok")

    async def test_grok_call_says_grok_and_refreshes_only_its_instructions(self):
        call, _ = new_call(engine="grok")
        self.assertIsInstance(call.leg, live.grok_leg.GrokLeg)
        raws = []

        async def raw(event, **_):
            raws.append(event)
        call.leg.raw = raw
        call.leg.ws = type("WS", (), {"closed": False})()
        call.leg.ready = True
        with patch.object(live.grok_leg, "URL", "wss://api.x.ai/v1/realtime?model=grok-voice-latest"):
            await asyncio.to_thread(read, call)
            self.assertIn("Voice engine on this call: Grok Voice (xAI), model grok-voice-latest", call.voice_persona())
            call.deliver_environment("changed")
        await asyncio.sleep(0)
        self.assertEqual(len(raws), 1)
        self.assertEqual(raws[0]["type"], "session.update")
        self.assertEqual(set(raws[0]["session"]), {"instructions"})  # voice, VAD, tool, audio formats stay
        self.assertIn("Grok Voice (xAI)", raws[0]["session"]["instructions"])
        self.assertNotIn("GPT-Live (OpenAI", raws[0]["session"]["instructions"].split("Live environment")[1])

    async def test_switching_the_engine_setting_mid_call_is_a_change_that_names_both(self):
        call, sent = new_call()
        self.assertTrue(await asyncio.to_thread(read, call))  # the first read
        self.assertFalse(await asyncio.to_thread(read, call))  # nothing changed
        self.assertTrue(await asyncio.to_thread(read, call, engine_setting="grok"))
        text = call.environment_text()
        self.assertIn("Voice engine on this call: GPT-Live", text)
        self.assertIn("The engine setting now says Grok Voice (xAI); that applies to the next call", text)

    async def test_watcher_delivers_tv_change_at_once_and_skips_unchanged_polls(self):
        call, sent = new_call()
        with sources(), patch.object(live_env, "POLL_SECONDS", 30), patch.object(live_env, "CLOCK_REFRESH", 3600):
            await call.read_environment()
            call.env_sent_at = time.monotonic()
            task = asyncio.create_task(call.watch_environment())
            call.env_changed()  # an unchanged re-read: nothing sent
            await asyncio.sleep(0.2)
            self.assertEqual(sent, [])
            call.observe_tv_presence({"present": False, "app_age_s": 60})
            for _ in range(50):
                if sent:
                    break
                await asyncio.sleep(0.02)
            call.closed = True
            call.env_changed()
            await asyncio.wait_for(task, 1)
        notes = "".join(c["text"] for e in sent if e["type"] == "session.context.append" for c in e["content"])
        self.assertIn("z0 app: not in foreground (heartbeat 1 min ago)", notes)

    async def test_lanes_and_hermes_requests_carry_the_block_in_the_user_turn(self):
        call, _ = new_call()
        await asyncio.to_thread(read, call)
        seen = {}

        async def race(http, name, bindings, context, request, *, choices=None):
            seen[name] = context
            return "", "", 0.0, []
        with patch.object(live.tiers, "race", race), patch.object(live.tiers, "conductor_mode", return_value="normal"), \
                patch.object(live, "live_picture", return_value=""):
            await call.tier_lanes("d1", "what voice are you")
        self.assertTrue(seen)
        self.assertTrue(all("Voice engine on this call: GPT-Live" in c for c in seen.values()))
        self.assertNotIn("Live environment", live.tiers.SYSTEM)  # the cached system prompt is unchanged
        self.assertIn("Voice engine on this call: GPT-Live", call.host_context("d1"))
        self.assertIn("Voice engine on this call: GPT-Live", call.side_request("which engine?"))

    async def test_second_voice_gets_the_block(self):
        call, _ = new_call()
        notes = []

        class Guest(live.GPTGuest):
            def __init__(self):
                self.config = live.guest_voice.GuestConfig("gpt-live", "Robin", "ember", "fixture-profile")
                self.closed = False

            def note(self, text):
                notes.append(text)
        call.guest = Guest()
        await asyncio.to_thread(read, call)
        self.assertIn("Robin as the second voice (Hermes profile fixture-profile, GPT-Live voice ember)", call.environment_text())
        call.deliver_environment("changed")
        self.assertEqual(len(notes), 1)
        self.assertIn("Second voice / guests: Robin as the second voice", notes[0])

    async def test_replay_and_bare_calls_get_no_block(self):
        call, _ = new_call()
        self.assertEqual(call.environment_text(), "")  # nothing read yet
        await asyncio.to_thread(read, call)
        call.live_records = False
        self.assertEqual(call.environment_text(), "")
        self.assertEqual(call.voice_persona(), live.PERSONA)


if __name__ == "__main__":
    unittest.main()
