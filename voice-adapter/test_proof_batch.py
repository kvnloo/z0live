"""Proof checks overlap without changing ledger receipt order or verdicts."""
import asyncio
from collections import Counter
from types import SimpleNamespace
import unittest
from unittest.mock import patch

import mobile_live as live


class ProofBatchTests(unittest.IsolatedAsyncioTestCase):
    async def test_bounded_checks_keep_receipts_in_answer_order(self):
        receipts = []
        state = SimpleNamespace(
            item_of={'d': 'fixture'}, ledger_item=lambda _: None, profile='test', counts=Counter(),
            trace=lambda *args, **kwargs: None,
            ledger_do=lambda fn, item, source, kind, ref, detail: receipts.append((ref, detail)),
        )
        active = peak = 0
        completions = []

        async def verify(fn, kind, ref, profile):
            nonlocal active, peak
            self.assertIs(fn, live.proof_exists)
            self.assertEqual((kind, profile), ('file', 'test'))
            active += 1
            peak = max(peak, active)
            if ref == 'a':
                await asyncio.sleep(0)
            await asyncio.sleep(0)
            active -= 1
            completions.append(ref)
            return ref != 'b'

        answer = 'Answer.\n' + '\n'.join(f'PROOF: file {r} detail-{r}' for r in 'abcde')
        with patch.object(live.asyncio, 'to_thread', verify):
            self.assertEqual(await live.Call.ledger_answer(state, 'd', answer), 'Answer.')
        self.assertEqual(peak, 3)
        self.assertNotEqual(completions, list('abcde'))
        self.assertEqual(receipts, [(r, f'detail-{r}') for r in 'acde'])
        self.assertEqual(state.counts['ledger_proof_rejected'], 1)
