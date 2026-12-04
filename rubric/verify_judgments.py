"""Behavioral check of the durable numeric release ledger on real Studio input."""
from collections import Counter
import argparse
import hashlib
import json
from pathlib import Path
import re

ap = argparse.ArgumentParser()
ap.add_argument('--receipt', type=Path)
ap.add_argument('--root', type=Path, default=Path.home() / '.local/share/z0live')
args = ap.parse_args()
root = args.root.expanduser()
ledger = root / 'rubric/release-judgments.jsonl'
assert ledger.exists(), 'Step A did not persist release judgments'
data = ledger.read_bytes()
rows = [json.loads(line) for line in data.splitlines()]
entries = re.findall(r'^(\d{4}-\d\d-\d\d \d\d:\d\d:\d\d) (?:released|deployed) ([0-9a-f]{7,40})(?=$|[\s;])', (root / 'deploy.log').read_text(), re.M)
assert Counter((x['timestamp'], x['sha']) for x in rows) == Counter(entries)
assert len({(x['timestamp'], x['sha'], x['occurrence']) for x in rows}) == len(rows)

if args.receipt:
    second = args.receipt.read_text().splitlines()
    assert not any(line.startswith('NOTICE ') for line in second), second
    assert any('new_notices=0' in line for line in second), second
print(f'{len(rows)} keyed release attempts; ledger {len(data)} bytes SHA-256 {hashlib.sha256(data).hexdigest()}')
