"""Exercise the sibling rubric and judge CLI on disposable release/trace data."""
from datetime import datetime
import hashlib
import json
from pathlib import Path
import subprocess
import sys
import tempfile
import time
from zoneinfo import ZoneInfo

source = Path(__file__).resolve().parent
zone = ZoneInfo('America/Chicago')
base = int(time.time()) - 3600
stamp = lambda n: datetime.fromtimestamp(base + n, zone).isoformat(sep=' ')
with tempfile.TemporaryDirectory() as tmp:
    root = Path(tmp)
    rubric = root / 'rubric'
    rubric.mkdir()
    (rubric / 'profile').write_text('fixture-profile\n')

    adapter = root / 'releases/aaaaaaa/voice-adapter/mobile_live.py'
    adapter.parent.mkdir(parents=True)
    adapter.write_bytes(b'adapter')
    rev = hashlib.sha1(adapter.read_bytes()).hexdigest()[:12]
    deploy_log = root / 'deploy.log'
    deploy_log.write_text('\n'.join([f'{stamp(-20)[:19]} waiting for no open call',
                                     f'{stamp(0)[:19]} released aaaaaaa', f'{stamp(0)[:19]} deployed aaaaaaa',
                                     f'{stamp(200)[:19]} released aaaaaaa']) + '\n')
    (rubric / 'deploys.jsonl').write_text(json.dumps({'at': stamp(0), 'event': 'deployed', 'sha': 'aaaaaaa'}) + '\n')
    watch = root / 'latency/watch.jsonl'
    watch.parent.mkdir()
    watch.write_text('\n'.join(json.dumps({'event': event, 'exit': code, 'release': 'aaaaaaa', 'at': stamp(at)})
                               for event, code, at in [('verdict', 0, 20), ('rollback_failed', 1, 30), ('rolled_back', 0, 100)]) + '\n')

    def call(offset, signaling, adapter_rev=rev):
        day = root / 'voice-traces' / stamp(offset)[:10]
        day.mkdir(parents=True, exist_ok=True)
        events = [{'ev': 'call.created', 'profile': 'fixture-profile', 'rev': adapter_rev, 't': 0},
                  {'ev': 'call.start', 'wall': base + offset, 't': 1},
                  {'ev': 'signaling.request', 't': 1 + signaling}]
        (day / f'{offset}.jsonl').write_text('\n'.join(map(json.dumps, events)) + '\n')

    ledger = rubric / 'release-judgments.jsonl'

    entry = rubric / 'judge_releases.py'
    entry.symlink_to(source / entry.name)

    def run():
        out = subprocess.check_output([sys.executable, '-I', str(entry), '--root', tmp], text=True)
        return out, [json.loads(line) for line in ledger.read_text().splitlines()]

    for offset, signaling in [(-1, .01), (50, .1), (100, 9), (199, 9), (200, .1)]:
        call(offset, signaling)
    call(70, 9, 'not-the-release-rev')
    out, (first, second, third) = run()
    assert 'new_notices=0' in out
    assert [r['occurrence'] for r in (first, second, third)] == [1, 2, 1]
    assert [r['ownership'] for r in (first, second, third)] == ['external'] * 3
    assert first['attribution'] == 'empty_window'
    assert (second['end_wall'], second['end_reason']) == (base + 100, 'watcher_rollback')
    assert second['after']['call_start_signaling_p90_s'] == .1
    assert second['after']['call_start_signaling_samples'] == 1
    assert third['after']['call_start_signaling_p90_s'] == .1
    assert third['end_reason'] == 'open'
    call(220, 9)
    out, (_, _, third) = run()
    assert out.count('NOTICE ') == 1 and third['notice_status'] == 'notice_pending'
    snapshot = ledger.read_bytes()
    out, _ = run()
    assert 'new_notices=0' in out and ledger.read_bytes() == snapshot
    (rubric / 'deploys.jsonl').write_text(json.dumps({'deploy_at': stamp(200), 'event': 'deployed', 'sha': 'aaaaaaa',
                                                    'metric': 'ttfw_p90_s', 'noise_band': .1}) + '\n')
    out, (_, _, third) = run()
    assert 'new_notices=0' in out and third['ownership'] == 'intel' and third['notice_status'] == 'notice_pending'
    assert third['gates']['ttfw_p90_s']['status'] == 'unmeasured'
print('PASS: release judge fixture')
