#!/usr/bin/env python3
"""Measure Step A releases and persist numeric evidence. Never deploy, roll back, or send.

Notice stdout is emitted once per release key, after committing its pending notice.
A pending notice remains in the ledger for a future approved delivery route.
"""
import argparse
from collections import Counter
from concurrent.futures import ThreadPoolExecutor
from datetime import datetime
import fcntl
import hashlib
import json
import math
import os
from pathlib import Path
import re
import subprocess
import sys
import tempfile
import time
from zoneinfo import ZoneInfo

STUDIO = ZoneInfo('America/Chicago')
DAY = 86400
SHA = re.compile(r'[0-9a-f]{7,40}')
RELEASE = re.compile(r'^(\d{4}-\d\d-\d\d \d\d:\d\d:\d\d) (?:released|deployed) ([0-9a-f]{7,40})(?=$|[\s;])')
STARTUP = {'call_start_signaling_p90_s': (0.5, 0.5), 'call_start_unmute_p90_s': (2.0, 1.0)}
TURN_GATES = ('ttfw_p50_s', 'status_lines_per_min', 'hermes_cache_hit_pct')
PRIMARY = set('deleg_first_answer_p50_s ttfw_p90_s turns_no_audible_reply_pct deleg_unanswered_pct lane_skip_pct cards_stale_pct unproven_claims_per_10_claims repeats_per_100_turns reaction_flags_per_100_turns'.split())


def epoch(value):
    if type(value) in (float, int) and math.isfinite(value):
        return value
    if isinstance(value, str):
        try:
            dt = datetime.fromisoformat(value)
            return (dt if dt.tzinfo else dt.replace(tzinfo=STUDIO)).timestamp()
        except ValueError:
            pass
    return None


def rows(path, optional=True):
    try:
        body = path.read_text()
    except FileNotFoundError:
        if optional:
            return []
        raise
    try:
        return [json.loads(line) for line in body.splitlines() if line.strip()]
    except ValueError as e:
        raise ValueError(f'invalid JSONL: {path.name}') from e


def key(row):
    return row['timestamp'], row['sha'], row['occurrence']


def releases(path):
    counts = Counter()
    result = []
    for line in path.read_text().splitlines():
        if m := RELEASE.match(line):
            stamp, sha = m.groups()
            counts[stamp, sha] += 1
            result.append({'timestamp': stamp, 'sha': sha, 'occurrence': counts[stamp, sha], 'start_wall': epoch(stamp)})
    return sorted(result, key=lambda r: r['start_wall'])  # stable: file order breaks same-second ties


def same_sha(a, b):
    return isinstance(b, str) and SHA.fullmatch(b) and (a.startswith(b) or b.startswith(a))


def ownership(release, all_releases, events):
    # Use the actual deploy-log timestamp (deploy_at when supplied), to the log's second.
    # A shared SHA/time cannot establish ownership of a particular occurrence.
    candidates = []
    for event in events:
        stamp = epoch(event.get('deploy_at', event.get('at')))
        if event.get('event') != 'deployed' or stamp is None or not same_sha(release['sha'], event.get('sha')):
            continue
        if int(stamp) != release['start_wall']:
            continue
        occurrence = event.get('occurrence')
        matching = [r for r in all_releases if r['start_wall'] == int(stamp)
                    and same_sha(r['sha'], event['sha']) and (occurrence is None or occurrence == r['occurrence'])]
        if len(matching) == 1 and key(matching[0]) == key(release):
            candidates.append(event)
    return candidates[0] if len(candidates) == 1 else None


def window(release, following, watch, now):
    start = release['start_wall']
    candidates = [(start + 3 * DAY, '72h_cap')]
    if following is not None:
        candidates.append((following, 'next_release'))
    # Only the watcher's successful rollback event closes a window, never its verdict or a failure.
    for event in watch:
        if event.get('event') == 'rolled_back' and event.get('exit') == 0 and same_sha(release['sha'], event.get('release')):
            at = epoch(event.get('at'))
            if at is not None and start < at and (following is None or at < following):
                candidates.append((at, 'watcher_rollback'))
    end, reason = min(candidates)
    return (end, reason) if end <= now else (None, 'open')


