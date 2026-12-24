import json
import unittest
from unittest.mock import patch

from xai_secret import MintError, mint_secret


class MintTest(unittest.TestCase):
    @patch('xai_secret.http.client.HTTPSConnection')
    def test_missing_key_does_not_make_a_request(self, connection):
        with patch.dict('os.environ', {'XAI_API_KEY': ''}):
            with self.assertRaisesRegex(MintError, 'API key missing'):
                mint_secret()
        connection.assert_not_called()

    @patch('xai_secret.http.client.HTTPSConnection')
    def test_uses_api_key_and_returns_only_short_lived_secret(self, connection):
        conn = connection.return_value
        conn.getresponse.return_value.status = 201
        conn.getresponse.return_value.read.return_value = b'{"value":"ephemeral"}'
        with patch.dict('os.environ', {'XAI_API_KEY': 'fixture-key', 'XAI_SECRET_SECONDS': '600'}):
            self.assertEqual(mint_secret(), 'ephemeral')
        connection.assert_called_once_with('api.x.ai', timeout=15)
        method, path, body, headers = conn.request.call_args.args
        self.assertEqual((method, path), ('POST', '/v1/realtime/client_secrets'))
        self.assertEqual(json.loads(body), {'expires_after': {'seconds': 600}})
        self.assertEqual(headers['Authorization'], 'Bearer fixture-key')
        conn.close.assert_called_once()

    @patch('xai_secret.http.client.HTTPSConnection')
    def test_403_preserves_signature_without_reading_vendor_body(self, connection):
        conn = connection.return_value
        response = conn.getresponse.return_value
        response.status = 403
        with patch.dict('os.environ', {'XAI_API_KEY': 'fixture-key'}):
            with self.assertRaisesRegex(MintError, '^xAI client_secrets HTTP 403$'):
                mint_secret()
        response.read.assert_not_called()
        conn.close.assert_called_once()
