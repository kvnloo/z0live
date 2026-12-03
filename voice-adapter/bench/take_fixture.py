"""Cut a public regression fixture from one recorded film take: replay.fixture's rows with every word scrambled.

    python bench/take_fixture.py TAKE_DIR OUT.jsonl
    python bench/take_fixture.py calls [STORE]   # a fixture for every real live call in the trace store (read-only), + ledger
    python bench/take_fixture.py check [STORE]   # exit 1 if a real call or short-session shape has no fixture

A take dir holds the call trace (traces/*/*.jsonl) and the script it played (turns.json: who said each line and when,
on caller.wav's clock). Call transcripts stay off GitHub, so each word the floor never reads becomes a made-up word,
the same one everywhere in the take: what the phone heard still matches the answer it was handed, a caller's words
still echo the voice's, and names, promises, requests and backchannels read as they did on the call. Rows of kind
`line` place each script line on the trace clock (the caller's first sound is line 0) and say who it was for.
"""
import gzip
import os
import json
import re
import sys
from pathlib import Path

sys.path.insert(0, str(Path(__file__).resolve().parent.parent))
import answer_delivery  # noqa: E402
import replay  # noqa: E402

# Who each line of film call 1 is for (z0film BRIEF): 0, 1 and 5 are the people talking to each other.
FOR = ("people", "people", "hermes", "hermes", "tek", "people")
TEXT_KEYS = {"answer", "delta", "text", "transcript", "truncated"}
_WORD = re.compile(r"[A-Za-z0-9\u0b80-\u0bff]+")
NUMBERS = set(answer_delivery._NUMBERS.values()) | {"thirty", "forty", "fifty", "sixty", "hundred", "thousand"}
# Words the floor, the replay or the voice's guards read (guest_floor, mobile_live.PROMISE/QUEUED/RECEIPT/FULL,
# answer_delivery), plus everyday function words. Everything else is scrambled.
KEEP = (answer_delivery._STOP | NUMBERS | set(re.findall(r"[a-z]+", " ".join((
    "hermes herms tek tech tec teck teknium primary assistant gpt grok jules s",
    "hey hi hello ok okay mm mmm hmm uh um huh yep thanks thank sure right nice wait no not",
    "please need want get make put install check show tell find send give run start stop look pull open fix prove try",
    "ship merge deploy update keep move add remove delete write read over back hear",
    "i me my mine i'm i'll ll m t re ve d isn don can won haven couldn wasn didn doesn aren wouldn shouldn",
    "taking handling handle take care go going step posted updated receipts receipt report follow circle end consider",
    "handled taken finish saying working tell soon done meanwhile else anything started queued number earlier requests",
    "know",
    "requests running waiting haven't one them finishes again line", "phone call while")).lower())))


class Scrambler:
    def __init__(self):
        self.made: dict[str, str] = {}

    def word(self, w: str) -> str:
        low = w.lower()
        # An identifier (letters and digits: S25, the 0a96e2de of card t_0a96e2de) stays, and so do letters and
        # two-letter words: the floor spells an id and matches the voice's spelling or split transcript (" z", "0") to
        # it (answer_delivery.anchors), and a made-up word for "PR" or "CI" would count as content where theirs does not
        # (answer_delivery.content). Take 19's voice said "t, zero a nine six e two d e": a scrambled id is never heard.
        if low in KEEP or len(low) <= 2 or (low.isdigit() and int(low) <= 20) or answer_delivery._named(low):
            return w
        if low not in self.made:
            n, out = len(self.made), ""
            while True:
                out, n = chr(97 + n % 26) + out, n // 26
                if not n:
                    break
            self.made[low] = ("9" * len(low)) if low.isdigit() else "zq" + out
        made = self.made[low]
        return made.capitalize() if w[:1].isupper() else made

    def text(self, s: str) -> str:
        return _WORD.sub(lambda m: self.word(m.group()), s)

    def row(self, value, key=""):
        if isinstance(value, dict):
            return {k: self.row(v, k) for k, v in value.items()}
        if isinstance(value, list):
            return [self.row(v, key) for v in value]
        if isinstance(value, str) and key in TEXT_KEYS:
            return self.text(value)
        if isinstance(value, str) and key == "id" and value.startswith(("sess", "conv")):
            return "s"
        return value


