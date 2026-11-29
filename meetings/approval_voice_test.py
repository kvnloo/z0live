"""Voice approval intake and private notices, with a fake journal and no LiveKit, ASR or browser."""
import asyncio
import json
import time
import unittest
from collections import Counter

from .turns import APPROVAL_TOPIC, ApprovalConflict, ApprovalNotices, Turns, approve_command

MID = "m" * 32
OWNER = "kevin"


class FakeJournal:
    def __init__(self, request=None):
        self.request = request
        self.approved = []
        self.latest_calls = 0
        self.before_latest = None   # sync hook run in the worker thread
        self.fail_latest = False
        self.approve_error = None

    def latest(self, meeting_id):
        self.latest_calls += 1
        if self.before_latest:
            self.before_latest()
        if self.fail_latest:
            raise OSError("db unavailable")
        return dict(self.request) if self.request else None

    def approve(self, meeting_id, rid, digest, via="web"):
        if self.approve_error:
            raise self.approve_error
        self.approved.append((meeting_id, rid, digest, via))
        return {"id": rid, "status": "approved"}


def request(created, status="pending"):
    return {"id": "r1", "hash": "h1", "status": status, "created_at": created}


class Rig:
    def __init__(self, journal, text="approve", asr_delay=0.0, owner_ident=OWNER):
        self.text, self.asr_delay = text, asr_delay
        self.forwarded, self.noted = [], []
        self.counts = Counter()
        self.now = 1000.0
        self.turns = Turns(self.asr, self.note, self.voice, lambda t: None, self.counts, journal=journal,
                           meeting_id=MID, owner_ident=owner_ident, clock=lambda: self.now)
        self.turns.owner_tracks.add("TR_owner")

    async def asr(self, pcm):
        await asyncio.sleep(self.asr_delay)
        return self.text

    async def note(self, ident, text, start, end):
        self.noted.append((ident, text))

    async def voice(self, ident, sid, pcm):
        self.forwarded.append((ident, sid))

    async def say(self, ident="kevin", owner=True, sid="TR_owner", wall=999.0):
        self.turns.submit(ident, owner, sid, b"x", 0, 1, 0, wall)
        await asyncio.gather(*list(self.turns.pending))


