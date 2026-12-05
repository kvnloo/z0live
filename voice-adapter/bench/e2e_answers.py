"""Per-turn heard request and spoken reply from z0live call traces, for grading answer quality across A/B arms.

usage: e2e_answers.py TRACE_DIR  -> TSV: trace, user transcript, assistant transcript
"""
import json
import sys
from pathlib import Path


def turns(path):
    user, out = None, []
    for line in Path(path).read_text(encoding='utf-8').splitlines():
        try:
            r = json.loads(line)
        except ValueError:
            continue
        if r.get('ev') != 'rx':
            continue
        ev = r.get('event') or {}
        if r.get('type') == 'input_transcript.added' and (ev.get('item') or {}).get('text'):
            user = ev['item']['text']  # cascade: the ASR final
        turn = ev.get('turn') or {}
        if r.get('type') == 'turn.done' and turn.get('role') == 'user' and turn.get('transcript'):
            user = turn['transcript']  # gpt-live: its own transcript of the caller
        if r.get('type') == 'turn.done' and turn.get('role') == 'assistant':
            out.append((user or '', turn.get('transcript') or ''))
            user = None
    return out


def main(root):
    for p in sorted(Path(root).rglob('*.jsonl')):
        for u, a in turns(p):
            print('\t'.join((p.name, ' '.join(u.split()), ' '.join(a.split()))))


if __name__ == '__main__':
    main(sys.argv[1])
