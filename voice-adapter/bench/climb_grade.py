#!/usr/bin/env python3
"""Frozen correctness key for the 25 replay-A prompts (50 turns): did the cascade hear it AND answer it right?

usage: climb_grade.py ANSWERS.tsv  (from e2e_answers.py)  -> `correct/total` + the failing rows.
A turn is correct when the heard text is within a token F1 of 0.75 of the prompt AND the reply matches the key.
Open-ended prompts (fun fact, goldfish name, encouragement) only need a non-empty on-topic reply.
"""
import re
import sys
from pathlib import Path

KEY = [  # (prompt, reply regex)
    ("hey how's it going", r'.'),
    ("what's seven times eight", r'fifty.?six|56'),
    ("give me a synonym for quick", r'swift|fast|rapid|speedy|brisk|prompt|hasty|fleet'),
    ("how do you say thank you in spanish", r'gracias'),
    ("what's the capital of japan", r'tokyo'),
    ("tell me a fun fact about octopuses", r'octopus|heart|arm|tentacle|blue|brain|ink|camoufl|color'),
    ("is a tomato a fruit or a vegetable", r'fruit'),
    ("what's the opposite of ancient", r'modern|new|contemporary|recent'),
    ("how many minutes are in three hours", r'180|one hundred (and )?eighty'),
    ("name a primary color", r'red|blue|yellow'),
    ("what rhymes with cat", r'hat|bat|mat|sat|rat|fat|pat|chat'),
    ("spell the word rhythm", r'r.?h.?y.?t.?h.?m'),
    ("what's 12 plus 15", r'27|twenty.?seven'),
    ("which planet is closest to the sun", r'mercury'),
    ("what's a good name for a goldfish", r'.{4}'),
    ("how many legs does a spider have", r'eight|8'),
    ("what color do you get mixing blue and yellow", r'green'),
    ("say something encouraging", r'.{8}'),
    ("what's the square root of eighty one", r'nine|\b9\b'),
    ("what's the plural of mouse", r'mice'),
    ("okay thanks", r'welcome|anytime|no problem|sure|glad|happy to'),
    ("what day comes after tuesday", r'wednesday'),
    ("is water wet", r'.{4}'),
    ("give me one word that means happy", r'joy|glad|cheer|content|pleased|delight|elated|merry|upbeat|ecstatic'),
    ("what's 10% of 200", r'\b20\b|twenty'),
]


WORDS = {'7': 'seven', '8': 'eight', '12': 'twelve', '15': 'fifteen', '10': 'ten', '200': 'two hundred', '3': 'three',
         '81': 'eighty one'}


def toks(text):
    text = re.sub(r'\d+', lambda m: WORDS.get(m.group(), m.group()), text.lower().replace('-', ' '))
    return re.findall(r"[a-z0-9%']+", text)


def f1(a, b):
    a, b = toks(a), toks(b)
    common = sum(min(a.count(w), b.count(w)) for w in set(a))
    if not common:
        return 0.0
    p, r = common / len(a), common / len(b)
    return 2 * p * r / (p + r)


def grade(path):
    rows = [line.split('\t') for line in Path(path).read_text().splitlines()]
    ok, bad = 0, []
    for row in rows:
        heard, reply = row[1], row[2] if len(row) > 2 else ''
        prompt, pattern = max(KEY, key=lambda k: f1(heard, k[0]))
        hear_ok = f1(heard, prompt) >= 0.75
        say_ok = bool(re.search(pattern, reply.lower()))
        if hear_ok and say_ok:
            ok += 1
        else:
            bad.append((prompt, heard, reply, 'heard' if not hear_ok else 'reply'))
    return ok, len(rows), bad


if __name__ == '__main__':
    ok, n, bad = grade(sys.argv[1])
    print(f'{ok}/{n}')
    for b in bad:
        print('  FAIL', *b, sep=' | ')
