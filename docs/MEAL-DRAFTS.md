# Meal drafts: "log lunch: two eggs and toast"

Saying a meal to z0live creates a **draft** in Kevin's OpenNutriTracker fork
(kvnloo/OpenNutriTracker, `flow/meal-text-voice-t_8e80ce61`). The app shows it on
Home. He opens it, sees each food with its own 95% kcal range, and one tap on the
Quick Add sheet logs it. Until that tap nothing is in the diary.

## Transport: a file inbox on the phone, written over the existing adb

| Option | Verdict | Why |
|---|---|---|
| **File inbox**, `/sdcard/Android/data/<app>/files/meal-inbox/<id>.json`, written by `bin/phone-adb exec push` | **chosen** | No listener anywhere. The Studio already holds the pinned wireless-adb identity, so no new service on groot and no new port. A draft the phone missed stays in `~/.local/state/z0live/meal-outbox/` and goes over on `z0live_meal action=flush`. |
| Tailscale endpoint on the phone | rejected | Needs an always-on listener inside the app and a tailnet. Kevin has said he does not want Tailscale (ask t_3b479717). |
| Android share intent | kept for later | One manual tap per meal by hand, and nothing a voice call can trigger. Good for the shared-YouTube-link part of t_8df81261, not for this. |

Cost of the choice: delivery needs the phone reachable over adb at that moment.
If it is not, the draft waits and the tool says so (`delivered: false`); it never
claims the meal reached the phone.

## Contract v1

```json
{"v":1,"id":"20261205T120000-ab12","source":"z0live",
 "text":"two eggs, toast with butter","meal":"lunch",
 "created":"2026-12-05T12:00:00-06:00","status":"draft"}
```

`id` is `A-Za-z0-9._-`, at most 64, and equals the file name. `text` is at most
2000 characters. `meal` is optional. There is **no kcal in the file**: the app reads
the words itself, on the phone, when Kevin opens the draft. That keeps one
estimate (the app's, from the same model as its camera card) and means a wrong
guess by the voice model cannot reach the diary. The app ignores any file whose
version, status, id, or name does not match, so a confirmed or odd file never shows
as a draft. t_8df81261 can add `photo`, `kcal` and `confirmed` as v2 fields without
breaking v1 readers.

## Privacy (raw intake is T0)

* `z0live_meal` itself only writes a local file and runs adb. It sends the words
  to no hosted model and no network.
* The sentence did already pass through the live call (speech and the voice model,
  which can be hosted per the README privacy disclosure) before the tool was
  called. This tool does not change that; a call that must stay local should use
  the app's own mic, which recognises speech on the phone only.
* `phone-adb` allows `push` for exactly one destination pattern, the meal inbox
  `*.json`; every other push is refused before adb runs.
* Secret-looking text is refused, and the outbox files are mode 0600.

## Use

* Tool: `z0live_meal(text="two eggs, toast with butter", meal="lunch")`.
* Shell: `python3 voice-adapter/meal_draft.py "two eggs" lunch`, and
  `python3 voice-adapter/meal_draft.py --flush`.
