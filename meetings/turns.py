"""Local final utterances and an authority gate separate from the owner voice leg."""
import asyncio
import re

from .guest_client import GuestHermes, GuestUnavailable


def mode_command(text):
    words = re.sub(r"[^a-z0-9]+", " ", text.lower()).strip()
    words = re.sub(r"^(?:hey )?(?:z0|z zero|zero) ", "", words)
    words = re.sub(r"^(?:switch to|start|enable|back to|return to) ", "", words)
    return {"paired brainstorming mode": "paired", "owner only mode": "owner",
            "turn off paired mode": "owner", "disable paired mode": "owner"}.get(words)


def addressed(text):
    return bool(re.match(r'^(?:hey\s+)?(?:hermes|z0|z[ -]?zero|zero)[\s,:.!?]+\S', text, re.I)
                or re.search(r'\bplease answer me[.!?]*$', text.strip(), re.I))


class Turns:
    def __init__(self, recognize, note, owner_voice, announce, counts):
        self.recognize, self.note, self.owner_voice, self.announce = recognize, note, owner_voice, announce
        self.counts = counts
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

    def submit(self, ident, owner, sid, pcm, start, end, epoch):
        if len(self.pending) >= 16:
            self.counts['local_turn_dropped'] += 1
            return
        task = asyncio.create_task(self.complete(ident, owner, sid, pcm, start, end, epoch))
        self.pending.add(task)
        task.add_done_callback(self.pending.discard)

    async def complete(self, ident, owner, sid, pcm, start, end, epoch):
        async with self.asr:
            try:
                text = await self.recognize(pcm)
                if not text:
                    return
                await self.note(ident, text, start, end)
            except Exception:
                self.counts['local_turn_errors'] += 1
                return
            if owner:
                if sid not in self.owner_tracks:
                    return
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
        if owner:
            async with self.voice:
                await self.owner_voice(ident, sid, pcm)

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
