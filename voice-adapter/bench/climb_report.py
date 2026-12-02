#!/usr/bin/env python3
"""Ledger table for the Liquid hill climb: one row per round from climb-ledger.tsv + the e2e_stages JSON receipts.

usage: climb_report.py LEDGER.tsv   (columns: label, rev, stack+flags, load before, load after, ncpu, receipt json)
Correctness is graded separately (answers TSV next to each receipt); this prints the latency columns and load/CPU.
"""
import json
import sys
from pathlib import Path


def main(path):
    print('label\tn\tp50\tp95\ttts_first_p50\tstt_p50\tfirst_token_p50\tmic_late\tload0/cpu\tload1/cpu\tstack')
    for line in Path(path).read_text().splitlines():
        label, _rev, stack, l0, l1, ncpu, receipt = line.split('\t')
        s = json.loads(Path(receipt).read_text())['summary']
        fa = s['first_audio']
        per = lambda x: f'{float(x) / int(ncpu):.2f}'
        print('\t'.join(str(v) for v in (
            label, fa['n'], fa['p50_ms'], fa['p95_ms'], s['tts_first']['p50_ms'], s['stt']['p50_ms'],
            s['first_token']['p50_ms'], s['mic_late_over_60ms'], per(l0), per(l1), stack)))


if __name__ == '__main__':
    main(sys.argv[1])
