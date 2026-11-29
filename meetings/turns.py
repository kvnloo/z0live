"""Local final utterances and an authority gate separate from the owner voice leg."""
import asyncio
import json
import math
import re
import time

from .guest_client import GuestHermes, GuestUnavailable

try:
    from .notes.approvals import ApprovalConflict
except ImportError:  # standalone install without the approval journal
    class ApprovalConflict(Exception):
        pass

APPROVAL_TOPIC = "hermes.approvals"
APPROVE_FRESH_S = 120.0


def approve_command(text):
    """Exactly the word 'approve', alone; ASR may add one terminal period. Nothing else counts."""
    return text.strip() in ("approve", "Approve", "approve.", "Approve.")


def mode_command(text):
    words = re.sub(r"[^a-z0-9]+", " ", text.lower()).strip()
    words = re.sub(r"^(?:hey )?(?:z0|z zero|zero) ", "", words)
    words = re.sub(r"^(?:switch to|start|enable|back to|return to) ", "", words)
    return {"paired brainstorming mode": "paired", "owner only mode": "owner",
            "turn off paired mode": "owner", "disable paired mode": "owner"}.get(words)


def addressed(text):
    return bool(re.match(r'^(?:hey\s+)?(?:hermes|z0|z[ -]?zero|zero)[\s,:.!?]+\S', text, re.I)
                or re.search(r'\bplease answer me[.!?]*$', text.strip(), re.I))


# Every word sequence mode_command() accepts, and the words that mark a command even when ASR garbles the rest.
COMMANDS = [f'{hey}{name}{verb}{phrase}'.split()
            for hey in ('', 'hey ') for name in ('', 'z0 ', 'z zero ', 'zero ')
            for verb in ('', 'switch to ', 'start ', 'enable ', 'back to ', 'return to ')
            for phrase in ('paired brainstorming mode', 'owner only mode', 'turn off paired mode',
                           'disable paired mode')]
HOLD_WORDS = {'approve', 'approved', 'approval', 'paired', 'mode'}
EARLY_STEP = 48000  # bytes (0.5 s of 48 kHz s16 mono) between early-release looks at one utterance
EARLY_LOOKS = 3


def early_verdict(text):
    """Judge the transcript of the START of an owner utterance: 'stream' when it can no longer grow into a voice
    command (approve / mode switch), so its audio may go to the voice leg before the utterance ends; 'more' when
    it is too short to tell; 'hold' when it has a command word or still fits the start of a command."""
    words = re.sub(r'[^a-z0-9]+', ' ', text.lower()).split()
    if HOLD_WORDS & set(words):
        return 'hold'
    if len(words) < 3:
        return 'more'
    n = len(words) - 1  # the last word may be cut mid-syllable: only its first letter is trusted
    fits = any(len(seq) > n and seq[:n] == words[:n] and seq[n][:1] == words[n][:1] for seq in COMMANDS)
    return 'hold' if fits else 'stream'


def streamable(text):
    return early_verdict(text) == 'stream'


class Early:
    """An owner utterance that is released to the voice leg while it is still being spoken."""

    def __init__(self):
        self.live = False           # some of its audio has reached the voice leg
        self.end = asyncio.Event()  # the pump has finished the clip
        self.task = None