class VoiceApprovalTest(unittest.IsolatedAsyncioTestCase):
    def test_exact_command_only(self):
        for ok in ("approve", "Approve", "approve.", " approve. "):
            self.assertTrue(approve_command(ok), ok)
        for bad in ("approve it", "please approve", "I approve", "approve approve", "approve..", "approved",
                    "disapprove", "approve?", "approve!", "no approve", "", "approve, thanks"):
            self.assertFalse(approve_command(bad), bad)

    async def test_pending_before_speech_is_approved_and_consumed(self):
        j = FakeJournal(request(990.0))
        r = Rig(j)
        await r.say()
        self.assertEqual(j.approved, [(MID, "r1", "h1", "voice")])
        self.assertEqual(r.forwarded, [])
        self.assertEqual(r.counts["approval_voice_approved"], 1)

    async def test_request_created_after_speech_began_is_not_approved(self):
        j = FakeJournal(request(999.5))
        r = Rig(j)
        await r.say(wall=999.0)
        self.assertEqual(j.approved, [])
        self.assertEqual(r.counts["approval_voice_rejected:newer"], 1)
        self.assertEqual(r.forwarded, [])  # still consumed, never reaches z0live

    async def test_stale_non_pending_and_missing_requests(self):
        for req, why in ((request(500.0), "stale"), (request(990.0, "approved"), "none"), (None, "none"),
                         ({"id": "r1", "hash": "h1", "status": "pending", "created_at": "990"}, "none"),
                         ({"id": "r1", "hash": "h1", "status": "pending", "created_at": float("nan")}, "none"),
                         ({"id": 1, "hash": "h1", "status": "pending", "created_at": 990.0}, "none")):
            with self.subTest(req=req):
                j = FakeJournal(req)
                r = Rig(j)
                await r.say()
                self.assertEqual(j.approved, [])
                self.assertEqual(r.counts["approval_voice_rejected:" + why], 1)
                self.assertEqual(r.forwarded, [])

    async def test_missing_wall_start_fails_closed(self):
        j = FakeJournal(request(990.0))
        r = Rig(j)
        await r.say(wall=None)
        self.assertEqual(j.approved, [])
        self.assertEqual(j.latest_calls, 0)

    async def test_guest_or_other_identity_or_wrong_track_cannot_approve(self):
        j = FakeJournal(request(990.0))
        for kw in (dict(ident="guest", owner=False, sid="TR_guest"),
                   dict(ident="kevin", owner=False, sid="TR_owner"),      # no owner role at the pump
                   dict(ident="kevin", owner=True, sid="TR_other"),       # not a validated owner track
                   dict(ident="mallory", owner=True, sid="TR_owner")):    # owner flag but wrong identity
            with self.subTest(**kw):
                r = Rig(j)
                await r.say(**kw)
                self.assertEqual(j.approved, [])
                self.assertEqual(j.latest_calls, 0)

    async def test_guest_approve_is_context_only(self):
        j = FakeJournal(request(990.0))
        r = Rig(j)
        await r.say(ident="guest", owner=False, sid="TR_guest")
        self.assertEqual(r.noted, [("guest", "approve")])
        self.assertEqual(r.forwarded, [])
        self.assertEqual(j.approved, [])

    async def test_non_exact_utterances_are_not_approvals_and_forward_normally(self):
        j = FakeJournal(request(990.0))
        r = Rig(j, text="please approve it")
        await r.say()
        self.assertEqual(j.approved, [])
        self.assertEqual(r.forwarded, [("kevin", "TR_owner")])

    async def test_owner_approve_with_no_journal_forwards_as_before(self):
        r = Rig(None)
        await r.say()
        self.assertEqual(r.forwarded, [("kevin", "TR_owner")])

    async def test_no_owner_identity_configured_fails_closed(self):
        j = FakeJournal(request(990.0))
        r = Rig(j, owner_ident=None)
        await r.say()
        self.assertEqual(j.approved, [])

    async def test_revoked_during_asr(self):
        j = FakeJournal(request(990.0))
        r = Rig(j, asr_delay=0.05)
        task = asyncio.create_task(r.say())
        await asyncio.sleep(0.01)
        r.turns.owner_left("TR_owner")
        await task
        self.assertEqual(j.approved, [])
        self.assertEqual(j.latest_calls, 0)
        self.assertEqual(r.forwarded, [])

    async def test_revoked_during_journal_read(self):
        j = FakeJournal(request(990.0))
        r = Rig(j)
        j.before_latest = lambda: r.turns.owner_tracks.clear()
        await r.say()
        self.assertEqual(j.approved, [])
        self.assertEqual(r.counts["approval_voice_rejected:revoked"], 1)

    async def test_owner_leaves_entirely_revokes(self):
        j = FakeJournal(request(990.0))
        r = Rig(j)
        j.before_latest = lambda: r.turns.owner_left()
        await r.say()
        self.assertEqual(j.approved, [])

    async def test_conflict_and_io_errors_fail_closed_without_retry(self):
        for err in (ApprovalConflict("taken"), OSError("disk")):
            with self.subTest(err=type(err).__name__):
                j = FakeJournal(request(990.0))
                j.approve_error = err
                r = Rig(j)
                await r.say()
                self.assertEqual(j.approved, [])
                self.assertEqual(r.forwarded, [])
        j = FakeJournal(request(990.0))
        j.fail_latest = True
        r = Rig(j)
        await r.say()
        self.assertEqual(j.approved, [])
        self.assertEqual(r.counts["approval_voice_errors"], 1)

    async def test_approval_does_not_wait_for_owner_voice_playback(self):
        j = FakeJournal(request(990.0))
        r = Rig(j)
        release = asyncio.Event()

        async def slow_voice(ident, sid, pcm):
            await release.wait()
        r.turns.owner_voice = slow_voice
        r.text = "tell me a long story"
        r.turns.submit("kevin", True, "TR_owner", b"x", 0, 1, 0, 999.0)
        await asyncio.sleep(0.02)                       # first turn holds the voice lock
        r.text = "approve"
        t0 = time.monotonic()
        r.turns.submit("kevin", True, "TR_owner", b"x", 0, 1, 0, 999.0)
        for _ in range(100):
            if j.approved:
                break
            await asyncio.sleep(0.005)
        self.assertEqual(len(j.approved), 1)
        self.assertLess(time.monotonic() - t0, 0.5)
        release.set()
        await asyncio.gather(*list(r.turns.pending))


