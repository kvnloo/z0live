"""Real Codex connector over the real lane HTTP path, fictional Codex backend and tokens only."""
import base64
import json
import time
import unittest
from http.server import BaseHTTPRequestHandler
from unittest.mock import patch

import codex_pinned
from codex_pinned import enroll_codex, sha12
from pinned_lane import Route
from test_lane_server import lane_server, serve
from test_pinned_lane import post, run_lane

P = 'openai-codex'
TERRA = Route(P, 'gpt-6.1-terra', 'fictional-codex-seat')
SOL = Route(P, 'gpt-6.2-sol', 'fictional-codex-seat')


def fake_jwt(name, claimed='claimed-by-jwt'):
    """Fictional unsigned JWT-shaped token whose claim names a workspace the backend will NOT echo back."""
    claim = base64.urlsafe_b64encode(json.dumps(
        {'https://api.openai.com/auth': {'chatgpt_account_id': claimed}}).encode()).decode().rstrip('=')
    return f'fixture.{claim}.{name}'


TOKEN_A, TOKEN_B, TOKEN_UNKNOWN = fake_jwt('a'), fake_jwt('b'), fake_jwt('unknown')
# Fictional tokens -> (account_id, email). Nothing here names a real account.
SEATS = {TOKEN_A: ('acct-lantern', 'lantern@example.invalid'),
         TOKEN_B: ('acct-river', 'river@example.invalid')}
METER = sha12('lantern@example.invalid')
TEXT = 'A fictional lantern city.'


