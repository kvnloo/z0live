"""Words for a voice carry no internal identifier. Pure: text in, text out, no clock, no I/O.

A voice that is handed "Card t_0a96e2de is running" reads "t underscore zero a nine six..." to the owner. Ids are
for the screen, the ledger and the tools. scrub_speech() runs on every text z0live hands a voice to say (the
speakable channel, a Grok tool result, a "say this aloud" note) and names the thing in plain words instead:

    kanban card ids    t_ + 6 or more hex            "card t_ab12cd34 is done"   -> "the card is done"
    ask ids            N + 2 to 4 digits             "for ask N731"              -> "for the ask"
    pull requests      # + digits                    "merged #482"               -> "merged the PR"
    git SHAs           7 to 40 hex, with a digit     "at 3fa9c1e"                -> "at the commit"
                       (kept, as its 7-character short form, with keep_commits=True: the owner asked for a
                       commit, version or branch)
    run ids            9 or more digits, UUIDs,      "run 918273645510 failed"   -> "the run failed"
                       20261128_161745_26a214 stamps

Text with none of these comes back unchanged, byte for byte, and scrubbing twice is scrubbing once.

Limits. This filters text only: a realtime voice makes its own audio, so nothing here can promise what the
provider says (NO_IDS asks it in the system prompt; the scrubbed text gives it no id to read). References
containing a kanban ID are replaced as a whole. Control fields, tool arguments, traces, proofs and the
ledger are never passed through here.
"""
from __future__ import annotations

import re

# For a provider's system prompt: the model must not make up or recite ids on its own either.
NO_IDS = ("Never say an internal id aloud (card, ask, pull-request or run number, commit hash), handed to you or "
          "recalled: name the thing in plain words.")
NO_IDS_SHORT = "Never say an id or hash aloud."  # for a prompt on a byte budget (the session opening: 500 bytes)

SHORT_SHA = 7  # a commit hash a commit ask hears is its short form ("3fa9c1e"), never the full forty digits
_OPEN, _CLOSE = "\ue000", "\ue001"  # private-use marks around a found id: K card, A ask, P PR, S commit, R run, U session
_NOUN = {"K": "card", "A": "ask", "P": "PR", "S": "commit", "R": "run", "U": "session"}
_PH = rf"{_OPEN}[KAPSRU]s?{_CLOSE}"

# An id stands alone: not inside a word, path, URL, file name, e-mail, amount or hyphenated name.
_L = r"(?<![\w/\\.\-@#=$+~])"
_R = r"(?![\w/\\]|[.\-@=:]\w)"
_CARD = r"t_[0-9a-f]{6,}"
_CARD_REF = re.compile(rf"(?<![\w/~.+:-])(?:[\w/~.+:-]*[/._-]{_CARD}[\w/:.-]*\b|{_CARD}[/._-][\w/:.-]*\b)", re.I)
_FIND = [
    ("U", re.compile(rf"{_L}[0-9a-f]{{8}}-[0-9a-f]{{4}}-[0-9a-f]{{4}}-[0-9a-f]{{4}}-[0-9a-f]{{12}}{_R}", re.I)),
    ("U", re.compile(rf"{_L}\d{{8}}_\d{{6}}(?:_[0-9a-f]{{4,}})?{_R}")),
    ("K", re.compile(rf"{_L}{_CARD}{_R}", re.I)),
    ("P", re.compile(rf"(?<![\w/\\&#])#\d{{2,}}{_R}")),
    ("S", re.compile(rf"{_L}(?=[0-9a-f]*\d)(?=[0-9a-f]*[a-f])[0-9a-f]{{7,40}}{_R}")),
    ("A", re.compile(rf"{_L}N\d{{2,4}}{_R}(?!\s+(?:masks?|respirators?)\b)")),
    ("R", re.compile(rf"{_L}\d{{9,}}{_R}")),
]
# Ids a noun makes certain: "PR #5", "PR#482", "commit 1234567" (a SHA of digits only).
_PR_GLUED = re.compile(r"\b(PRs?|MRs?|pull requests?|issues?)#(?=\d)", re.I)
_PR_SHORT = re.compile(rf"(\b(?:PRs?|MRs?|pull requests?|issues?|tickets?|bugs?)\s+|{_OPEN}Ps?{_CLOSE}(?:,|,?\s+(?:and|or))\s+)#\d\b",
                       re.I)
