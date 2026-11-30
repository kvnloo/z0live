"""Real Claude connector, real process + relay path, fictional CLI and fictional upstream only."""
import json
import os
import sys
import time
import unittest
from http.server import BaseHTTPRequestHandler
from pathlib import Path
from unittest.mock import patch

import claude_pinned
from claude_pinned import Enrollment, enroll_claude
from pinned_lane import Route
from test_lane_server import lane_server, serve
from test_pinned_lane import post, run_lane

HERE = Path(__file__).resolve().parent
CLI = [sys.executable, '-I', str(HERE / 'fixture_claude_cli.py')]
P = 'claude-subscription-directsdk-experimental'
HAIKU = Route(P, 'claude-haiku-5-5', 'fictional-seat')
SONNET = Route(P, 'claude-sonnet-5-5', 'fictional-seat')
# Fictional tokens, orgs and emails. Nothing here names a real account.
SEATS = {'fixture-token-a': ('org-orchard', 'acct-orchard', 'orchard@example.invalid'),
         'fixture-token-b': ('org-moon', 'acct-moon', 'moon@example.invalid')}
TEXT = 'A fictional orchard.'


class ClaudePinnedTest(unittest.TestCase):
    def setUp(self):
        self.calls, self.mode = [], 'ok'
        fixture = self

        class Anthropic(BaseHTTPRequestHandler):
            def reply(self, status, payload, headers=()):
                data = payload if isinstance(payload, bytes) else json.dumps(payload).encode()
                self.send_response(status)
                for key, value in headers:
                    self.send_header(key, value)
                self.send_header('Content-Length', str(len(data)))
                self.end_headers()
                self.wfile.write(data)

            def do_GET(self):
                token = (self.headers['Authorization'] or '').removeprefix('Bearer ')
                fixture.calls.append((self.path, token, None))
                if self.path != '/api/oauth/profile' or token not in SEATS:
                    return self.reply(401, {'error': 'fictional'})
                org, account, email = SEATS[token]
                self.reply(200, {'account': {'uuid': account, 'email': email},
                                 'organization': {'uuid': org}})

            def do_POST(self):
                token = (self.headers['Authorization'] or '').removeprefix('Bearer ')
                body = json.loads(self.rfile.read(int(self.headers['Content-Length'])))
                fixture.calls.append((self.path, token, body))
                mode = fixture.mode
                if mode == 'timeout':
                    time.sleep(.6)
                    return
                if mode == 'http_error':
                    return self.reply(529, {'type': 'error', 'error': {'type': 'overloaded_error'}})
                org = SEATS[token][0]
                usage = {'input_tokens': 12, 'output_tokens': 1, 'cache_read_input_tokens': 0,
                         'cache_creation_input_tokens': 0}
                start = {'type': 'message_start', 'message': {
                    'id': 'msg-fixture', 'model': 'claude-other' if mode == 'model_fallback' else body['model'],
                    'content': [], 'usage': usage}}
                delta_usage = {} if mode == 'missing_usage' else {'output_tokens': 5}
                events = [start,
                          {'type': 'content_block_start', 'index': 0, 'content_block': {'type': 'text', 'text': ''}},
                          {'type': 'content_block_delta', 'index': 0, 'delta': {'type': 'text_delta', 'text': TEXT}},
                          {'type': 'content_block_stop', 'index': 0},
                          {'type': 'message_delta', 'delta': {'stop_reason': 'end_turn'}, 'usage': delta_usage},
                          {'type': 'message_stop'}]
                if mode == 'truncated':
                    events = events[:3]
                sse = b''.join(b'event: %s\ndata: %s\n\n' % (e['type'].encode(), json.dumps(e).encode()) for e in events)
                headers = [('Content-Type', 'text/event-stream'), ('request-id', 'req_fixture')]
                if mode != 'missing_org':
                    headers.append(('anthropic-organization-id', 'org-elsewhere' if mode == 'org_fallback' else org))
                self.reply(200, sse, headers)

            def log_message(self, *_):
                pass

        upstream = serve(Anthropic)
        self.base = f'http://127.0.0.1:{upstream.__enter__()}'
        self.addCleanup(upstream.__exit__, None, None, None)
        legacy = patch.object(lane_server, 'call_llm', side_effect=AssertionError('legacy dispatch'))
        legacy.start()
        self.addCleanup(legacy.stop)

    def env(self, token='fixture-token-a', cli_mode=''):
        return {'PATH': os.environ.get('PATH', ''), 'FIXTURE_CLAUDE_TOKEN': token, 'FIXTURE_CLI_MODE': cli_mode}

    def enroll(self, route=HAIKU, email='orchard@example.invalid', **env):
        return enroll_claude(route, email, command=CLI, upstream=self.base, env=self.env(**env), timeout=5)

    def ask(self, port, route=HAIKU, **changes):
        return post(port, '/v1/ask-pinned', {**route._asdict(), 'user': 'Find the fictional orchard.',
                                             'max_tokens': 32, 'timeout': 5, **changes}, timeout=8)

    def messages(self):
        return [c for c in self.calls if c[0] == '/v1/messages']

    def test_cli_env_strips_backend_overrides_and_disables_thinking(self):
        env = claude_pinned._env({'ANTHROPIC_API_KEY': 'fictional', 'ANTHROPIC_BASE_URL': 'http://elsewhere',
                                  'CLAUDE_CODE_DISABLE_THINKING': '0', 'CLAUDE_CONFIG_DIR': '/tmp/other'},
                                 '~/.claude', 'http://127.0.0.1:1/pin/x', 64)
        self.assertNotIn('ANTHROPIC_API_KEY', env)
        self.assertNotIn('CLAUDE_CONFIG_DIR', env)
        self.assertEqual((env['ANTHROPIC_BASE_URL'], env['CLAUDE_CODE_DISABLE_THINKING'], env['CLAUDE_CODE_MAX_RETRIES']),
                         ('http://127.0.0.1:1/pin/x', '1', '0'))

    def test_enrollment_is_identity_only_and_checks_the_ledger_seat(self):
        enrollment = self.enroll()
        self.assertEqual((enrollment.binding.principal, enrollment.account), ('org-orchard', 'acct-orchard'))
        self.assertEqual(self.messages(), [])
        self.assertEqual([c[:2] for c in self.calls], [('/api/oauth/profile', 'fixture-token-a')])
        with self.assertRaisesRegex(claude_pinned.EnrollmentError, 'ledger_account_mismatch'):
            self.enroll(email='moon@example.invalid')
        self.assertEqual(self.messages(), [])

    def test_exact_route_returns_native_receipt_from_the_same_credential(self):
        enrollment = self.enroll()
        self.calls.clear()
        with self.assertRaisesRegex(claude_pinned.EnrollmentError, 'route_outside_enrollment'):
            enrollment.bind(SONNET._replace(account='another-seat'))
        with run_lane({HAIKU: enrollment.binding, SONNET: enrollment.bind(SONNET)}) as port:
            for route in (HAIKU, SONNET):
                status, result = self.ask(port, route)
                self.assertEqual(status, 200, result)
                self.assertEqual(result['text'], TEXT)
                self.assertEqual(result['receipt'], {
                    'served_provider': P, 'served_model': route.model, 'served_account': 'org-orchard',
                    'request_id': 'req_fixture', 'usage': {
                        'input_tokens': 12, 'output_tokens': 5, 'cache_read_input_tokens': 0,
                        'cache_write_input_tokens': 0, 'input_includes_cache': False}})
        # Identity then one inference per ask, both on the one token the CLI sent.
        self.assertEqual([c[:2] for c in self.calls], [('/api/oauth/profile', 'fixture-token-a'),
                                                       ('/v1/messages', 'fixture-token-a')] * 2)
        self.assertEqual([c[2]['model'] for c in self.messages()], [HAIKU.model, SONNET.model])

    def test_other_login_is_refused_before_inference(self):
        binding = self.enroll().binding
        self.calls.clear()
        with run_lane({HAIKU: claude_pinned.rebind(binding, env=self.env(token='fixture-token-b'))}) as port:
            self.assertEqual(self.ask(port), (403, {'error': 'credential_mismatch'}))
        self.assertEqual([c[:2] for c in self.calls], [('/api/oauth/profile', 'fixture-token-b')])

    def test_cli_retry_or_side_request_never_reaches_upstream_twice(self):
        for cli_mode in ('retry', 'trailing_system', 'side_request_first', 'assistant_turn'):
            with self.subTest(cli_mode=cli_mode):
                binding = claude_pinned.rebind(self.enroll().binding, env=self.env(cli_mode=cli_mode))
                self.calls.clear()
                with run_lane({HAIKU: binding}) as port:
                    status, result = self.ask(port)
                if cli_mode in ('retry', 'trailing_system'):
                    self.assertEqual(status, 200, result)
                else:
                    self.assertEqual((status, result['error']), (502, 'unexpected_native_request'))
                self.assertLessEqual(len(self.messages()), 1)

    def test_substitution_missing_receipt_and_failures_publish_no_text(self):
        binding = self.enroll().binding
        with run_lane({HAIKU: binding}) as port:
            for mode, status, error in (
                ('model_fallback', 502, 'provider_fallback'), ('org_fallback', 502, 'provider_fallback'),
                ('missing_org', 502, 'missing_native_receipt'), ('missing_usage', 502, 'missing_native_receipt'),
                ('truncated', 502, 'unusable_reply'), ('http_error', 502, 'pinned_transport_error'),
                ('timeout', 504, 'provider_timeout'),
            ):
                with self.subTest(mode=mode):
                    self.calls.clear()
                    self.mode = mode
                    got, result = self.ask(port, timeout=.4 if mode == 'timeout' else 5)
                    self.assertEqual((got, result['error']), (status, error))
                    self.assertNotIn('text', result)
                    self.assertEqual(len(self.messages()), 1)
                    if mode == 'model_fallback':
                        self.assertEqual(result['receipt']['served_model'], 'claude-other')
                    if mode == 'org_fallback':
                        self.assertEqual(result['receipt']['served_account'], 'org-elsewhere')
                    if mode == 'missing_usage':
                        self.assertIsNone(result['receipt']['usage']['output_tokens'])
                        self.assertEqual(result['receipt']['usage']['cache_read_input_tokens'], 0)
        lane_server.call_llm.assert_not_called()


if __name__ == '__main__':
    unittest.main()