def cut(take: Path) -> list[dict]:
    trace = sorted(take.glob("traces/*/*.jsonl"))[-1]
    rows = replay.fixture(trace)
    script = json.loads((take / "turns.json").read_text())
    first = min(r["t"] for r in rows if r.get("input_loud"))
    offset = first - script[0]["t"]  # the caller's first sound is line 0's first word
    lines = [{"t": round(line["t"] + offset, 3), "line": i, "end": round(line["end"] + offset, 3), "to": FOR[i]}
             for i, line in enumerate(script)]
    s = Scrambler()
    if not any("people" in r for r in rows):  # take 7 predates floor.people: its chat said two people share the phone
        rows.insert(0, {"t": 0.0, "people": 2})
    return sorted([s.row(r) for r in rows] + lines, key=lambda r: r["t"])


# ---- live calls: every real call in the trace store gets a scrambled fixture (fixtures/calls/), a ledger row and a test
STORE = Path.home() / ".local/share/z0live/voice-traces"
CALLS = Path(__file__).resolve().parent.parent / "fixtures" / "calls"
REAL_EVENTS = 50  # a trace with this many events or more is a real call; fewer is a short or aborted session
# Report counts a call must not get worse on (test_call_regressions): lists and dicts count their entries.
PROVIDER_ERRORS = ("Context append text must not exceed", "The generation was stopped due to moderation",
                   "You have reached your usage limit")  # the provider's own error messages: no transcript in them
RATCHET = ("unanswered", "duplicate_finals", "repeats", "lost", "promised", "unasked", "fragments", "held",
           "finals_mid_reply", "max_finals_per_delegation")


def event_count(trace: Path) -> int:
    with open(trace, "rb") as f:
        return sum(1 for line in f if line.strip())


def call_id(trace: Path) -> str:
    """2026-11-20/113507-hermes-subscription-<uuid>.jsonl -> 2026-11-20-113507-<first 8 of the uuid>."""
    start, _, rest = trace.stem.partition("-")
    return f"{trace.parent.name}-{start}-{rest.rsplit('-', 1)[-1][:8]}"


def traces(store: Path = STORE) -> list[Path]:
    return sorted(store.glob("*/*.jsonl"))


def session_class(trace: Path) -> str:
    """The shape of a short session: did the provider send anything (rx), did it hand Hermes a delegation."""
    names = []
    for line in trace.read_text(encoding="utf-8", errors="replace").splitlines():
        try:
            names.append(str(json.loads(line).get("ev")))
        except ValueError:
            pass
    return ("rx" if "rx" in names else "no-rx") + "+" + ("delegation" if any(n.startswith("delegation") for n in names)
                                                          else "no-delegation")


def cut_trace(trace: Path) -> list[dict]:
    """A live call's fixture: replay.fixture's rows with every word scrambled (no script lines: nobody timed them)."""
    s = Scrambler()
    return [s.row(r) for r in replay.fixture(trace)]


def write_rows(path: Path, rows: list[dict]) -> None:
    text = "".join(json.dumps(r, ensure_ascii=False, sort_keys=True) + "\n" for r in rows).encode()
    with open(path, "wb") as raw, gzip.GzipFile(fileobj=raw, mode="wb", mtime=0, filename="") as gz:  # byte-stable
        gz.write(text)


def read_rows(path: Path) -> list[dict]:
    with gzip.open(path, "rt", encoding="utf-8") as f:
        return [json.loads(line) for line in f if line.strip()]