_SHA_LABELED = re.compile(r"(\b(?:commits?|shas?|hash(?:es)?|revs?|revisions?)\s+)[0-9a-f]{7,40}\b(?![.\-]\w)", re.I)

_SEP = r"(?:\s*,\s*(?:and|or)\s+|\s*,\s*|\s+(?:and|or)\s+|\s*&\s*|\s*/\s*)"
_LIST = re.compile(rf"{_PH}(?:{_SEP}{_PH})+")
_LABEL = r"(?:ids?|numbers?|no\.?|shas?|hash(?:es)?|refs?)"
_HEAD = (r"(?:(?:kanban|workflow|github|actions|ci)\s+)*"
         r"(?:cards?|tasks?|tickets?|asks?|prs?|mrs?|pull\s+requests?|merge\s+requests?|issues?|bugs?|commits?|runs?|"
         r"jobs?|sessions?|baselines?|heads?|builds?|revisions?|revs?|delegations?|approvals?|blockers?)")
_WORDS = rf"(?:(?:see|ref|aka|kanban|{_LABEL}|{_HEAD})\b[:#]?\s*){{0,3}}"
# "(t_ab12cd34)", "[commit 3fa9c1e]", "(see #482 and #483)": an aside that only names ids goes, with its brackets.
_ASIDE = re.compile(rf"(?<=\S)\s*[(\[]\s*{_WORDS}{_PH}\s*[)\]]", re.I)
_WRAPPED = re.compile(rf"[(\[]\s*({_PH})\s*[)\]]")
# "blocked: t_ab12cd34 (drive handoff), t_cd34ef56 (guest install)": in a list, a card is its title.
_TITLED = re.compile(rf"(?<=[:,]\s){_OPEN}K{_CLOSE}\s*\(([^(){_OPEN}{_CLOSE}]+)\)")
_NOUN_LED = re.compile(rf"\b(?P<head>{_HEAD})(?:\s+{_LABEL})?\s*[:#]?\s*(?P<ph>{_PH})", re.I)
_LABEL_LED = re.compile(rf"\b(?:kanban|{_LABEL})\s*[:#]?\s*(?P<ph>{_PH})", re.I)
_NOUN_AFTER = re.compile(rf"(?P<ph>{_PH})\s+(?P<head>{_HEAD})\b", re.I)
_BARE = re.compile(rf"(?P<ph>{_PH})")

_DET = frozenset("""the a an this that these those my your our his her its their each every another any some no
both which what whose one two three four five six seven eight nine ten""".split())
_FUNC = frozenset("""in on at to from for with of by via into onto about under over after before since until
against per than as like through within without during between toward towards upon off near around regarding
and or but so because if when while then though although plus is are was were be been being am""".split())
# Verbs that take the thing as their object; they count only with a subject before them ("I merged PR ..."), since
# alone they describe it ("Merged PR ... is live", "Blocked card ...").
_VERBS = frozenset("""see check read review reviewed approve approved merge merged open opened close closed closes
fix fixed fixes create created push pushed land landed revert reverted send sent move moved update updated finish
finished start started file filed pick picked ran rerun reran watch track has have had did do does got get took
take use used need needs want wants make made keep kept left hold held block blocked blocks unblock unblocked
rebase rebased cancel cancelled canceled retry retried reopen reopened assign assigned claim claimed""".split())