def score(root, start, end, rev=None):
    # Calendar bounds only prune unrelated files. The padded, authoritative bounds are start-wall epochs.
    date = lambda stamp: datetime.fromtimestamp(stamp, STUDIO).date().isoformat()
    cmd = [sys.executable, '-I', str(Path(__file__).resolve().with_name('call_rubric.py')), '--json', '--per-call',
           '--root', str(root / 'voice-traces'), '--since', date(start - DAY), '--until', date(end + DAY),
           '--from-wall', str(start), '--before-wall', str(end), '--min-user-turns', '3']
    if rev is not None:
        cmd += ['--rev', rev]
    agg = json.loads(subprocess.check_output(cmd, timeout=30))['aggregate']
    # Store only numeric aggregates, never per-call data. Cache is valid only if provided by the scoped rubric.
    return {k: v for k, v in agg.items() if v is None or (type(v) in (int, float) and math.isfinite(v))}


def judge(before, after, owner):
    gates = {}

    def compare(metric, *, maximum=None, margin=None, direction='lower', eligible=True, label=None, require_base=False):
        b, a = before.get(metric), after.get(metric)
        status = 'unmeasured'
        if eligible and a is not None and (b is not None or not require_base):
            delta = None if b is None else round(a - b if direction == 'lower' else b - a, 9)
            fail = ((maximum is not None and a > maximum) or
                    (margin is not None and delta is not None and delta > margin))
            status = 'fail' if fail else 'pass'
            if label == 'primary' and not fail and delta >= -margin:
                status = 'no_gain'
        gates[metric] = {'before': b, 'after': a, 'target_max': maximum, 'noise_margin': margin,
                         'better': direction, 'status': status}
        if label:
            gates[metric]['gate'] = label

    for metric, (limit, margin) in STARTUP.items():
        compare(metric, maximum=limit, margin=margin)
    enough_calls = after.get('calls', 0) >= 2
    compare('ttfw_p50_s', maximum=1.0, eligible=enough_calls)
    compare('status_lines_per_min', margin=0, eligible=enough_calls, require_base=True)
    compare('hermes_cache_hit_pct', margin=0, direction='higher', eligible=enough_calls, require_base=True)
    if owner is not None:
        metric = owner.get('metric')
        margin = owner.get('noise_band')
        if metric in PRIMARY and type(margin) in (int, float) and math.isfinite(margin) and margin >= 0:
            # All registered primary metrics in the program are lower-is-better.
            compare(metric, margin=margin, eligible=enough_calls, label='primary', require_base=True)
        else:
            gates['registered_primary'] = {'status': 'unmeasured'}
    statuses = {g['status'] for g in gates.values()}
    verdict = ('regression' if 'fail' in statuses else 'no_gain' if 'no_gain' in statuses else
               'unmeasured' if statuses == {'unmeasured'} else 'partial' if 'unmeasured' in statuses else 'pass')
    return gates, verdict


def notice(row):
    parts = []
    for metric, g in row['gates'].items():
        if g['status'] != 'fail':
            continue
        limits = []
        if g['target_max'] is not None:
            limits.append(f"target ≤{g['target_max']}")
        if g['noise_margin'] is not None:
            limits.append(f"noise margin {g['noise_margin']}")
        parts.append(f"{metric} {g['before'] if g['before'] is not None else 'unmeasured'} → {g['after']} ({', '.join(limits)})")
    return f"NOTICE {row['sha']} {row['timestamp']} #{row['occurrence']} {row['ownership']} regression: " + '; '.join(parts)


