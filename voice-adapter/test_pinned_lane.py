import json
import threading
import time
import unittest
from contextlib import contextmanager
from http.client import HTTPConnection
from http.server import BaseHTTPRequestHandler
from unittest.mock import patch

from pinned_lane import Binding, Route, Session, anthropic_final, codex_final
from test_lane_server import lane_server, serve

HAIKU = Route('claude-subscription-directsdk-experimental', 'claude-haiku-5-5', 'fictional-a')
TERRA = Route('openai-codex', 'gpt-6.1-terra', 'fictional-b')
TEXT = 'A fictional orchard.'


def post(port, path, body, *, credential=None, timeout=2):
    conn = HTTPConnection('127.0.0.1', port, timeout=timeout)
    try:
        headers = {'Authorization': credential} if credential else {}
        conn.request('POST', path, json.dumps(body), headers)
        with conn.getresponse() as response:
            return response.status, json.load(response)
    finally:
        conn.close()


@contextmanager
def run_lane(bindings):
    with lane_server.make_server(0, bindings=bindings) as server:
        thread = threading.Thread(target=server.serve_forever, kwargs={'poll_interval': .01})
        thread.start()
        try:
            yield server.server_port
        finally:
            server.shutdown()
            thread.join()


class PinnedLaneTest(unittest.TestCase):
    def setUp(self):
        self.calls = []
        self.mode = 'ok'
        self.principals = {'fixture-key-a': 'native-orchard', 'fixture-key-b': 'native-moon'}
        fixture = self

        class Provider(BaseHTTPRequestHandler):
            def do_POST(self):
                credential = self.headers['Authorization']
                principal = fixture.principals[credential]
                body = json.loads(self.rfile.read(int(self.headers['Content-Length'])))
                fixture.calls.append((self.path, credential, body))
                mode = fixture.mode
                if mode == 'timeout' and self.path != '/identity':
                    time.sleep(.2)
                    return
                if self.path == '/identity':
                    result = {'account': 'wrong-login' if mode == 'credential_mismatch' else principal}
                elif mode == 'error':
                    result = {'error': 'fictional credential must not appear in lane output'}
                elif self.path == '/messages':
                    usage = {'input_tokens': 12, 'output_tokens': 5, 'cache_read_input_tokens': 0,
                             'cache_creation_input_tokens': 2}
                    if mode == 'missing_usage':
                        usage['output_tokens'] = None
                    result = {'account': None if mode == 'missing_account' else principal,
                              'native': {'id': 'msg-fixture', 'model': 'other-model' if mode == 'model_fallback' else HAIKU.model,
                                         'stop_reason': 'end_turn', 'content': [{'type': 'text', 'text': TEXT}], 'usage': usage}}
                else:
                    result = {'account': 'different-login' if mode == 'account_fallback' else principal,
                              'native': {'type': 'response.incomplete' if mode == 'incomplete' else 'response.completed',
                                         'response': {'id': 'resp-fixture', 'model': TERRA.model, 'status': 'completed',
                                                      'output': [{'type': 'message', 'role': 'assistant', 'content': [
                                                          {'type': 'output_text', 'text': TEXT if mode != 'empty' else ''}]}],
                                                      'usage': {'input_tokens': 23, 'output_tokens': 7,
                                                                'input_tokens_details': {'cached_tokens': 8}}}}}
                self.send_response(503 if mode == 'error' and self.path != '/identity' else 200)
                self.end_headers()
                self.wfile.write(json.dumps(result).encode())

            def log_message(self, fmt, *args):
                pass

        upstream = serve(Provider)
        self.upstream = upstream.__enter__()
        self.addCleanup(upstream.__exit__, None, None, None)
        legacy = patch.object(lane_server, 'call_llm', side_effect=AssertionError('legacy dispatch'))
        legacy.start()
        self.addCleanup(legacy.stop)

    def bind(self, route, credential, path, decode):
        def prepare(timeout):
            status, info = post(self.upstream, '/identity', {}, credential=credential, timeout=timeout)
            if status != 200:
                raise RuntimeError('fixture identity unavailable')

            def complete(*, timeout, **request):
                status, payload = post(self.upstream, path, request, credential=credential, timeout=timeout)
                if status != 200:
                    raise RuntimeError(payload['error'])
                return decode(payload['native'], payload['account'])

            return Session(route.provider, info['account'], complete)

        return Binding(self.principals[credential], prepare)

    def bindings(self):
        return {HAIKU: self.bind(HAIKU, 'fixture-key-a', '/messages', anthropic_final),
                TERRA: self.bind(TERRA, 'fixture-key-b', '/responses', codex_final)}

    def ask(self, port, route=HAIKU, path='/v1/ask-pinned', **changes):
        return post(port, path, {**route._asdict(), 'user': 'Find the fictional orchard.', **changes})

    def test_unbound_and_legacy_refuse_before_dispatch(self):
        with run_lane({}) as port:
            self.assertEqual(self.ask(port), (503, {'error': 'pinned_transport_unavailable'}))
            self.assertEqual(self.ask(port, path='/v1/ask'), (400, {'error': 'use_pinned_endpoint'}))
        self.assertEqual(self.calls, [])
        lane_server.call_llm.assert_not_called()

    def test_exact_route_mismatch_never_reaches_provider(self):
        with run_lane(self.bindings()) as port:
            for changes in ({'account': TERRA.account}, {'model': 'gpt-6.1'}, {'provider': 'local'}):
                self.assertEqual(self.ask(port, **changes), (403, {'error': 'route_not_pinned'}))
            for changes in ({'account': ''}, {'timeout': float('nan')}, {'base_url': 'not accepted'}):
                self.assertEqual(self.ask(port, **changes), (400, {'error': 'invalid_pinned_request'}))
        self.assertEqual(self.calls, [])

    def test_identity_mismatch_stops_before_inference(self):
        self.mode = 'credential_mismatch'
        with run_lane(self.bindings()) as port:
            self.assertEqual(self.ask(port), (403, {'error': 'credential_mismatch'}))
        self.assertEqual(self.calls, [('/identity', 'fixture-key-a', {})])

    def test_both_native_finals_keep_cache_zero_and_unknown_distinct(self):
        with run_lane(self.bindings()) as port:
            for route, account, request_id, expected in (
                (HAIKU, 'native-orchard', 'msg-fixture', (12, 5, 0, 2, False)),
                (TERRA, 'native-moon', 'resp-fixture', (23, 7, 8, None, True)),
            ):
                status, result = self.ask(port, route)
                self.assertEqual(status, 200)
                self.assertEqual(result['text'], TEXT)
                usage = dict(zip(('input_tokens', 'output_tokens', 'cache_read_input_tokens',
                                  'cache_write_input_tokens', 'input_includes_cache'), expected))
                self.assertEqual(result['receipt'], dict(served_provider=route.provider, served_model=route.model,
                                                         served_account=account, request_id=request_id, usage=usage))
        self.assertEqual([(p, c) for p, c, _ in self.calls], [('/identity', 'fixture-key-a'), ('/messages', 'fixture-key-a'),
                                                             ('/identity', 'fixture-key-b'), ('/responses', 'fixture-key-b')])
        self.assertEqual([body['model'] for _, _, body in self.calls if body], [HAIKU.model, TERRA.model])

    def test_terminal_failures_do_not_fallback_or_publish_text(self):
        with run_lane(self.bindings()) as port:
            for mode, route, status, error in (
                ('model_fallback', HAIKU, 502, 'provider_fallback'), ('account_fallback', TERRA, 502, 'provider_fallback'),
                ('missing_account', HAIKU, 502, 'missing_native_receipt'), ('missing_usage', HAIKU, 502, 'missing_native_receipt'),
                ('incomplete', TERRA, 502, 'unusable_reply'), ('empty', TERRA, 502, 'unusable_reply'),
                ('timeout', TERRA, 504, 'provider_timeout'), ('error', HAIKU, 502, 'pinned_transport_error'),
            ):
                with self.subTest(mode=mode):
                    self.calls.clear()
                    self.mode = mode
                    got, result = self.ask(port, route, timeout=.08 if mode == 'timeout' else 2)
                    self.assertEqual((got, result['error']), (status, error))
                    self.assertNotIn('text', result)
                    self.assertEqual(len(self.calls), 2)  # Identity, one dispatch, no retry or alternative.
                    if mode == 'model_fallback':
                        self.assertEqual(result['receipt']['served_model'], 'other-model')
                    if mode == 'account_fallback':
                        self.assertEqual(result['receipt']['served_account'], 'different-login')
                    if mode == 'missing_usage':
                        self.assertIsNone(result['receipt']['usage']['output_tokens'])
        lane_server.call_llm.assert_not_called()


if __name__ == '__main__':
    unittest.main()
