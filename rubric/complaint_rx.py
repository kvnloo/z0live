"""Cheap complaint/correction/repeat detector for Kevin-style messages (stdlib). Calibrated against HRE phone labels."""
import re
RX = re.compile(r"""(?ix)
 \b(i\s+(already|just)\s+(said|told|asked|mentioned)|as\s+i\s+said|i\s+said|i\s+asked|i\s+told\s+you|again\b|still\s+(not|no|isn|doesn|didn|hasn|nothing)|
 (that'?s|that\s+is|this\s+is|it'?s)\s+(not|wrong|incorrect)|you\s+(didn'?t|did\s+not|never|forgot|keep|always|skipped|ignored)|
 didn'?t\s+(work|start|run|happen|do|finish)|nothing\s+(happened|started|ran)|not\s+what\s+i|wrong\b|why\s+(did|didn'?t|is|are|do|does)\b.*\b(not|n'?t|again)|
 stop\s+(saying|doing|telling|giving)|no[,.!]\s|nope|ugh|annoy|frustrat|waste|useless|broken|you\s+said\s+you|i\s+keep|how\s+many\s+times|
 doesn'?t\s+(work|make\s+sense)|isn'?t\s+(working|right)|so\s+slow|too\s+slow|why\s+is\s+it\s+so)
""")
def flag(t): return bool(RX.search(t or ""))