def leaks(rows: list[dict]) -> list[str]:
    """Strings of four or more space-separated words under a key the scrambler does not read: a transcript that escaped."""
    found = []

    def walk(v, key):
        if isinstance(v, dict):
            for k, x in v.items():
                walk(x, k)
        elif isinstance(v, list):
            for x in v:
                walk(x, key)
        elif (isinstance(v, str) and key not in TEXT_KEYS and len(v.split()) >= 4
              and not v.startswith(PROVIDER_ERRORS)):
            found.append(f"{key}: {v[:60]}")

    walk(rows, "")
    return found


def report_of(fixture: Path) -> dict:
    """replay.report for one fixture, run in a fresh process: a replay leaves state behind in the adapter's modules, so
    one call's counts depended on which calls were replayed before it."""
    import subprocess

    env = {**os.environ, "HERMES_VOICE_ENGINE": os.environ.get("HERMES_VOICE_ENGINE", "gpt-live")}
    done = subprocess.run([sys.executable, str(Path(__file__).resolve()), "report", str(fixture)], capture_output=True,
                          text=True, env=env, check=True)
    return json.loads(done.stdout.splitlines()[-1])


def summary(result: dict) -> dict:
    size = lambda v: len(v) if isinstance(v, (list, dict)) else v
    own = sorted(result["own_answer_s"].values())
    return {**{k: size(result[k]) for k in RATCHET}, "delegations": result["delegations"],
            "own_answer_median_s": own[len(own) // 2] if own else None, "own_answer_max_s": own[-1] if own else None}


def measure(fixture: Path, runs: int = 3) -> dict:
    """The worst of `runs` fresh-process replays: identical replays of one call differ by an answer cut off or two
    (`lost`), because the replay's clock is not exact. A test fails only if every attempt is over this."""
    seen = [summary(report_of(fixture)) for _ in range(runs)]
    return {k: max((r[k] for r in seen if r[k] is not None), default=None) for k in seen[0]}


def build(store: Path = STORE, out: Path = CALLS) -> dict:
    """Cut a fixture for every real call, one representative per short-session shape, and write the ledger + INDEX.md.
    The store is only read."""
    out.mkdir(parents=True, exist_ok=True)
    calls, short, reps, leaked = [], {}, {}, set()
    for trace in traces(store):
        n = event_count(trace)
        if n >= REAL_EVENTS:
            rows = cut_trace(trace)
            leaked.update(leaks(rows))
            name = f"{call_id(trace)}.jsonl.gz"
            write_rows(out / name, rows)
            calls.append({"id": call_id(trace), "trace": f"{trace.parent.name}/{trace.name}", "events": n,
                          "fixture": f"fixtures/calls/{name}"})
        else:
            c = session_class(trace)
            short[c] = short.get(c, 0) + 1
            if c not in reps or n < reps[c][0]:  # the smallest of each shape is its fixture
                reps[c] = (n, trace)
    from concurrent.futures import ThreadPoolExecutor

    with ThreadPoolExecutor(3) as pool:  # three replay processes at a time
        for call, base in zip(calls, pool.map(lambda c: measure(out.parent.parent / c["fixture"]), calls)):
            call["baseline"] = base
    assert not leaked, sorted(leaked)  # a transcript escaped the scrambler: review, then allow only provider errors
    sessions = {}
    for c, (n, trace) in sorted(reps.items()):
        name = f"short-{c}.jsonl.gz"
        write_rows(out / name, cut_trace(trace))
        sessions[c] = {"count": short[c], "fixture": f"fixtures/calls/{name}", "from": f"{trace.parent.name}/{trace.name}"}
    ledger = {"real_event_threshold": REAL_EVENTS, "calls": calls, "short_sessions": sessions}
    (out / "ledger.json").write_text(json.dumps(ledger, indent=1, sort_keys=True) + "\n")
    (out / "INDEX.md").write_text(index(ledger))
    return ledger


def index(ledger: dict) -> str:
    head = ("# Live call regression fixtures\n\nEvery real call (a trace of %d or more events) in `~/.local/share/z0live/"
            "voice-traces` -> its scrambled fixture -> its test. Transcripts stay off GitHub: every word the floor never reads is "
            "made up (bench/take_fixture.py). Regenerate with `python bench/take_fixture.py calls`; the coverage check is "
            "`python bench/take_fixture.py check` (or test_call_regressions.py).\n\n"
            "Test: `python -m pytest test_call_regressions.py -k <id>`. Counts are what the replay shows today and what the "
            "test pins (a call may get no worse): lost = answers the phone never heard, promised = hand-off lines that "
            "promised work early, dup = duplicate finals, held = requests with no own answer.\n\n") % ledger["real_event_threshold"]
    rows = ["| trace | fixture | test | events | asks | lost | promised | dup | held |", "|---|---|---|---|---|---|---|---|---|"]
    for c in ledger["calls"]:
        b = c["baseline"]
        rows.append(f"| {c['trace']} | {c['fixture']} | test_call_regressions.py::test_call_{c['id'].replace('-', '_')} | "
                    f"{c['events']} | {b['delegations']} | {b['lost']} | {b['promised']} | {b['duplicate_finals']} | {b['held']} |")
    short = ["", "## Short and aborted sessions", "",
             "One parametrized test (`test_short_session_*`) replays the smallest session of each shape; the check flags "
             "any shape not listed here.", "", "| shape | sessions | fixture | cut from |", "|---|---|---|---|"]
    for k, v in ledger["short_sessions"].items():
        short.append(f"| {k} | {v['count']} | {v['fixture']} | {v['from']} |")
    return head + "\n".join(rows + short) + "\n"


def check(store: Path = STORE, ledger_path: Path = CALLS / "ledger.json") -> list[str]:
    """What the ledger does not cover: a real call without a fixture, a fixture file that is gone, a short-session
    shape the ledger has not seen. [] means every trace in the store is accounted for."""
    ledger = json.loads(ledger_path.read_text())
    known = {c["trace"]: c for c in ledger["calls"]}
    problems = []
    for trace in traces(store):
        rel = f"{trace.parent.name}/{trace.name}"
        if event_count(trace) >= ledger["real_event_threshold"]:
            if rel not in known:
                problems.append(f"real call without a fixture: {rel} (run: python bench/take_fixture.py calls)")
        elif session_class(trace) not in ledger["short_sessions"]:
            problems.append(f"short session of an unlisted shape {session_class(trace)}: {rel}")
    base = ledger_path.parent.parent.parent
    problems += [f"fixture missing: {c['fixture']}" for c in ledger["calls"] if not (base / c["fixture"]).exists()]
    return problems


if __name__ == "__main__":
    if sys.argv[1:2] == ["report"]:  # one fixture's replay report as JSON (report_of runs this in a fresh process)
        import asyncio
        from unittest.mock import patch

        with patch("quiet_mode.enabled", lambda: False):  # as test_replay: the adapter's default, not the owner's opt-out
            print(json.dumps(asyncio.run(replay.Replay(read_rows(Path(sys.argv[2]))).run()), default=str))
    elif sys.argv[1:2] == ["calls"]:
        led = build(Path(sys.argv[2]) if len(sys.argv) > 2 else STORE)
        print(f"{len(led['calls'])} real calls, {sum(v['count'] for v in led['short_sessions'].values())} short sessions")
    elif sys.argv[1:2] == ["check"]:
        found = check(Path(sys.argv[2]) if len(sys.argv) > 2 else STORE)
        print("\n".join(found) or "every trace is covered")
        sys.exit(1 if found else 0)
    else:
        out = cut(Path(sys.argv[1]))
        Path(sys.argv[2]).write_text("".join(json.dumps(r, ensure_ascii=False, sort_keys=True) + "\n" for r in out))