def _article(before: str, *, bare: bool) -> str | None:
    """The article the noun needs here: "The" at a sentence start, "the" inside one, "" when the words before
    already have a determiner, None when adding one could break the phrase ("z0live PR" -> never "z0live the PR")."""
    tail = before.rstrip(" \t")
    if not tail or tail[-1] in ".!?\n" or re.search(r"(?:^|\n)[ \t]*(?:[-*\u2022]|\d+[.)])$", tail):
        return "The"
    if tail[-1] in ",;:(\u2014\u2013\u201c\"":
        return "the"
    clause = re.split(r"[.!?;:,()\n\u2014\u2013]", tail)[-1]
    words = [w.lower() for w in re.findall(r"[A-Za-z0-9'\-]+", clause)]
    if not words:
        return "the"
    det = lambda w: w in _DET or w.isdigit()  # noqa: E731
    if det(words[-1]):
        return ""
    if words[-1] == "as":  # "running as card t_..." -> "running as a card"
        return "a"
    if words[-1] in _FUNC:  # "in", "is", "and": a new noun phrase starts here
        return "the"
    if any(det(w) for w in words[-4:]):  # "the blocked card", "the z0live PR": it has its determiner
        return ""
    if bare or (words[-1] in _VERBS and len(words) > 1):
        return "the"
    return None


def _noun(kind: str) -> str:
    return _NOUN[kind[0]] + ("s" if kind.endswith("s") else "")


def _named(article: str | None, noun: str) -> str:
    if article == "a":
        article = "" if noun.endswith("s") else "an" if noun[:1].lower() in "aeiou" else "a"
    if article == "The" and noun[:1].isupper() and noun[1:2].islower():
        noun = noun[0].lower() + noun[1:]  # "Card t_..." -> "The card"; "PR #..." stays "The PR"
    return f"{article} {noun}" if article else noun


def _replace(pattern: re.Pattern, text: str, *, bare: bool = False) -> str:
    out, at = [], 0
    for m in pattern.finditer(text):
        before = "".join(out) + text[at:m.start()]
        groups = m.groupdict()
        noun = " ".join(groups["head"].split()) if groups.get("head") else _noun(m.group("ph")[1:-1])
        out.append(text[at:m.start()] + _named(_article(before, bare=bare or not groups.get("head")), noun))
        at = m.end()
    return "".join(out) + text[at:]


def scrub_speech(text: str, *, keep_commits: bool = False) -> str:
    """The text with each internal identifier replaced by the plain name of the thing, for a voice to say.

    keep_commits: the owner asked for a commit, version, SHA or branch, so a commit hash is the answer, not noise;
    it stays, shortened to its first SHORT_SHA characters (no one listens to forty hex digits), while card, ask, PR,
    run and session ids are still replaced. Only a delegation flagged as a commit ask passes it."""
    if not isinstance(text, str) or not text:
        return text if isinstance(text, str) else ""
    marked = text.replace(_OPEN, "").replace(_CLOSE, "")
    marked = _PR_GLUED.sub(r"\1 #", marked)
    marked = _CARD_REF.sub(f"{_OPEN}K{_CLOSE}", marked)
    for kind, pattern in _FIND:
        if keep_commits and kind == "S":
            marked = pattern.sub(lambda m: m.group(0)[:SHORT_SHA], marked)
        else:
            marked = pattern.sub(f"{_OPEN}{kind}{_CLOSE}", marked)
    if keep_commits:
        marked = _SHA_LABELED.sub(lambda m: m.group(1) + m.group(0)[len(m.group(1)):][:SHORT_SHA], marked)
    else:
        marked = _SHA_LABELED.sub(rf"\1{_OPEN}S{_CLOSE}", marked)
    while (shorter := _PR_SHORT.sub(rf"\1{_OPEN}P{_CLOSE}", marked)) != marked:
        marked = shorter
    if _OPEN not in marked:
        return marked if keep_commits else text  # nothing found: ordinary prose is never touched
    marked = _TITLED.sub(lambda m: m.group(1).strip(), marked)
    marked = _LIST.sub(lambda m: f"{_OPEN}{m.group(0)[1]}s{_CLOSE}", marked)
    marked = _ASIDE.sub("", marked)
    marked = _WRAPPED.sub(r"\1", marked)
    marked = _replace(_NOUN_LED, marked)
    marked = _LABEL_LED.sub(lambda m: m.group("ph"), marked)
    marked = _replace(_NOUN_AFTER, marked)
    return _replace(_BARE, marked, bare=True)