class Turns:
    def __init__(self, recognize, note, owner_voice, announce, counts, *, journal=None, meeting_id=None,
                 owner_ident=None, clock=time.time, fresh=APPROVE_FRESH_S, owner_stream=None, timing=None):
        self.recognize, self.note, self.owner_voice, self.announce = recognize, note, owner_voice, announce
        # owner_stream(ident, sid, pcm) -> bool queues audio on the voice leg without waiting for it to play.
        # Without it every owner utterance is held to its end (the pre-M5 behaviour).
        self.owner_stream, self.timing = owner_stream, timing or (lambda **kw: None)
        self.counts = counts
        self.journal, self.meeting_id, self.owner_ident = journal, meeting_id, owner_ident
        self.clock, self.fresh = clock, fresh
        self.owner_tracks = set()
        self.mode = 'owner'
        self.epoch = 0
        self.guest: GuestHermes | None = None
        self.guest_task = None
        self.asr = asyncio.Lock()
        self.voice = asyncio.Lock()
        self.pending = set()

    def owner_left(self, sid=None):
        if sid is None:
            self.owner_tracks.clear()
        else:
            self.owner_tracks.discard(sid)
        if not self.owner_tracks:
            self.set_mode('owner')

    def set_mode(self, mode):
        if self.mode != mode:
            self.mode = mode
            self.epoch += 1

    def submit(self, ident, owner, sid, pcm, start, end, epoch, wall_start=None, early=None):
        if len(self.pending) >= 16:
            self.counts['local_turn_dropped'] += 1
            return
        task = asyncio.create_task(self.complete(ident, owner, sid, pcm, start, end, epoch, wall_start, early))
        self.pending.add(task)
        task.add_done_callback(self.pending.discard)

    def early(self, ident, sid, clip):
        """Start deciding, from the audio so far, whether this owner utterance may be streamed. `clip` is the
        pump's growing buffer; the pump sets .end on the returned handle when the clip is complete."""
        if self.owner_stream is None or sid not in self.owner_tracks:
            return None
        e = Early()
        e.task = asyncio.create_task(self.release(e, ident, sid, clip, len(clip)))
        self.pending.add(e.task)
        e.task.add_done_callback(self.pending.discard)
        return e

    async def release(self, e, ident, sid, clip, n):
        t0 = time.monotonic()
        first = n
        for look in range(EARLY_LOOKS):
            while len(clip) < n:  # a later look waits for more speech
                if e.end.is_set() or sid not in self.owner_tracks:
                    return
                await asyncio.sleep(0.02)
            q0 = time.monotonic()
            async with self.asr:
                if e.end.is_set():  # ended while queued for ASR: the final pass decides alone
                    return
                t1 = time.monotonic()
                try:
                    text = await self.recognize(bytes(clip[:n]))
                except Exception:
                    self.counts['local_turn_errors'] += 1
                    return
                t2 = time.monotonic()
            verdict = early_verdict(text) if sid in self.owner_tracks else 'hold'
            self.timing(stage='prefix', early=verdict == 'stream', decided=verdict, attempt=look + 1,
                        prefix_ms=round(n / 96), queue_ms=round((t1 - q0) * 1000), asr_ms=round((t2 - t1) * 1000))
            if verdict != 'more':
                break
            n += EARLY_STEP
        if verdict != 'stream':
            return
        async with self.voice:  # after any earlier owner utterance, in order
            sent = 0
            while sid in self.owner_tracks:
                ended = e.end.is_set()
                chunk = bytes(clip[sent:])
                sent += len(chunk)
                if chunk:
                    if not self.owner_stream(ident, sid, chunk):
                        return
                    if not e.live:
                        e.live = True
                        self.counts['owner_early'] += 1
                        self.timing(stage='release', held_ms=round((time.monotonic() - t0) * 1000) + round(first / 96))
                if ended:
                    return
                await asyncio.sleep(0.02)

    async def complete(self, ident, owner, sid, pcm, start, end, epoch, wall_start=None, early=None):
        approve = False
        t0 = time.monotonic()
        async with self.asr:
            try:
                t1 = time.monotonic()
                text = await self.recognize(pcm)
                if owner:
                    self.timing(stage='final', clip_ms=round(len(pcm) / 96), queue_ms=round((t1 - t0) * 1000),
                                asr_ms=round((time.monotonic() - t1) * 1000))
                if not text:
                    return
                await self.note(ident, text, start, end)
            except Exception:
                self.counts['local_turn_errors'] += 1
                return
            if owner:
                if sid not in self.owner_tracks:
                    return
                if self.journal is not None and approve_command(text):
                    approve = True  # consumed below, outside the ASR lock, never forwarded
                command = mode_command(text)
                if command:
                    if command == 'paired' and not self.guest:
                        self.announce('Paired mode unavailable: no isolated guest host.')
                        return
                    self.set_mode(command)
                    self.announce('Paired brainstorming mode.' if command == 'paired' else 'Owner-only mode.')
                    return
            elif (self.allowed(epoch) and (not self.guest_task or self.guest_task.done())
                  and addressed(text)):
                self.guest_task = asyncio.create_task(self.reply(text, epoch))
        if early is not None and early.task is not None:
            await asyncio.wait({early.task})
            if early.live:  # already heard by the voice leg: never send it twice, never also act on it
                if approve:
                    self.counts['approval_voice_rejected:streamed'] += 1
                return
        if approve:
            await self.approve_voice(ident, sid, wall_start)
            return
        if owner:
            async with self.voice:
                await self.owner_voice(ident, sid, pcm)

    def owner_track(self, ident, sid):
        return bool(ident and ident == self.owner_ident and sid in self.owner_tracks)

    async def approve_voice(self, ident, sid, wall_start):
        """Claim the request that was already pending when the owner started speaking. Fails closed; no retries."""
        def reject(why):
            self.counts['approval_voice_rejected:' + why] += 1
        if not self.owner_track(ident, sid):
            return reject('track')
        if type(wall_start) is not float or not math.isfinite(wall_start):
            return reject('start')
        try:
            req = await asyncio.to_thread(self.journal.latest, self.meeting_id)
        except Exception:
            self.counts['approval_voice_errors'] += 1
            return
        if not self.owner_track(ident, sid):  # revoked while the journal was read
            return reject('revoked')
        try:
            rid, digest, created = req['id'], req['hash'], req['created_at']
            ok = (req['status'] == 'pending' and type(rid) is str and type(digest) is str
                  and type(created) in (int, float) and math.isfinite(created))
        except (TypeError, KeyError):
            ok = False
        if not ok:
            return reject('none')
        if created > wall_start:
            return reject('newer')
        if not 0 <= self.clock() - created <= self.fresh:
            return reject('stale')
        try:
            await asyncio.to_thread(self.journal.approve, self.meeting_id, rid, digest, via='voice')
        except ApprovalConflict:
            return reject('conflict')
        except Exception:
            self.counts['approval_voice_errors'] += 1
            return
        self.counts['approval_voice_approved'] += 1

    def allowed(self, epoch):
        return bool(self.mode == 'paired' and epoch == self.epoch and self.owner_tracks and self.guest)

    async def reply(self, text, epoch):
        guest = self.guest
        if guest is None or not self.allowed(epoch):
            return
        self.counts['guest_requests'] += 1
        try:
            answer = await guest.answer(text)
        except (GuestUnavailable, ValueError):
            self.counts['guest_unavailable'] += 1
            return
        if self.allowed(epoch):
            self.announce('Guest Hermes: ' + answer)
            self.counts['guest_replies'] += 1

    async def close(self):
        self.owner_left()
        jobs = list(self.pending)
        if self.guest_task:
            jobs.append(self.guest_task)
        for job in jobs:
            job.cancel()
        await asyncio.gather(*jobs, return_exceptions=True)
        if self.guest:
            await self.guest.aclose()


