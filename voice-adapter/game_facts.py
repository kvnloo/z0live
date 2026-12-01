"""Read-only, per-request observations from the local bending game."""
import re

from aiohttp import ClientError, ClientTimeout

BRIDGES = tuple(f"http://127.0.0.1:{port}/game-control/command" for port in (5182, 5180))
GAME = re.compile(r"\b(?:avatar|bending|game|force mode|hands?[- ]only|hand tracking|body tracking|camera|eeg|droid ?cam|s22|immersive|scene)\b", re.I)
DIRECT = {
    "camera": re.compile(r"(?:is (?:the |my )?camera (?:on|off|working)|what(?:'s| is) (?:the )?camera status)", re.I),
    "scene": re.compile(r"(?:what scene (?:is it|is (?:the )?game (?:on|in))|which scene (?:is it|is loaded))", re.I),
    "mode": re.compile(r"(?:what mode (?:is it|is (?:the )?game in)|is (?:the )?game in force mode)", re.I),
}


def direct_key(request):
    text = request.strip().rstrip(' ?.').strip()
    return next((key for key, pattern in DIRECT.items() if pattern.fullmatch(text)), None)


def value(raw):
    if isinstance(raw, str) and raw.strip() and len(raw) <= 120:
        return ' '.join(raw.split())
    return None


async def read(http, *, bridges=BRIDGES):
    for url in bridges:
        try:
            async with http.post(url, json={"command": "get_state"}, allow_redirects=False,
                                 timeout=ClientTimeout(total=0.55)) as response:
                if response.status != 200:
                    continue
                state = await response.json()
        except (ClientError, TimeoutError, ValueError):
            continue
        if not isinstance(state, dict) or state.get("error"):
            continue
        sensors = state.get("sensors")
        sensors = sensors if isinstance(sensors, dict) else {}
        facts = {}
        for key, label, raw in (
            ("scene", "scene", state.get("scene")), ("mode", "mode", state.get("mode")),
            ("element", "element", state.get("element")), ("camera", "camera and hand tracking status", sensors.get("camera")),
            ("eeg", "EEG status", sensors.get("eeg")), ("phone", "phone sensor status", sensors.get("phone")),
        ):
            if text := value(raw):
                facts[key] = f"The game reports {label}: {text.rstrip('.')}."
        if type(state.get("immersive")) is bool:
            facts["immersive"] = "The game reports immersive mode is " + ("on." if state["immersive"] else "off.")
        if facts:
            return facts, url
    return {}, None
