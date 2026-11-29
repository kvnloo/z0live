import tempfile
import unittest
from concurrent.futures import ThreadPoolExecutor
from pathlib import Path

from meetings.notes.store import NotesStore


class Dest:
    board, assignee, calendar_id = 'meeting-test', 'owner', 'fixture-calendar'

    def __init__(self):
        self.calls = []

    def card(self, card, key):
        self.calls.append(('card', card, key))
        return f't_{len(self.calls)}'

    def event(self, event, key):
        self.calls.append(('event', event, key))
        return key


class ApprovalTest(unittest.TestCase):
    event = {'summary': 'Review', 'start': '2090-01-01T12:00:00Z', 'end': '2090-01-01T12:30:00Z'}

    def setUp(self):
        from meetings.notes.approvals import Journal
        temp = tempfile.TemporaryDirectory()
        self.addCleanup(temp.cleanup)
        self.store = NotesStore(Path(temp.name) / 'notes')
        self.mid = self.store.create()
        self.add('owner', "I will review the report")
        self.add('guest-one', 'Action (owner): Claim from the guest')
        self.add('owner', 'Action (owner): Send the agenda')
        self.dest = Dest()
        self.j = Journal(self.store)

    def add(self, who, text):
        self.store.append(self.mid, speaker=who, text=text, start_ms=0, end_ms=1)

    def proposal(self, **changes):
        return self.j.propose(self.mid, 'owner', self.event | changes, self.dest)

    def test_writes_only_after_exact_approval_once_and_logs_readbacks(self):
        from meetings.notes.approvals import ApprovalConflict
        req = self.proposal()
        self.assertEqual(len(req['payload']['cards']), 2)
        self.assertIsNone(self.j.execute(self.mid, self.dest))
        with self.assertRaises(ApprovalConflict):
            self.j.approve(self.mid, req['id'], '0' * 64, via='tap')
        self.j.approve(self.mid, req['id'], req['hash'], via='tap')
        with ThreadPoolExecutor(2) as pool:
            list(pool.map(lambda _: self.j.execute(self.mid, self.dest), range(2)))
        receipt = self.store.record(self.mid)['approvals'][0]
        self.assertEqual(receipt['status'], 'done')
        self.assertEqual(receipt['receipt']['cards'], ['t_1', 't_2'])
        self.assertEqual(receipt['receipt']['event'], self.dest.calls[2][2])
        self.assertEqual(len(self.dest.calls), 3)

    def test_replaced_or_changed_proposals_cannot_write(self):
        from meetings.notes.approvals import ApprovalConflict
        old = self.proposal()
        new = self.proposal(summary='Different title')
        self.assertNotEqual(new['hash'], old['hash'])
        with self.assertRaises(ApprovalConflict):
            self.j.approve(self.mid, old['id'], old['hash'], via='voice')
        self.add('owner', 'I will review a new item')
        with self.assertRaises(ApprovalConflict):
            self.j.approve(self.mid, new['id'], new['hash'], via='tap')
        self.assertEqual(self.dest.calls, [])

    def test_partial_receipt_is_not_retried(self):
        req = self.proposal()
        self.j.approve(self.mid, req['id'], req['hash'], via='tap')
        def failed(*args):
            raise TimeoutError()
        self.dest.event = failed
        self.j.execute(self.mid, self.dest)
        receipt = self.j.latest(self.mid)
        self.assertEqual(receipt['status'], 'partial')
        self.assertEqual(receipt['receipt'], {'cards': ['t_1', 't_2'], 'event': None})
        self.assertIsNone(self.j.execute(self.mid, self.dest))