def reconcile(root, ledger):
    old = rows(ledger)
    previous = {key(row): row for row in old}
    if len(previous) != len(old):
        raise ValueError('duplicate release keys in release-judgments.jsonl')
    history = releases(root / 'deploy.log')
    watch = rows(root / 'latency/watch.jsonl')
    deploys = rows(root / 'rubric/deploys.jsonl')
    now = time.time()

    def build(item):
        i, release = item
        prior = previous.get(key(release), {})
        following = history[i + 1]['start_wall'] if i + 1 < len(history) else None
        start = release['start_wall']
        end, reason = window(release, following, watch, now)
        owner = ownership(release, history, deploys)
        owner_kind = 'external' if owner is None else 'intel'
        if prior and end is not None and (prior['end_wall'], prior['end_reason']) == (end, reason):
            # Final evidence survives release/trace pruning; ownership can still be established later.
            rev, before, after = prior['adapter_rev'], prior['before'], prior['after']
            attribution = prior['attribution']
        else:
            adapter = root / 'releases' / release['sha'] / 'voice-adapter/mobile_live.py'
            try:
                rev = hashlib.sha1(adapter.read_bytes()).hexdigest()[:12]
            except FileNotFoundError:
                rev = None
            before = prior['before'] if prior else score(root, start - 7 * DAY, start)
            cutoff = now if end is None else end
            if cutoff <= start:
                attribution, after = 'empty_window', {}
            elif rev is None:
                attribution, after = 'adapter_revision_unavailable', {}
            else:
                attribution, after = 'release_window_and_rev', score(root, start, cutoff, rev)
        gates, verdict = judge(before, after, owner)
        row = {**release, 'baseline_from_wall': start - 7 * DAY, 'end_wall': end, 'end_reason': reason,
               'adapter_rev': rev, 'attribution': attribution, 'ownership': owner_kind,
               'before': before, 'after': after, 'gates': gates, 'verdict': verdict,
               'notice_status': prior.get('notice_status', 'not_required')}
        if 'notice_line' in prior:
            row['notice_line'] = prior['notice_line']
        if verdict == 'regression' and row['notice_status'] == 'not_required':
            row['notice_status'] = 'notice_pending'
            row['notice_line'] = notice(row)
        return row, prior

    # Bound parallelism on the first historical sweep; preserve log order in the ledger and stdout.
    with ThreadPoolExecutor(max_workers=4) as pool:
        evaluated = list(pool.map(build, enumerate(history)))
    new_notices = []
    updated = 0
    for row, prior in evaluated:
        if row['notice_status'] == 'notice_pending' and prior.get('notice_status', 'not_required') == 'not_required':
            new_notices.append(row['notice_line'])
        if row != prior:
            updated += 1
            previous[key(row)] = row
    if updated:
        # One complete replacement under the directory lock. A failed scoring run leaves the old bytes intact.
        with tempfile.NamedTemporaryFile(mode='w', dir=ledger.parent, prefix='.release-judgments.', delete=False) as out:
            try:
                for row in previous.values():
                    out.write(json.dumps(row, sort_keys=True, allow_nan=False) + '\n')
                out.flush()
                os.fsync(out.fileno())
                os.replace(out.name, ledger)
            finally:
                Path(out.name).unlink(missing_ok=True)
    for line in new_notices:
        print(line)
    print(f'Step A: releases={len(history)} updated={updated} new_notices={len(new_notices)}')


def main():
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument('--root', type=Path, default=Path.home() / '.local/share/z0live')
    root = parser.parse_args().root.expanduser()
    ledger = root / 'rubric/release-judgments.jsonl'
    try:
        fd = os.open(ledger.parent, os.O_RDONLY | os.O_DIRECTORY)
        try:
            fcntl.flock(fd, fcntl.LOCK_EX | fcntl.LOCK_NB)
            reconcile(root, ledger)
        finally:
            os.close(fd)
    except (OSError, ValueError, KeyError, subprocess.SubprocessError) as e:
        print(f'Step A failed: {type(e).__name__}: {e}', file=sys.stderr)
        return 1
    return 0


if __name__ == '__main__':
    sys.exit(main())
