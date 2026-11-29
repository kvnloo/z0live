"""Persist one immutable, owner-approved follow-up batch per meeting."""
from datetime import datetime
from hashlib import sha256
import json
import re
import time
from uuid import uuid4

from .extract import extract
from .store import _text

TTL = 120


class ApprovalConflict(Exception):
    pass


def canonical(value):
    return json.dumps(value, sort_keys=True, separators=(',', ':'), ensure_ascii=False)


def digest(value):
    return sha256(canonical(value).encode()).hexdigest()


def cards(db, mid, owner):
    # Guest speech naming the owner cannot become an owner-authored commitment.
    segments = [dict(row) for row in db.execute('''SELECT id, speaker, text FROM segments
        WHERE meeting_id = ? AND speaker = ? ORDER BY start_ms, id''', (mid, owner))]
    actions = extract(segments)['action_items']
    result = []
    for a in actions:
        if not a['owner'] or a['owner'].casefold() != owner.casefold():
            continue
        title = ' '.join(a['text'].split())
        source = ', '.join(f'#{x}' for x in a['source_ids'])
        result.append({'title': title[:140], 'body': f"{a['text']}\n\nMeeting {mid} · Notes {source}"})
    return result


def event_fields(event):
    if not isinstance(event, dict) or set(event) != {'summary', 'start', 'end'}:
        raise ValueError('Provide an event title, start and end.')
    summary = _text(event['summary'], 140).strip()
    times = [_text(event[name], 40) for name in ('start', 'end')]
    for when in times:
        if not re.fullmatch(r'\d{4}-\d\d-\d\dT\d\d:\d\d:\d\d(?:Z|[+-]\d\d:\d\d)', when):
            raise ValueError('Use dates with an explicit timezone.')
    start, end = (datetime.fromisoformat(t.replace('Z', '+00:00')) for t in times)
    if end <= start:
        raise ValueError('The event must end after it starts.')
    return dict(summary=summary, start=times[0], end=times[1])


def history(db, mid):
    if not db.execute("SELECT 1 FROM sqlite_master WHERE type='table' AND name='approvals'").fetchone():
        return []
    return [json.loads(row[0]) for row in db.execute(
        'SELECT record FROM approvals WHERE mid = ? ORDER BY rowid DESC', (mid,))]


def _update(db, req):
    db.execute('UPDATE approvals SET record = ? WHERE id = ?', (canonical(req), req['id']))


class Journal:
    def __init__(self, store):
        self.store = store

    def latest(self, mid):
        with self.store._db() as db:
            rows = history(db, mid)
        if not rows:
            return None
        req = rows[0]
        if req['status'] == 'pending' and not 0 <= time.time() - req['created_at'] <= TTL:
            req['status'] = 'expired'
        return req

    def propose(self, mid, owner, event, dest):
        event = event_fields(event)
        with self.store._db(write=True) as db:
            self.store._meeting(db, mid)
            db.execute('''CREATE TABLE IF NOT EXISTS approvals (
                id TEXT PRIMARY KEY, mid TEXT NOT NULL REFERENCES meetings(id), record TEXT NOT NULL)''')
            rows = history(db, mid)
            if rows and rows[0]['status'] not in ('pending', 'superseded'):
                raise ApprovalConflict('This meeting already has a confirmed batch.')
            batch = cards(db, mid, owner)
            if not 1 <= len(batch) <= 12 or any(len(card['body']) > 9500 for card in batch):
                raise ValueError('A batch needs 1–12 owner-authored action items that fit on cards.')
            payload = dict(cards=batch, event=event, board=dest.board, assignee=dest.assignee,
                           calendar_id=dest.calendar_id)
            if rows and rows[0]['status'] == 'pending':
                rows[0]['status'] = 'superseded'
                _update(db, rows[0])
            req = dict(id=uuid4().hex, hash=digest(payload), status='pending', created_at=time.time(),
                       owner=owner, payload=payload, receipt=None)
            db.execute('INSERT INTO approvals VALUES (?, ?, ?)', (req['id'], mid, canonical(req)))
            return req

    def approve(self, mid, rid, hash_, *, via):
        if via not in ('tap', 'voice'):
            raise ValueError('invalid approval source')
        with self.store._db(write=True) as db:
            rows = history(db, mid)
            req = rows[0] if rows else None
            if (not req or req['status'] != 'pending' or rid != req['id'] or hash_ != req['hash']
                    or digest(req['payload']) != hash_ or not 0 <= time.time() - req['created_at'] <= TTL
                    or cards(db, mid, req['owner']) != req['payload']['cards']):
                raise ApprovalConflict('This request changed or expired. Review a new preview.')
            req.update(status='approved', approved_at=time.time(), via=via)
            _update(db, req)
            return req

    def execute(self, mid, dest):
        # Claim before any provider call. A crash with an ambiguous effect is never replayed.
        with self.store._db(write=True) as db:
            rows = history(db, mid)
            if not rows or rows[0]['status'] != 'approved':
                return None
            req = rows[0]
            payload = req['payload']
            req['receipt'] = {'cards': [], 'event': None}
            if (not 0 <= time.time() - req['approved_at'] <= TTL
                    or digest(payload) != req['hash']
                    or (dest.board, dest.assignee, dest.calendar_id) !=
                    (payload['board'], payload['assignee'], payload['calendar_id'])):
                req['status'] = 'failed'
                _update(db, req)
                return req
            req['status'] = 'processing'
            _update(db, req)

        def save():
            with self.store._db(write=True) as db:
                _update(db, req)

        receipt = req['receipt']
        try:
            for index, card in enumerate(payload['cards']):
                receipt['cards'].append(dest.card(card, digest([req['id'], index])))
                save()
            receipt['event'] = dest.event(payload['event'], digest([req['id'], 'event']))
            req['status'] = 'done'
        except Exception:
            req['status'] = 'partial' if receipt['cards'] else 'failed'
            req['check_destination'] = True  # Missing verification does not mean no effect.
        save()
        return req