class CodexPinnedTest(unittest.TestCase):
    def setUp(self):
        self.calls, self.mode, self.limit_reached = [], 'ok', False
        fixture = self

        class Codex(BaseHTTPRequestHandler):
            def reply(self, status, data, ctype='application/json'):
                data = data if isinstance(data, bytes) else json.dumps(data).encode()
                self.send_response(status)
                self.send_header('Content-Type', ctype)
                self.send_header('Content-Length', str(len(data)))
                self.end_headers()
                self.wfile.write(data)

            def token(self):
                return (self.headers['Authorization'] or '').removeprefix('Bearer ')

            def do_GET(self):
                fixture.calls.append((self.path, self.token(), self.headers.get('ChatGPT-Account-ID'), None))
                if self.path != '/backend-api/wham/usage' or self.token() not in SEATS:
                    return self.reply(401, {'error': 'fictional'})
                account, email = SEATS[self.token()]
                # Like the real backend: no workspace hint -> null account; any hint -> the token's real one.
                self.reply(200, {'account_id': account if self.headers.get('ChatGPT-Account-ID') else None, 'email': email, 'user_id': 'user-fixture',
                                 'rate_limit': {'allowed': not fixture.limit_reached,
                                                'limit_reached': fixture.limit_reached}})

            def do_POST(self):
                body = json.loads(self.rfile.read(int(self.headers['Content-Length'])))
                fixture.calls.append((self.path, self.token(), self.headers.get('ChatGPT-Account-ID'), body))
                mode = fixture.mode
                if mode == 'timeout':
                    time.sleep(.6)
                    return
                if mode == 'http_error':
                    return self.reply(503, {'error': 'fictional overload'})
                usage = {'input_tokens': 21, 'output_tokens': 7, 'input_tokens_details': {'cached_tokens': 0}}
                if mode == 'missing_usage':
                    usage = {'input_tokens': 21}
                response = {'id': 'resp_fixture', 'status': 'completed',
                            'model': 'gpt-other' if mode == 'model_fallback' else body['model'],
                            'output': [{'type': 'message', 'role': 'assistant',
                                        'content': [{'type': 'output_text', 'text': TEXT}]}], 'usage': usage}
                events = [{'type': 'response.created', 'response': {'id': 'resp_fixture', 'status': 'in_progress'}},
                          {'type': 'response.output_text.delta', 'delta': TEXT}]
                if mode == 'incomplete':
                    events.append({'type': 'response.incomplete', 'response': dict(response, status='incomplete')})
                elif mode != 'truncated':
                    events.append({'type': 'response.completed', 'response': response})
                sse = b''.join(b'event: %s\ndata: %s\n\n' % (e['type'].encode(), json.dumps(e).encode())
                               for e in events)
                self.reply(200, sse, 'text/event-stream')

            def log_message(self, *_):
                pass

        upstream = serve(Codex)
        self.base = f'http://127.0.0.1:{upstream.__enter__()}/backend-api'
        self.addCleanup(upstream.__exit__, None, None, None)
        legacy = patch.object(lane_server, 'call_llm', side_effect=AssertionError('legacy dispatch'))
        legacy.start()
        self.addCleanup(legacy.stop)
        self.token = TOKEN_A

    def source(self):
        return self.token

    def enroll(self, meter=METER):
        return enroll_codex(meter, token_source=self.source, backend=self.base, timeout=5)

    def ask(self, port, route=TERRA, **changes):
        return post(port, '/v1/ask-pinned', {**route._asdict(), 'system': 'Be brief.',
                                             'user': 'Name a fictional lantern city.', 'max_tokens': 32,
                                             'timeout': 5, **changes}, timeout=8)

    def responses(self):
        return [c for c in self.calls if c[0].endswith('/codex/responses')]

    def test_enrollment_is_identity_only_and_checks_the_meter_account(self):
        binding = self.enroll()
        self.assertEqual(binding.principal, 'acct-lantern')
        self.assertEqual(self.responses(), [])
        self.assertEqual(self.calls[0][2], 'claimed-by-jwt')  # hint only; the answer comes from the backend
        with self.assertRaisesRegex(codex_pinned.EnrollmentError, 'ledger_account_mismatch'):
            self.enroll(meter=sha12('river@example.invalid'))
        self.assertEqual(self.responses(), [])

    def test_exact_routes_return_native_receipts_on_the_identified_token(self):
        binding = self.enroll()
        self.calls.clear()
        with run_lane({TERRA: binding, SOL: binding}) as port:
            for route in (TERRA, SOL):
                status, result = self.ask(port, route)
                self.assertEqual(status, 200, result)
                self.assertEqual(result['text'], TEXT)
                self.assertEqual(result['receipt'], {
                    'served_provider': P, 'served_model': route.model, 'served_account': 'acct-lantern',
                    'request_id': 'resp_fixture', 'usage': {
                        'input_tokens': 21, 'output_tokens': 7, 'cache_read_input_tokens': 0,
                        'cache_write_input_tokens': None, 'input_includes_cache': True}})
        self.assertEqual([(c[0].rsplit('/', 1)[-1], c[1], c[2]) for c in self.calls],
                         [('usage', TOKEN_A, 'acct-lantern'), ('responses', TOKEN_A, 'acct-lantern')] * 2)
        sent = self.responses()[0][3]
        self.assertEqual((sent['model'], sent['store'], sent['stream'], sent['instructions']),
                         (TERRA.model, False, True, 'Be brief.'))
        self.assertNotIn('max_output_tokens', sent)

    def test_other_login_or_exhausted_quota_is_refused_before_inference(self):
        binding = self.enroll()
        self.calls.clear()
        with run_lane({TERRA: binding}) as port:
            self.token = TOKEN_B
            self.assertEqual(self.ask(port), (403, {'error': 'credential_mismatch'}))
            self.token, self.limit_reached = TOKEN_A, True
            self.assertEqual(self.ask(port), (429, {'error': 'provider_quota_exhausted'}))
            self.token = TOKEN_UNKNOWN
            self.assertEqual(self.ask(port), (502, {'error': 'identity_unavailable'}))
        self.assertEqual(self.responses(), [])

    def test_substitution_missing_receipt_and_failures_publish_no_text(self):
        binding = self.enroll()
        with run_lane({TERRA: binding}) as port:
            for mode, status, error in (
                ('model_fallback', 502, 'provider_fallback'), ('missing_usage', 502, 'missing_native_receipt'),
                ('incomplete', 502, 'unusable_reply'), ('truncated', 502, 'unusable_reply'),
                ('http_error', 502, 'pinned_transport_error'), ('timeout', 504, 'provider_timeout'),
            ):
                with self.subTest(mode=mode):
                    self.calls.clear()
                    self.mode = mode
                    got, result = self.ask(port, timeout=.4 if mode == 'timeout' else 5)
                    self.assertEqual((got, result['error']), (status, error))
                    self.assertNotIn('text', result)
                    self.assertEqual(len(self.responses()), 1)  # never retried
                    if mode == 'missing_usage':
                        self.assertIsNone(result['receipt']['usage']['output_tokens'])
                        self.assertIsNone(result['receipt']['usage']['cache_read_input_tokens'])
        lane_server.call_llm.assert_not_called()


if __name__ == '__main__':
    unittest.main()
