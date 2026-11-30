import json
import unittest
from unittest.mock import patch

import radar_feedback


class GrammarTests(unittest.TestCase):
    def test_whole_commands(self):
        cases = [("Pin that.", "pin", None), ("No, the other one.", "reject", None),
                 ("Yes—that’s it!", "confirm", None), ("The third one.", "focus", "third"),
                 ("The zero live one.", "focus", "zero live"), ("Open it.", "open", None),
                 ("Open glide.", "open", "glide"), ("Go back.", "back", None),
                 ("Clear the board.", "clear", None), ("More like that.", "expand", None)]
        for text, operation, name in cases:
            with self.subTest(text=text):
                got = radar_feedback.parse(text)
                self.assertEqual((got['op'], got.get('name'), got['utt']), (operation, name, text))

    def test_conversation_is_not_a_board_command(self):
        for text in ("No worries.", "No, actually I have another question.", "Can you pin that?",
                     "That one seems better.", "Open it?", "Open it and show me what changed."):
            with self.subTest(text=text):
                got = radar_feedback.parse(text)
                if text.startswith("Open it and"):
                    # Named selectors take effect only when the entire name matches an active card.
                    self.assertEqual(got.get('name'), 'it and show me what changed')
                else:
                    self.assertIsNone(got)


class AdapterTests(unittest.IsolatedAsyncioTestCase):
    async def test_command_audio_is_silent_then_regular_audio_passes(self):
        from av import AudioFrame
        from collections import Counter
        from types import SimpleNamespace
        from mobile_live import AudioBridge

        class Output:
            async def recv(self):
                frame = AudioFrame(format='s16', layout='mono', samples=960)
                frame.sample_rate = 48000
                frame.planes[0].update(b'\x10\x10' * 960)
                return frame

        call = SimpleNamespace(counts=Counter(), heard_user=True, radar_quiet=True, duplex=None,
                               protocol=SimpleNamespace(user_open=False), passthru=None, muted=False,
                               trace=lambda *args, **kwargs: None)
        bridge = AudioBridge(Output(), call, 'output')
        self.assertFalse(any(bytes((await bridge.recv()).planes[0])))
        call.radar_quiet = False
        self.assertTrue(any(bytes((await bridge.recv()).planes[0])))

    async def test_matched_turn_drops_early_and_late_delegations_then_restores_normal_reply(self):
        from mobile_live import Call, Protocol
        from collections import Counter
        from types import SimpleNamespace
        from unittest.mock import Mock

        call = object.__new__(Call)
        call.__dict__.update(closed=False, muted=False, approvals={}, heard_user=True, profile='tek',
                             approval_quiet_until=0, counts=Counter(), protocol=Protocol(host_delegation=True),
                             trace=Mock(turn_id=1, delegations={}), duplex=None, leg=None, guest=None, relay=None, ack_due=False,
                             verbatim=False, passthru=None, card_turn=0, readback_turn=-1, host_slots=SimpleNamespace(),
                             engine='grok', send=Mock(), lane_command=Mock(return_value=False),
                             bot_ask=Mock(return_value=False), route_readback=Mock(return_value=False))

        def receive(kind, **event):
            call.message(json.dumps(dict(type=kind, **event)), True)

        def delegation(id):
            receive('delegation.created', item=dict(id=id, target='client', content=[{'text': 'Pin that'}]))

        with patch.object(radar_feedback, 'active', return_value=True), patch.object(radar_feedback, 'dispatch', return_value=True) as dispatch:
            receive('turn.created', turn={'role': 'user'})
            receive('input_transcript.added', item={'text': 'Pin that.'})
            delegation('early')
            receive('turn.created', turn={'role': 'assistant'})
            receive('output_transcript.added', item={'text': 'I could pin it.'})
            receive('turn.done', turn={'role': 'user', 'transcript': 'Pin that.'})
            delegation('late')
            receive('output_transcript.added', item={'text': 'Pinned.'})
            dispatch.assert_called_once_with(call.trace, {'op': 'pin', 'utt': 'Pin that.'})
        self.assertTrue(call.radar_quiet)
        self.assertEqual([m.args[0]['type'] for m in call.send.call_args_list], ['session.input_transcript.delta'])
        receive('turn.created', turn={'role': 'user'})
        receive('input_transcript.added', item={'text': 'No worries.'})
        receive('turn.done', turn={'role': 'user', 'transcript': 'No worries.'})
        receive('output_transcript.added', item={'text': 'Okay.'})
        self.assertFalse(call.radar_quiet)
        self.assertEqual(call.send.call_args.args[0]['delta'], 'Okay.')
