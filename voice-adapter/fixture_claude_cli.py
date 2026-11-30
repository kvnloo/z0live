"""Fictional stand-in for the `claude` CLI, used only by test_claude_pinned.py.

It reads stream-json frames on stdin, sends ONE Messages request to $ANTHROPIC_BASE_URL with the
fictional token in $FIXTURE_CLAUDE_TOKEN, and prints a stream-json result. FIXTURE_CLI_MODE makes it
misbehave the way a real CLI could: retry after a refusal, or send a second (side) request.
"""
import json
import os
import sys
from http.client import HTTPConnection
from urllib.parse import urlsplit


def post(base, body):
    url = urlsplit(base)
    conn = HTTPConnection(url.hostname, url.port, timeout=5)
    try:
        conn.request('POST', url.path.rstrip('/') + '/v1/messages', json.dumps(body),
                     {'Authorization': 'Bearer ' + os.environ['FIXTURE_CLAUDE_TOKEN'],
                      'Content-Type': 'application/json'})
        with conn.getresponse() as response:
            return response.status, response.read()
    finally:
        conn.close()


def main():
    args = sys.argv[1:]
    model = args[args.index('--model') + 1]
    frames = [json.loads(line) for line in sys.stdin if line.strip()]
    text = frames[-1]['message']['content']
    text = text if isinstance(text, str) else ''.join(b.get('text', '') for b in text)
    body = {'model': model, 'max_tokens': int(os.environ.get('CLAUDE_CODE_MAX_OUTPUT_TOKENS', '64')), 'stream': True,
            'messages': [{'role': 'user', 'content': [{'type': 'text', 'text': text}]}]}
    mode = os.environ.get('FIXTURE_CLI_MODE', '')
    if mode == 'trailing_system':  # what the real CLI 2.1.328 sends
        body['messages'].append({'role': 'system', 'content': [{'type': 'text', 'text': 'cli reminder'}]})
    if mode == 'assistant_turn':
        body['messages'][:0] = [{'role': 'user', 'content': 'earlier'}, {'role': 'assistant', 'content': 'x'}]
    if mode == 'side_request_first':
        post(os.environ['ANTHROPIC_BASE_URL'], dict(body, messages=[{'role': 'user', 'content': 'quota'}]))
    status, _ = post(os.environ['ANTHROPIC_BASE_URL'], body)
    if mode == 'retry' or status != 200:
        status, _ = post(os.environ['ANTHROPIC_BASE_URL'], body)
    print(json.dumps({'type': 'result', 'subtype': 'success' if status == 200 else 'error', 'is_error': status != 200}))
    return 0 if status == 200 else 1


if __name__ == '__main__':
    sys.exit(main())