class ApprovalNotices:
    """Content-free nudges to the owner's browser. It never writes the journal; the browser fetches state itself.

    publish(data, topic, identities) is the transport. Identities is always exactly [owner]; with no owner it
    does nothing. A nudge goes out when the newest request or its status changes, or when the owner is newly
    observed (first sight, or back after being absent). A failed publish is retried on the next check."""

    def __init__(self, journal, meeting_id, owner, publish, counts):
        self.journal, self.meeting_id, self.owner, self.publish, self.counts = journal, meeting_id, owner, publish, counts
        self.seen = None
        self.present = False

    @staticmethod
    def key(req):
        try:
            return (req['id'], req['hash'], req['status']), ('pending' if req['status'] == 'pending' else 'receipt')
        except (TypeError, KeyError):
            return None, 'none'

    async def check(self, owner_present):
        if not self.owner or not isinstance(self.owner, str):
            return False
        arrived = bool(owner_present) and not self.present
        self.present = bool(owner_present)
        if not owner_present:
            return False
        try:
            req = await asyncio.to_thread(self.journal.latest, self.meeting_id)
        except Exception:
            self.counts['approval_notice_read_errors'] += 1
            self.present = False if arrived else self.present  # retry the arrival nudge once readable
            return False
        key, state = self.key(req)
        if not arrived and key == self.seen:
            return False
        if not self.present:  # owner left while the journal was read
            return False
        data = json.dumps({'type': 'approvals', 'state': state}, separators=(',', ':')).encode()
        try:
            await self.publish(data, APPROVAL_TOPIC, [self.owner])
        except Exception:
            self.counts['approval_notice_failed'] += 1
            self.present = False if arrived else self.present
            return False
        self.seen = key
        self.counts['approval_notices'] += 1
        return True
