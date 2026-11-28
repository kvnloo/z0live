"""Operator-selected identity shared by the parent and the isolated worker."""

import os
import re

DEFAULT = "guest"
GUEST_PROFILE_NAME = os.environ.get("MEETINGS_GUEST_PROFILE") or DEFAULT
if not re.fullmatch(rf"{DEFAULT}(?:-[a-z0-9][a-z0-9-]{{0,47}})?", GUEST_PROFILE_NAME):
    raise ValueError("invalid MEETINGS_GUEST_PROFILE name")