class NoticeTest(unittest.IsolatedAsyncioTestCase):
    def setUp(self):
        self.sent = []
        self.counts = Counter()
        self.fail = False

    async def publish(self, data, topic, identities):
        if self.fail:
            raise ConnectionError("down")
        self.sent.append((data, topic, identities))

    def notices(self, journal, owner=OWNER):
        return ApprovalNotices(journal, MID, owner, self.publish, self.counts)

    async def test_directed_to_owner_only_on_topic_with_content_free_payload(self):
        j = FakeJournal(request(990.0))
        n = self.notices(j)
        self.assertTrue(await n.check(True))
        data, topic, ids = self.sent[0]
        self.assertEqual((topic, ids), (APPROVAL_TOPIC, [OWNER]))
        self.assertEqual(json.loads(data), {"type": "approvals", "state": "pending"})
        for secret in (b"r1", b"h1", b"990"):
            self.assertNotIn(secret, data)

    async def test_only_sends_on_change_and_when_owner_present(self):
        j = FakeJournal(request(990.0))
        n = self.notices(j)
        self.assertFalse(await n.check(False))
        self.assertEqual(j.latest_calls, 0)
        self.assertTrue(await n.check(True))
        self.assertFalse(await n.check(True))
        j.request = request(990.0, "approved")
        self.assertTrue(await n.check(True))
        self.assertEqual([json.loads(d)["state"] for d, _, _ in self.sent], ["pending", "receipt"])
        self.assertFalse(await n.check(True))

    async def test_new_request_and_reconnect_renudge(self):
        j = FakeJournal(request(990.0))
        n = self.notices(j)
        await n.check(True)
        j.request = {**request(995.0), "id": "r2", "hash": "h2"}
        self.assertTrue(await n.check(True))
        await n.check(False)
        self.assertTrue(await n.check(True))   # back after absence, unchanged state
        self.assertEqual(len(self.sent), 3)

    async def test_arrival_with_no_request_sends_none(self):
        n = self.notices(FakeJournal(None))
        self.assertTrue(await n.check(True))
        self.assertEqual(json.loads(self.sent[0][0])["state"], "none")

    async def test_no_owner_sends_nothing_never_broadcasts(self):
        for owner in ("", None):
            n = self.notices(FakeJournal(request(990.0)), owner=owner)
            self.assertFalse(await n.check(True))
        self.assertEqual(self.sent, [])

    async def test_failed_publish_retries_and_io_error_fails_closed(self):
        j = FakeJournal(request(990.0))
        n = self.notices(j)
        self.fail = True
        self.assertFalse(await n.check(True))
        self.fail = False
        self.assertTrue(await n.check(True))
        self.assertEqual(len(self.sent), 1)
        j.fail_latest = True
        j.request = request(995.0, "approved")
        self.assertFalse(await n.check(True))
        self.assertEqual(len(self.sent), 1)
        self.assertEqual(self.counts["approval_notice_read_errors"], 1)

    async def test_notices_never_write_the_journal(self):
        j = FakeJournal(request(990.0))
        await self.notices(j).check(True)
        self.assertEqual(j.approved, [])


if __name__ == "__main__":
    unittest.main()
